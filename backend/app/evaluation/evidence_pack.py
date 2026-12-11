# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
#
# Author: NuSummit Developers
#
# ===========================================================================
"""Shared evidence-pack builder for Tiered Evaluation and Batch Consumer.

Centralizes extraction of chunks, chunk IDs, document IDs, source currency
metadata, graph facts, and structured rows from persisted QueryEvidence rows.
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional


def _maybe_json(val: Any) -> Any:
    """Safely parse JSON strings persisted in SQLite or mock fixtures."""
    if isinstance(val, str):
        stripped = val.strip()
        if not stripped:
            return None
        try:
            return json.loads(stripped)
        except Exception:
            return val
    return val


def build_evidence_pack_from_query_evidence(evidence: Any) -> Dict[str, Any]:
    """Assemble an EvaluationRouter-compatible evidence pack from QueryEvidence."""
    assembled = _maybe_json(getattr(evidence, "assembled_context_json", None))
    synthesis = _maybe_json(getattr(evidence, "synthesis_output_json", None))
    graph_hl = _maybe_json(getattr(evidence, "graph_highlight_json", None))

    chunks_list: List[Dict[str, Any]] = []
    context_parts: List[str] = []
    source_age_days = None
    source_updated_at = None
    facts: List[Dict[str, Any]] = []
    structured_rows: List[Dict[str, Any]] = []

    if isinstance(assembled, list):
        for item in assembled:
            if isinstance(item, dict):
                chunks_list.append(item)
                txt = item.get("content") or item.get("text") or item.get("verbatim_text") or item.get("snippet") or ""
                if txt:
                    context_parts.append(str(txt))
            elif isinstance(item, str) and item.strip():
                chunks_list.append({"text": item})
                context_parts.append(item)
    elif isinstance(assembled, dict):
        if assembled.get("source_age_days") is not None:
            source_age_days = assembled.get("source_age_days")
        source_updated_at = assembled.get("source_updated_at") or assembled.get("updated_at")
        raw_chunks = assembled.get("chunks") or assembled.get("sources") or assembled.get("context_items") or []
        if isinstance(raw_chunks, list):
            for ch in raw_chunks:
                if isinstance(ch, dict):
                    chunks_list.append(ch)
                elif isinstance(ch, str) and ch.strip():
                    chunks_list.append({"text": ch})
        elif assembled and not raw_chunks:
            chunks_list = [assembled]
        ctx_str = assembled.get("context") or assembled.get("context_text") or ""
        if ctx_str:
            context_parts.append(str(ctx_str))
        else:
            for ch in chunks_list:
                txt = ch.get("content") or ch.get("text") or ch.get("verbatim_text") or ch.get("snippet") or ""
                if txt:
                    context_parts.append(str(txt))
        if isinstance(assembled.get("facts"), list):
            facts.extend(assembled["facts"])
        if isinstance(assembled.get("graph_facts"), list):
            facts.extend(assembled["graph_facts"])
        if isinstance(assembled.get("structured_rows"), list):
            structured_rows.extend(r for r in assembled["structured_rows"] if isinstance(r, dict))

    response_str = ""
    if isinstance(synthesis, dict):
        response_str = str(
            synthesis.get("answer")
            or synthesis.get("response")
            or synthesis.get("response_text")
            or synthesis.get("text")
            or ""
        )
        if isinstance(synthesis.get("structured_rows"), list) and not structured_rows:
            structured_rows.extend(r for r in synthesis["structured_rows"] if isinstance(r, dict))
        if not chunks_list and isinstance(synthesis.get("provenance"), list):
            chunks_list.extend(p for p in synthesis["provenance"] if isinstance(p, dict))
    elif synthesis is not None:
        response_str = str(synthesis)

    if isinstance(graph_hl, dict):
        for edge_key in ("edges", "edges_used_in_prompt", "triplet_table"):
            edge_list = graph_hl.get(edge_key)
            if isinstance(edge_list, list) and edge_list:
                for e in edge_list:
                    if not isinstance(e, dict):
                        continue
                    subj = e.get("s") or e.get("subject") or ""
                    rel = e.get("rel") or e.get("predicate") or ""
                    obj = e.get("o") or e.get("object") or ""
                    if subj or obj:
                        facts.append({
                            "subject": subj,
                            "predicate": rel,
                            "object": obj,
                            "statement": f"{subj} {rel} {obj}".strip(),
                        })
                break

    normalized_chunks: List[Dict[str, Any]] = []
    chunk_ids: List[str] = []
    document_ids: List[str] = []
    entity_id: Optional[str] = None
    entity_name: Optional[str] = None

    for idx, ch in enumerate(chunks_list):
        if not isinstance(ch, dict):
            continue
        cid = ch.get("chunk_id") or ch.get("id")
        if cid:
            chunk_ids.append(str(cid))
        did = ch.get("document_id") or ch.get("doc_id") or ch.get("doc") or ch.get("name")
        if did and str(did) not in document_ids:
            document_ids.append(str(did))
        if not entity_id and ch.get("entity_id"):
            entity_id = str(ch["entity_id"])
        if not entity_name and (ch.get("entity_name") or ch.get("document_title")):
            entity_name = str(ch.get("entity_name") or ch.get("document_title"))

        text_val = ch.get("text") or ch.get("content") or ch.get("verbatim_text") or ch.get("snippet") or ""
        norm: Dict[str, Any] = {
            "chunk_id": str(cid) if cid else f"chk_{idx}",
            "document_id": str(did) if did else None,
            "text": str(text_val),
            "score": ch.get("score", 0.0),
        }
        for ts_key in ("source_age_days", "source_updated_at", "updated_at", "indexed_at", "metadata"):
            if ch.get(ts_key) is not None:
                norm[ts_key] = ch[ts_key]
        normalized_chunks.append(norm)

    if isinstance(graph_hl, dict) and not entity_name:
        ents = graph_hl.get("entities") or graph_hl.get("node_names") or []
        if isinstance(ents, list) and ents:
            entity_name = str(ents[0])

    # Preserve chunk_ids order without duplicates
    dedup_chunk_ids = list(dict.fromkeys(chunk_ids))

    pack: Dict[str, Any] = {
        "response_id": getattr(evidence, "response_id", None),
        "response_text": response_str,
        "query": getattr(evidence, "query_text", None) or "",
        "context": " ".join(part for part in context_parts if part),
        "chunks": normalized_chunks,
        "chunk_ids": dedup_chunk_ids,
        "document_ids": document_ids,
        "facts": facts,
        "structured_rows": structured_rows,
        "intent": getattr(evidence, "query_intent", None) or getattr(evidence, "query_type", None),
        "entity_id": entity_id,
        "entity_name": entity_name,
        "tenant_id": getattr(evidence, "tenant_id", None),
    }
    if source_age_days is not None:
        pack["source_age_days"] = source_age_days
    if source_updated_at is not None:
        pack["source_updated_at"] = source_updated_at
    return pack
