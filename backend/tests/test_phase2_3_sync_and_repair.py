"""Phase 1-3 backend tests: durable repair adapter, canonical ingest, sync & deletion."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
import pytest

from app.core.adapters import SQLAlchemyPatchCacheAdapter
from app.engine.sebi_feed_ingester import SEBIFeedIngester
from app.ingestion.pipeline import IngestionPipeline
from app.extraction.classifier import ClassificationResult
from app.models.documents import DocumentCategory
from app.services.document_registry import (
    compute_sync_status,
    delete_document_everywhere,
    find_document_by_identifier,
    save_bytes_into_canonical_source_docs,
)
from app.tasks.queue import IngestQueue
from app.vector.client import VectorStore


@pytest.mark.asyncio
async def test_sqlalchemy_patch_cache_adapter_shares_db(tmp_path):
    kv_path = str(tmp_path / "aux_kv.sqlite")
    adapter = SQLAlchemyPatchCacheAdapter(kv_db_path=kv_path)
    test_id = "patch_phase1_durability_test"
    key = f"amc_repair:{test_id}"
    payload = {
        "patch_id": test_id,
        "entity_id": "INF_TEST_01",
        "attribute": "ter",
        "corrected_value": "0.75%",
        "status": "ACTIVE",
    }
    try:
        await adapter.set(key, payload)
        loaded = await adapter.get(key)
        assert loaded is not None
        assert loaded["corrected_value"] == "0.75%"
        assert key in await adapter.get_keys_by_pattern("amc_repair:*")
    finally:
        await adapter.delete(key)
        await adapter.close()


@pytest.mark.asyncio
async def test_ingest_queue_single_task_done_and_worker(tmp_path):
    q = IngestQueue(max_queue_size=10)
    processed = []

    class DummyPipeline:
        async def ingest_file(self, path: Path, **kwargs):
            processed.append(path.name)
            doc = MagicMock()
            doc.metadata = {"indexed_chunks": 3}
            return doc

    q.bind_pipeline(DummyPipeline())
    q.start()
    f1 = tmp_path / "doc1.txt"
    f2 = tmp_path / "doc2.txt"
    f1.write_text("hello world", encoding="utf-8")
    f2.write_text("second file", encoding="utf-8")

    j1 = q.enqueue([f1], source="test", triggered_by="pytest")
    j2 = q.enqueue([f2], source="test", triggered_by="pytest")
    try:
        await q._queue.join()
        await q.stop()

        assert processed == ["doc1.txt", "doc2.txt"]
        assert j1.status == "completed" and j1.docs_done == 1 and j1.chunks_added == 3
        assert j2.status == "completed" and j2.docs_done == 1 and j2.chunks_added == 3
    finally:
        from app.core.database import SessionLocal
        from app.schemas.documents_registry_table import IngestJobRecord
        db = SessionLocal()
        try:
            db.query(IngestJobRecord).filter(IngestJobRecord.job_id.in_([j1.job_id, j2.job_id])).delete(synchronize_session=False)
            db.commit()
        finally:
            db.close()


@pytest.mark.asyncio
async def test_vector_store_evict_and_document_delete(tmp_path):
    vs_dir = str(tmp_path / "vec_store")
    vs = VectorStore(faiss_dir=vs_dir, corpus_version="test_corpus")
    ids = await vs.add([
        {"chunk_id": "c1", "document_id": "doc_A", "text": "HDFC Flexi Cap TER is 1.45%"},
        {"chunk_id": "c2", "document_id": "doc_A", "text": "Exit load is 1% within 1 year"},
        {"chunk_id": "c3", "document_id": "doc_B", "text": "SBI Bluechip fund details"},
    ])
    assert len(ids) == 3
    assert vs._index.ntotal == 3 and len(vs._payloads) == 3

    await vs.ingest_synthetic_patch_chunk(
        patch_id="p_syn_1",
        entity_id="HDFC Flexi Cap",
        attribute="ter",
        value="1.25%",
        context_snippet="TER is 1.25% (was 1.45%)",
    )
    assert vs._index.ntotal == 4 and len(vs._payloads) == 4
    assert await vs.evict_synthetic_patch_chunk("p_syn_1") is True
    assert vs._index.ntotal == 3 and len(vs._payloads) == 3

    removed = await vs.delete_by_document_id("doc_A")
    assert removed == 2
    assert vs._index.ntotal == 1 and len(vs._payloads) == 1


@pytest.mark.asyncio
async def test_canonical_pipeline_ingest_update_and_delete(tmp_path):
    corpus_ver = f"pytest_{tmp_path.name}"
    vs = VectorStore(faiss_dir=str(tmp_path / "vec"), corpus_version=corpus_ver)
    graph = MagicMock()
    graph._driver = None  # Offline neo4j fallback honesty check
    classifier = MagicMock()
    classifier.classify = AsyncMock(return_value=ClassificationResult(
        category=DocumentCategory.OTHER, taxonomy_paths=["Compliance/SEBI"]
    ))
    entity_extractor = MagicMock()
    entity_extractor.extract = AsyncMock(return_value=[])
    resolver = MagicMock()
    resolver.resolve_all = AsyncMock(return_value=[])
    rel_extractor = MagicMock()
    rel_extractor.extract = AsyncMock(return_value=[])

    pipeline = IngestionPipeline(
        vector_store=vs,
        graph_client=graph,
        classifier=classifier,
        entity_extractor=entity_extractor,
        resolver=resolver,
        relationship_extractor=rel_extractor,
        corpus_version=corpus_ver,
    )

    test_name = "_pytest_canonical_sync_doc.txt"
    saved = save_bytes_into_canonical_source_docs(
        b"SEBI Circular 123: Total Expense Ratio limit updated to 1.05%.",
        test_name,
    )
    doc_ids_to_clean = set()
    try:
        doc1 = await pipeline.ingest_file(saved, source_type="manual_upload", uploaded_by="pytest")
        doc_ids_to_clean.add(doc1.document_id)
        assert vs._index.ntotal >= 1
        assert vs._index.ntotal == len(vs._payloads)
        reg = find_document_by_identifier(doc1.document_id)
        assert reg is not None and reg.vector_synced is True and reg.graph_synced is False

        # Update file content -> old version chunks must be evicted cleanly before adding v2
        saved.write_text("SEBI Circular 123 Amended: Total Expense Ratio limit updated to 0.95%.", encoding="utf-8")
        doc2 = await pipeline.ingest_file(saved, source_type="manual_upload", uploaded_by="pytest")
        doc_ids_to_clean.add(doc2.document_id)
        assert doc2.document_id == doc1.document_id
        assert doc2.document_version_id != doc1.document_version_id
        chunks_for_doc = await vs.get_document_chunks(doc2.document_id)
        assert chunks_for_doc
        assert [c.get("document_version_id") for c in chunks_for_doc] == [doc2.document_version_id] * len(chunks_for_doc)

        del_res = await delete_document_everywhere(
            doc2.document_id,
            vector_store=vs,
            graph_client=None,
            delete_source_file=True,
        )
        assert del_res["deleted"] is True and del_res["file_deleted"] is True
        assert vs._index.ntotal == 0 and len(vs._payloads) == 0
    finally:
        if saved.exists():
            saved.unlink()
        from app.core.database import SessionLocal
        from app.schemas.documents_registry_table import DocumentVersionRecord, IngestedDocument
        db = SessionLocal()
        try:
            rows = db.query(IngestedDocument).filter(IngestedDocument.filename.in_([test_name, saved.name])).all()
            doc_ids = set(doc_ids_to_clean) | {r.document_id for r in rows}
            if doc_ids:
                db.query(DocumentVersionRecord).filter(DocumentVersionRecord.document_id.in_(list(doc_ids))).delete(synchronize_session=False)
                db.query(IngestedDocument).filter(IngestedDocument.document_id.in_(list(doc_ids))).delete(synchronize_session=False)
                db.commit()
        finally:
            db.close()
        import shutil
        corpus_dir = Path("data/corpora") / corpus_ver
        if corpus_dir.exists():
            shutil.rmtree(corpus_dir, ignore_errors=True)
        old_corpus_dir = Path("data/corpora/test_corpus_v2")
        if old_corpus_dir.exists():
            shutil.rmtree(old_corpus_dir, ignore_errors=True)


def test_sebi_html_pdf_extraction_and_sync_status():
    html = '<html><body><a href="/web/?file=https://www.sebi.gov.in/sebi_data/attachdocs/circ.pdf">Download PDF</a></body></html>'
    link = SEBIFeedIngester._extract_pdf_link_from_html("https://www.sebi.gov.in/legal/circulars/test.html", html)
    assert link == "https://www.sebi.gov.in/sebi_data/attachdocs/circ.pdf"

    status_report = compute_sync_status()
    assert status_report["source_docs_count"] >= 33


@pytest.mark.asyncio
async def test_admin_ingestion_endpoints_sync_upload_delete():
    from unittest.mock import patch
    from httpx import ASGITransport, AsyncClient
    from app.api import deps
    from app.auth.service import AuthenticatedUser
    from app.main import create_app
    from app.services.document_registry import canonical_source_root

    deps.init_container()
    app = create_app()
    admin_user = AuthenticatedUser(
        username="pytest_admin",
        display_name="Pytest Admin",
        role="admin",
        department="Compliance",
        email="pytest@amc.com",
        avatar_initials="PA",
        status="Active",
    )
    app.dependency_overrides[deps.get_current_user] = lambda: admin_user

    uploaded_doc_id = None
    expected_path = canonical_source_root() / "text" / "pytest_admin_api_upload.txt"
    mock_job = MagicMock(job_id="pytest_mock_job_1", status="queued")

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            sync_resp = await client.get("/api/admin/ingestion/sync-status")
            assert sync_resp.status_code == 200, sync_resp.text
            sync_data = sync_resp.json()
            assert sync_data["source_docs_count"] >= 33
            assert sync_data["vector_index_ntotal"] >= 6081

            stale_resp = await client.post("/api/admin/ingestion/staleness", json={"threshold_hours": 24})
            assert stale_resp.status_code == 200, stale_resp.text
            stale_data = stale_resp.json()
            assert stale_data["sync_status"]["vector_index_ntotal"] == sync_data["vector_index_ntotal"]

            with patch("app.tasks.queue.ingest_queue.enqueue", return_value=mock_job) as mock_enq:
                up_resp = await client.post(
                    "/api/admin/ingestion/upload",
                    files={"file": ("pytest_admin_api_upload.txt", b"SEBI TER API test circular 0.85%", "text/plain")},
                )
            assert up_resp.status_code == 200, up_resp.text
            up_data = up_resp.json()
            assert up_data["status"] == "accepted"
            assert up_data["job_id"] == "pytest_mock_job_1"
            uploaded_doc_id = up_data["document_id"]
            assert expected_path.exists()
            mock_enq.assert_called_once()

            del_resp = await client.delete(f"/api/admin/ingestion/documents/{uploaded_doc_id}?delete_source_file=true")
            assert del_resp.status_code == 200, del_resp.text
            del_data = del_resp.json()
            assert del_data["deleted"] is True
            assert del_data["file_deleted"] is True
    finally:
        app.dependency_overrides.clear()
        if expected_path.exists():
            expected_path.unlink()
        if uploaded_doc_id:
            from app.core.database import SessionLocal
            from app.schemas.documents_registry_table import DocumentVersionRecord, IngestedDocument
            db = SessionLocal()
            try:
                db.query(DocumentVersionRecord).filter(DocumentVersionRecord.document_id == uploaded_doc_id).delete(synchronize_session=False)
                db.query(IngestedDocument).filter(IngestedDocument.document_id == uploaded_doc_id).delete(synchronize_session=False)
                db.commit()
            finally:
                db.close()
