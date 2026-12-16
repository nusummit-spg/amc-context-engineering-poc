# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
# 
# Author: NuSummit Developers
#
# ===========================================================================

"""WS2/WS5e — Ingestion pipeline with canonical identity & ledger:

  [Parser] -> [Canonical Identity Hashing] -> [Chunker] -> [PII Scrub]
           -> [LLM Classifier -> Taxonomy Tagger]
           -> [NER + Entity Extractor -> Entity Resolver]
           -> [Relationship Extractor]
           -> writes: (Document)->(DocumentVersion)->(Chunk/Entity/TaxonomyNode)
           -> writes: chunks+embeddings to versioned FAISS vector store
"""
import logging
from pathlib import Path
from typing import Optional

from app.config import get_settings
from app.contracts.identity import (
    compute_content_sha256,
    generate_document_id,
    generate_document_version_id,
    generate_source_id,
)
from app.services.document_registry import (
    to_canonical_relative_path,
    upsert_document_record,
)
from app.extraction.ambiguity import build_ambiguity_report, should_run_relationship_llm
from app.extraction.classifier import TaxonomyClassifier
from app.extraction.entities import EntityExtractor
from app.extraction.relationships import RelationshipExtractor
from app.extraction.resolver import EntityResolver
from app.graph.client import GraphClient
from app.ingestion.chunker import chunk_document
from app.ingestion.ledger import IngestionLedger, IngestionStage
from app.ingestion.parsers import build_registry
from app.ingestion.pii import PiiScrubber
from app.models.documents import Document, DocumentType
from app.vector.client import VectorStore

logger = logging.getLogger("ingestion")


class IngestionPipeline:
    def __init__(
        self,
        vector_store: VectorStore,
        graph_client: GraphClient,
        classifier: TaxonomyClassifier,
        entity_extractor: EntityExtractor,
        resolver: EntityResolver,
        relationship_extractor: RelationshipExtractor,
        alias_seed_path: Path | None = None,
        corpus_version: str | None = None,
    ) -> None:
        """Initialize a new instance of IngestionPipeline.

        Args:
            vector_store (VectorStore): Vector database store client.
            graph_client (GraphClient): The graph client.
            classifier (TaxonomyClassifier): The classifier.
            entity_extractor (EntityExtractor): The entity extractor.
            resolver (EntityResolver): Entity resolver component.
            relationship_extractor (RelationshipExtractor): The relationship extractor.
            alias_seed_path (Path | None): Filesystem path to the alias seed.
            corpus_version (str | None): Version of the active document corpus.
        """
        self._settings = get_settings()
        self._corpus_version = corpus_version or getattr(self._settings, "active_corpus_version", "v2_baseline_20260814")
        self._registry = build_registry()
        self._scrubber = PiiScrubber(alias_seed_path)
        self._vector = vector_store
        self._graph = graph_client
        self._classifier = classifier
        self._entity_extractor = entity_extractor
        self._resolver = resolver
        self._relationship_extractor = relationship_extractor
        self._ledger = IngestionLedger(corpus_version=self._corpus_version)

    async def ingest_file(
        self,
        path: Path,
        *,
        source_type: str = "manual_upload",
        source_url: Optional[str] = None,
        uploaded_by: Optional[str] = None,
    ) -> Document:
        """Ingest a file canonically across disk identity, Graph, FAISS, and SQLite registry."""
        # W29_PIPELINE_EARLY_BLOCK: before parsing OR any Neo4j side effect.
        from amc_publication.vector_bridge28 import verified_mode
        from amc_publication.serving27 import ServingDenied
        if verified_mode() == 'enforce':
            raise ServingDenied('legacy ingest pipeline not permitted in verified mode; stage in quarantine')
        path = Path(path)
        logger.info("Ingesting %s (corpus_version=%s)", path.name, self._corpus_version)

        raw_bytes = path.read_bytes()
        content_sha = compute_content_sha256(raw_bytes)

        # Canonical relative path when under source_docs/ to prevent CWD drift
        source_rel_path = to_canonical_relative_path(path)
        source_id = generate_source_id(source_rel_path, namespace="corpus")
        doc_id = generate_document_id(source_id)
        doc_ver_id = generate_document_version_id(doc_id, content_sha)

        if self._ledger.is_activated(doc_ver_id):
            existing_chunks = []
            try:
                all_doc_chunks = await self._vector.get_document_chunks(doc_id)
                existing_chunks = [
                    c for c in all_doc_chunks
                    if c.get("document_version_id") == doc_ver_id
                ]
            except Exception:
                existing_chunks = []
            if existing_chunks:
                logger.info("Document version %s already activated in ledger & vector store, skipping duplicate ingest", doc_ver_id)
                parser = self._registry.get(path)
                document = parser.parse(path)
                document.document_id = doc_id
                document.source_id = source_id
                document.content_sha256 = content_sha
                document.document_version_id = doc_ver_id
                document.corpus_version = self._corpus_version
                try:
                    upsert_document_record(
                        document_id=doc_id,
                        source_id=source_id,
                        document_version_id=doc_ver_id,
                        canonical_path=source_rel_path,
                        filename=path.name,
                        ext=path.suffix.lower(),
                        content_sha256=content_sha,
                        file_size_bytes=len(raw_bytes),
                        corpus_version=self._corpus_version,
                        chunk_count=len(existing_chunks),
                        vector_synced=True,
                        graph_synced=bool(getattr(self._graph, "_driver", None) is not None),
                        status="active",
                        source_type=source_type,
                        source_url=source_url,
                        uploaded_by=uploaded_by,
                    )
                except Exception as reg_exc:
                    logger.warning("Registry sync notice for %s: %s", path.name, reg_exc)
                setattr(document, "metadata", {**(getattr(document, "metadata", None) or {}), "indexed_chunks": 0})
                return document

        # 1. Parse into unified schema
        parser = self._registry.get(path)
        document = parser.parse(path)
        document.document_id = doc_id
        document.source_id = source_id
        document.content_sha256 = content_sha
        document.document_version_id = doc_ver_id
        document.corpus_version = self._corpus_version

        self._ledger.record_stage(doc_ver_id, IngestionStage.PARSED, {"filename": path.name, "doc_id": doc_id})

        # 2. Chunk (heading/clause aware with canonical chunk IDs)
        chunks = chunk_document(document, max_tokens=self._settings.chunk_max_tokens)
        self._ledger.record_stage(doc_ver_id, IngestionStage.CHUNKED, {"chunks_count": len(chunks)})

        # 3. PII scrub
        for chunk in chunks:
            chunk.text, modified = self._scrubber.scrub(chunk.text)
            chunk.pii_scrubbed = modified

        # 4. Taxonomy classification (LLM) — tags document + all its chunks
        classification = await self._classifier.classify(document)
        document.category = classification.category
        for chunk in chunks:
            chunk.taxonomy_paths = classification.taxonomy_paths

        # 5. Entity extraction (LLM NER) + resolution against known aliases
        raw_entities = await self._entity_extractor.extract(document)
        resolved = await self._resolver.resolve_all(raw_entities, document)
        for chunk in chunks:
            chunk.entity_ids = [
                e.name for e in resolved
                if e.name.lower() in chunk.text.lower()
                or any(a.lower() in chunk.text.lower() for a in e.aliases)
            ]

        # 5b. Ambiguity gate — decide if relationship LLM is warranted
        ambiguity_report = build_ambiguity_report(
            document_id=document.document_id,
            mentions=raw_entities,
            sections=document.sections,
        )

        # 6. Relationship extraction (rule-based always; LLM only when gate fires)
        relationships = await self._relationship_extractor.extract(
            document, resolved,
            skip_llm=True if getattr(document, "doc_type", None) == DocumentType.CSV else not should_run_relationship_llm(ambiguity_report),
        )

        # 7. Persist — graph population (fail-honest tracking + batched chunks + supersession)
        graph_synced = False
        graph_error: Optional[str] = None
        if getattr(self._graph, "_driver", None) is not None:
            try:
                await self._graph.run(
                    """
                    MERGE (d:Document {document_id: $document_id})
                    SET d.source_id = $source_id,
                        d.name = $name,
                        d.filename = $filename,
                        d.canonical_path = $canonical_path,
                        d.doc_type = $doc_type,
                        d.category = $category
                    WITH d
                    OPTIONAL MATCH (d)-[:HAS_VERSION]->(old_v:DocumentVersion)
                    WHERE old_v.document_version_id <> $doc_ver_id
                    SET old_v.status = 'SUPERSEDED'
                    WITH d
                    MERGE (v:DocumentVersion {document_version_id: $doc_ver_id})
                    SET v.document_id = $document_id,
                        v.content_sha256 = $content_sha,
                        v.corpus_version = $corpus_version,
                        v.status = 'ACTIVE'
                    MERGE (d)-[:HAS_VERSION]->(v)
                    """,
                    document_id=document.document_id,
                    source_id=source_id,
                    doc_ver_id=doc_ver_id,
                    content_sha=content_sha,
                    corpus_version=self._corpus_version,
                    name=document.title or document.filename,
                    filename=path.name,
                    canonical_path=source_rel_path,
                    doc_type=document.doc_type.value,
                    category=document.category.value,
                )
                if chunks:
                    chunk_rows = [
                        {
                            "chunk_id": ch.chunk_id,
                            "order": ch.order,
                            "locator": ch.section_locator or f"chunk_{ch.order}",
                        }
                        for ch in chunks
                    ]
                    await self._graph.run(
                        """
                        MATCH (v:DocumentVersion {document_version_id: $doc_ver_id})
                        UNWIND $chunk_rows AS ch
                        MERGE (c:Chunk {chunk_id: ch.chunk_id})
                        SET c.order = ch.order, c.locator = ch.locator
                        MERGE (v)-[:HAS_CHUNK]->(c)
                        """,
                        doc_ver_id=doc_ver_id,
                        chunk_rows=chunk_rows,
                    )
                for entity in resolved:
                    await self._graph.upsert_entity(entity)
                    await self._graph.run(
                        f"""
                        MATCH (v:DocumentVersion {{document_version_id: $doc_ver_id}})
                        MATCH (e:{entity.entity_type.value} {{name: $name}})
                        MERGE (v)-[:MENTIONS]->(e)
                        """,
                        doc_ver_id=doc_ver_id,
                        name=entity.name,
                    )
                for taxonomy_path in classification.taxonomy_paths:
                    await self._graph.run(
                        """
                        MATCH (v:DocumentVersion {document_version_id: $doc_ver_id})
                        MERGE (t:TaxonomyNode {path: $path})
                        ON CREATE SET t.name = $node_name
                        MERGE (v)-[:TAGGED_AS]->(t)
                        """,
                        doc_ver_id=doc_ver_id,
                        path=taxonomy_path,
                        node_name=taxonomy_path.split("/")[-1],
                    )
                for rel, source_name, target_name in relationships:
                    rel.source_document_id = document.document_id
                    rel.source_version_id = doc_ver_id
                    rel.corpus_version = self._corpus_version
                    await self._graph.upsert_relationship(rel, source_name, target_name)

                graph_synced = True
                self._ledger.record_stage(doc_ver_id, IngestionStage.GRAPH_WRITTEN)
            except Exception as exc:
                graph_error = str(exc)
                logger.warning("Graph population failed for %s: %s", path.name, exc)
        else:
            graph_error = "Neo4j driver offline; graph write deferred"
            logger.info("Skipping live Neo4j write for %s (driver unavailable)", path.name)

        # 8. Evict any superseded prior version chunks before writing new embeddings
        try:
            await self._vector.delete_by_document_id(document_id=doc_id, source_id=source_id)
            if path.name and path.name != doc_id:
                await self._vector.delete_by_document_id(document_id=path.name, source_id=source_id)
        except Exception as evict_exc:
            logger.warning("Prior vector eviction notice for %s: %s", path.name, evict_exc)

        for ch in chunks:
            setattr(ch, "document_version_id", doc_ver_id)
            setattr(ch, "source_id", source_id)
            setattr(ch, "content_sha256", content_sha)
            setattr(ch, "corpus_version", self._corpus_version)

        doc_meta = {
            "title": document.title,
            "filename": document.filename,
            "canonical_path": source_rel_path,
            "source_id": source_id,
            "document_version_id": doc_ver_id,
            "content_sha256": content_sha,
            "corpus_version": self._corpus_version,
            "doc_type": document.doc_type.value,
            "category": document.category.value,
        }
        if isinstance(document.metadata, dict):
            for tkey in ("source_version", "source_updated_at", "source_age_days"):
                if document.metadata.get(tkey) is not None:
                    doc_meta[tkey] = document.metadata[tkey]

        indexed = await self._vector.index_chunks(chunks, doc_meta)
        self._ledger.record_stage(doc_ver_id, IngestionStage.VECTOR_WRITTEN, {"indexed_chunks": indexed})
        self._ledger.record_stage(doc_ver_id, IngestionStage.ACTIVATED)

        # Persist canonical state in unified SQLite document registry
        try:
            upsert_document_record(
                document_id=doc_id,
                source_id=source_id,
                document_version_id=doc_ver_id,
                canonical_path=source_rel_path,
                filename=path.name,
                ext=path.suffix.lower(),
                content_sha256=content_sha,
                file_size_bytes=len(raw_bytes),
                corpus_version=self._corpus_version,
                chunk_count=indexed,
                vector_synced=(indexed > 0),
                graph_synced=graph_synced,
                status="active",
                source_type=source_type,
                source_url=source_url,
                uploaded_by=uploaded_by,
                last_error=graph_error if not graph_synced else None,
            )
        except Exception as reg_exc:
            logger.warning("Document registry write notice for %s: %s", path.name, reg_exc)

        # Event-driven cache invalidation upon activation (Configurable)
        if getattr(self._settings, "enable_cache_invalidation_on_ingest", True):
            try:
                from app.retrieval.cache import get_semantic_cache
                cache = get_semantic_cache()
                cache.invalidate(corpus_version=self._corpus_version)
                logger.info("Event hook: invalidated semantic cache for corpus_version=%s upon activation", self._corpus_version)
            except Exception as cache_exc:
                logger.warning("Cache invalidation hook notice: %s", cache_exc)

        document.metadata["indexed_chunks"] = indexed
        logger.info(
            "Ingested %s into %s: %d chunks, %d entities, %d relationships (doc_ver_id=%s, graph_synced=%s)",
            path.name, self._corpus_version, indexed, len(resolved), len(relationships), doc_ver_id, graph_synced,
        )
        return document
