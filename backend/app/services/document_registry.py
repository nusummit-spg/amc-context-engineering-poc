"""Canonical source document storage and SQLite document registry helpers."""

from __future__ import annotations

import json
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.contracts.identity import (
    compute_content_sha256,
    generate_document_id,
    generate_document_version_id,
    generate_source_id,
)
from app.core.database import SessionLocal
from app.schemas.documents_registry_table import (
    DocumentVersionRecord,
    IngestedDocument,
    IngestJobRecord,
)

SUPPORTED_NON_TABULAR_EXTS = frozenset({
    ".pdf",
    ".docx",
    ".doc",
    ".pptx",
    ".ppt",
    ".txt",
    ".md",
    ".json",
    ".eml",
    ".html",
    ".htm",
})

_SUBDIR_MAP = {
    ".pdf": "pdf",
    ".docx": "docx",
    ".doc": "docx",
    ".pptx": "pptx",
    ".ppt": "pptx",
    ".eml": "emails",
    ".txt": "text",
    ".md": "text",
    ".json": "text",
    ".html": "text",
    ".htm": "text",
}


def backend_root_dir() -> Path:
    """Resolve the absolute backend/ directory regardless of current working directory."""
    return Path(__file__).resolve().parent.parent.parent


def canonical_source_root() -> Path:
    """Return canonical root directory (backend/data/source_docs) and ensure layout exists."""
    root = backend_root_dir() / "data" / "source_docs"
    root.mkdir(parents=True, exist_ok=True)
    for sub in ("pdf", "docx", "pptx", "text", "emails"):
        (root / sub).mkdir(exist_ok=True)
    return root


def subdir_for_extension(ext: str) -> str:
    """Return canonical source_docs subdirectory name for a file extension."""
    return _SUBDIR_MAP.get((ext or "").lower(), "other")


def sanitize_filename(filename: str) -> str:
    """Return safe single-component filename stripped of path separators and control chars."""
    raw = os.path.basename((filename or "").replace("\\", "/")).strip()
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "_", raw).strip("._")
    if not cleaned:
        cleaned = "uploaded_document"
    if "." not in cleaned and "." in raw:
        ext = os.path.splitext(raw)[1].lower()
        cleaned = f"{cleaned}{ext}"
    return cleaned


def to_canonical_relative_path(path: Path) -> str:
    """Return POSIX path relative to source_docs root when inside it, else absolute POSIX."""
    resolved = path.resolve()
    root = canonical_source_root().resolve()
    try:
        return resolved.relative_to(root).as_posix()
    except ValueError:
        return resolved.as_posix()


def resolve_canonical_path(stored_path: str) -> Path:
    """Resolve a stored relative or absolute canonical path back to an absolute Path."""
    p = Path(stored_path)
    if p.is_absolute():
        return p
    candidate = canonical_source_root() / stored_path
    if candidate.exists():
        return candidate
    backend_cand = backend_root_dir() / stored_path
    if backend_cand.exists():
        return backend_cand
    return candidate


def resolve_document_identity(path: Path) -> tuple[str, str, str, str]:
    """Compute (canonical_rel_path, source_id, document_id, content_sha256) for a file."""
    canonical_rel = to_canonical_relative_path(path)
    source_id = generate_source_id(canonical_rel, namespace="corpus")
    document_id = generate_document_id(source_id)
    content_sha = compute_content_sha256(path.read_bytes()) if path.exists() and path.is_file() else ""
    return canonical_rel, source_id, document_id, content_sha


def stage_file_into_canonical_source_docs(
    source_path: Path,
    original_filename: Optional[str] = None,
    *,
    move: bool = False,
) -> Path:
    """Place a non-tabular file into backend/data/source_docs/<subdir>/<safe_name>.

    If source_path is already inside canonical_source_root(), it is returned in place.
    """
    src = source_path.resolve()
    root = canonical_source_root().resolve()
    try:
        src.relative_to(root)
        return src
    except ValueError:
        pass

    safe_name = sanitize_filename(original_filename or src.name)
    ext = Path(safe_name).suffix.lower() or src.suffix.lower()
    subdir = root / subdir_for_extension(ext)
    subdir.mkdir(parents=True, exist_ok=True)
    dest = subdir / safe_name

    if move:
        shutil.move(str(src), str(dest))
    else:
        shutil.copy2(str(src), str(dest))
    return dest


def save_bytes_into_canonical_source_docs(content: bytes, filename: str) -> Path:
    """Persist uploaded/crawled bytes directly under backend/data/source_docs/<subdir>/."""
    safe_name = sanitize_filename(filename)
    ext = Path(safe_name).suffix.lower()
    subdir = canonical_source_root() / subdir_for_extension(ext)
    subdir.mkdir(parents=True, exist_ok=True)
    dest = subdir / safe_name
    tmp = subdir / f".tmp_{safe_name}_{os.getpid()}"
    try:
        tmp.write_bytes(content)
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return dest


def ensure_registry_tables(db: Optional[Session] = None) -> None:
    """Create document registry / version / ingest_jobs tables if missing."""
    owns = db is None
    sess = db or SessionLocal()
    try:
        bind = sess.get_bind()
        if bind is not None:
            IngestedDocument.__table__.create(bind=bind, checkfirst=True)
            DocumentVersionRecord.__table__.create(bind=bind, checkfirst=True)
            IngestJobRecord.__table__.create(bind=bind, checkfirst=True)
    finally:
        if owns:
            sess.close()


def upsert_document_record(
    *,
    document_id: str,
    source_id: str,
    document_version_id: str,
    canonical_path: str,
    filename: str,
    ext: str,
    content_sha256: str,
    file_size_bytes: int,
    corpus_version: str,
    chunk_count: int,
    vector_synced: bool,
    graph_synced: bool,
    status: str = "active",
    source_type: str = "manual_upload",
    source_url: Optional[str] = None,
    uploaded_by: Optional[str] = None,
    last_error: Optional[str] = None,
    metadata: Optional[dict[str, Any]] = None,
    db: Optional[Session] = None,
) -> IngestedDocument:
    """Insert or update a canonical document record and its version history."""
    owns = db is None
    sess = db or SessionLocal()
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        ensure_registry_tables(sess)
        row = sess.get(IngestedDocument, document_id)
        if row is None:
            row = sess.query(IngestedDocument).filter(IngestedDocument.source_id == source_id).first()
        if row is None:
            row = IngestedDocument(
                document_id=document_id,
                source_id=source_id,
                document_version_id=document_version_id,
                created_at=now_iso,
            )
            sess.add(row)
        else:
            if row.document_version_id != document_version_id:
                prev_versions = (
                    sess.query(DocumentVersionRecord)
                    .filter(
                        DocumentVersionRecord.document_id == row.document_id,
                        DocumentVersionRecord.status == "ACTIVE",
                    )
                    .all()
                )
                for pv in prev_versions:
                    pv.status = "SUPERSEDED"
                    pv.superseded_at = now_iso

        row.source_id = source_id
        row.document_version_id = document_version_id
        row.source_type = source_type
        row.canonical_path = canonical_path
        row.filename = filename
        row.ext = ext
        row.source_url = source_url or row.source_url
        row.content_sha256 = content_sha256
        row.file_size_bytes = int(file_size_bytes)
        row.corpus_version = corpus_version
        row.chunk_count = int(chunk_count)
        row.vector_synced = bool(vector_synced)
        row.graph_synced = bool(graph_synced)
        row.status = status
        row.last_error = last_error
        if uploaded_by:
            row.uploaded_by = uploaded_by
        if metadata is not None:
            row.metadata_json = json.dumps(metadata, default=str)
        row.updated_at = now_iso
        if status != "deleted":
            row.deleted_at = None

        ver = sess.get(DocumentVersionRecord, document_version_id)
        if ver is None:
            ver = DocumentVersionRecord(
                document_version_id=document_version_id,
                document_id=row.document_id,
                source_id=source_id,
                content_sha256=content_sha256,
                canonical_path=canonical_path,
                chunk_count=int(chunk_count),
                status="ACTIVE" if status == "active" else status.upper(),
                created_at=now_iso,
            )
            sess.add(ver)
        else:
            ver.chunk_count = int(chunk_count)
            ver.status = "ACTIVE" if status == "active" else status.upper()
            ver.canonical_path = canonical_path
            ver.content_sha256 = content_sha256

        sess.commit()
        sess.refresh(row)
        return row
    except Exception:
        sess.rollback()
        raise
    finally:
        if owns:
            sess.close()


def find_document_by_identifier(identifier: str, db: Optional[Session] = None) -> Optional[IngestedDocument]:
    """Find a registered document by document_id, source_id, canonical_path, or filename."""
    owns = db is None
    sess = db or SessionLocal()
    ident = (identifier or "").strip()
    try:
        ensure_registry_tables(sess)
        row = sess.get(IngestedDocument, ident)
        if row:
            return row
        row = sess.query(IngestedDocument).filter(IngestedDocument.source_id == ident).first()
        if row:
            return row
        row = sess.query(IngestedDocument).filter(IngestedDocument.canonical_path == ident).first()
        if row:
            return row
        return (
            sess.query(IngestedDocument)
            .filter(IngestedDocument.filename == ident)
            .order_by(IngestedDocument.updated_at.desc())
            .first()
        )
    finally:
        if owns:
            sess.close()


def list_registered_documents(
    *,
    include_deleted: bool = False,
    db: Optional[Session] = None,
) -> list[dict[str, Any]]:
    """Return serialized document registry rows ordered by latest update."""
    owns = db is None
    sess = db or SessionLocal()
    try:
        ensure_registry_tables(sess)
        q = sess.query(IngestedDocument)
        if not include_deleted:
            q = q.filter(IngestedDocument.status != "deleted")
        rows = q.order_by(IngestedDocument.updated_at.desc()).all()
        out: list[dict[str, Any]] = []
        for r in rows:
            resolved = resolve_canonical_path(r.canonical_path)
            out.append({
                "document_id": r.document_id,
                "source_id": r.source_id,
                "document_version_id": r.document_version_id,
                "source_type": r.source_type,
                "canonical_path": r.canonical_path,
                "filename": r.filename,
                "ext": r.ext,
                "source_url": r.source_url,
                "content_sha256": r.content_sha256,
                "file_size_bytes": r.file_size_bytes,
                "corpus_version": r.corpus_version,
                "chunk_count": r.chunk_count,
                "vector_synced": bool(r.vector_synced),
                "graph_synced": bool(r.graph_synced),
                "disk_exists": resolved.exists(),
                "status": r.status,
                "last_error": r.last_error,
                "uploaded_by": r.uploaded_by,
                "created_at": r.created_at,
                "updated_at": r.updated_at,
                "deleted_at": r.deleted_at,
            })
        return out
    finally:
        if owns:
            sess.close()


def iter_canonical_source_files() -> list[Path]:
    """List all supported non-tabular files currently under backend/data/source_docs."""
    root = canonical_source_root()
    files: list[Path] = []
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.name.startswith("."):
            continue
        rel_parts = p.relative_to(root).parts
        if rel_parts and rel_parts[0] == "chunks":
            continue
        if p.suffix.lower() in SUPPORTED_NON_TABULAR_EXTS:
            files.append(p)
    return files


async def delete_document_everywhere(
    identifier: str,
    *,
    vector_store: Any = None,
    graph_client: Any = None,
    delete_source_file: bool = True,
) -> dict[str, Any]:
    """Delete or tomb-stone a document across FAISS, Neo4j/graph dump, SQL registry, and source_docs."""
    row = find_document_by_identifier(identifier)
    doc_id = row.document_id if row else identifier
    src_id = row.source_id if row else None
    canonical_rel = row.canonical_path if row else None
    filename = row.filename if row else identifier

    vectors_removed = 0
    if vector_store is not None:
        base_vs = getattr(vector_store, "client", vector_store)
        try:
            vectors_removed += await base_vs.delete_by_document_id(
                document_id=doc_id,
                source_id=src_id,
            )
            if filename and filename != doc_id:
                vectors_removed += await base_vs.delete_by_document_id(
                    document_id=filename,
                    source_id=src_id,
                )
        except Exception as exc:
            return {
                "deleted": False,
                "error": f"Vector deletion failed: {exc}",
                "document_id": doc_id,
            }

    graph_nodes_deleted = 0
    if graph_client is not None:
        try:
            res = await graph_client.run_write(
                """
                MATCH (d:Document)
                WHERE d.document_id = $doc_id
                   OR ($src_id IS NOT NULL AND d.source_id = $src_id)
                   OR ($fname IS NOT NULL AND d.filename = $fname)
                OPTIONAL MATCH (d)-[:HAS_VERSION]->(v:DocumentVersion)
                OPTIONAL MATCH (v)-[:CONTAINS]->(c:Chunk)
                WITH d, collect(DISTINCT v) AS vs, collect(DISTINCT c) AS cs
                FOREACH (c IN cs | DETACH DELETE c)
                FOREACH (v IN vs | DETACH DELETE v)
                DETACH DELETE d
                RETURN count(d) AS deleted_docs
                """,
                {"doc_id": doc_id, "src_id": src_id, "fname": filename},
            )
            if isinstance(res, list) and res:
                graph_nodes_deleted = int(res[0].get("deleted_docs", 0) or 0)
        except Exception:
            graph_nodes_deleted = 0

    file_deleted = False
    if delete_source_file and canonical_rel:
        fpath = resolve_canonical_path(canonical_rel)
        if fpath.exists() and fpath.is_file():
            try:
                fpath.unlink()
                file_deleted = True
            except OSError:
                file_deleted = False

    now_iso = datetime.now(timezone.utc).isoformat()
    sess = SessionLocal()
    try:
        ensure_registry_tables(sess)
        db_row = find_document_by_identifier(doc_id, db=sess)
        if db_row is not None:
            db_row.status = "deleted"
            db_row.vector_synced = False
            db_row.graph_synced = False
            db_row.chunk_count = 0
            db_row.deleted_at = now_iso
            db_row.updated_at = now_iso
            vers = (
                sess.query(DocumentVersionRecord)
                .filter(DocumentVersionRecord.document_id == db_row.document_id)
                .all()
            )
            for v in vers:
                v.status = "DELETED"
            sess.commit()
    finally:
        sess.close()

    return {
        "deleted": True,
        "document_id": doc_id,
        "source_id": src_id,
        "filename": filename,
        "vectors_removed": vectors_removed,
        "graph_docs_deleted": graph_nodes_deleted,
        "file_deleted": file_deleted,
    }


def compute_sync_status(vector_store: Any = None, graph_client: Any = None) -> dict[str, Any]:
    """Inspect real-time consistency across source_docs, SQL registry, FAISS index, and payloads."""
    import faiss

    disk_files = iter_canonical_source_files()
    disk_by_rel = {to_canonical_relative_path(p): p for p in disk_files}

    sess = SessionLocal()
    try:
        ensure_registry_tables(sess)
        db_rows = sess.query(IngestedDocument).filter(IngestedDocument.status != "deleted").all()
        db_by_rel = {r.canonical_path: r for r in db_rows}
        db_total = len(db_rows)
        db_unsynced_vector = [r.filename for r in db_rows if not r.vector_synced or r.chunk_count <= 0]
        db_unsynced_graph = [r.filename for r in db_rows if not r.graph_synced]
    finally:
        sess.close()

    disk_only = sorted(rel for rel in disk_by_rel if rel not in db_by_rel)
    db_missing_disk = sorted(
        rel for rel in db_by_rel if not resolve_canonical_path(rel).exists()
    )

    index_ntotal = 0
    payload_count = 0
    orphan_index_ids = 0
    orphan_payload_ids = 0
    duplicate_vector_ids = 0
    synthetic_patch_chunks = 0
    vector_doc_keys: set[str] = set()

    if vector_store is not None:
        base_vs = getattr(vector_store, "client", vector_store)
        idx = getattr(base_vs, "_index", None)
        payloads = getattr(base_vs, "_payloads", {}) or {}
        payload_count = len(payloads)
        payload_keys = set(payloads.keys())
        index_ids_set: set[int] = set()

        if idx is not None:
            index_ntotal = int(getattr(idx, "ntotal", 0) or 0)
            if index_ntotal > 0 and hasattr(idx, "id_map"):
                try:
                    id_arr = faiss.vector_to_array(idx.id_map).tolist()
                    index_ids_set = set(int(x) for x in id_arr)
                    duplicate_vector_ids = max(0, len(id_arr) - len(index_ids_set))
                except Exception:
                    index_ids_set = set()

        if index_ids_set:
            orphan_index_ids = len(index_ids_set - payload_keys)
            orphan_payload_ids = len(payload_keys - index_ids_set)

        for p in payloads.values():
            if not isinstance(p, dict):
                continue
            cid = str(p.get("chunk_id") or "")
            if cid.startswith("synthetic_patch_"):
                synthetic_patch_chunks += 1
                continue
            for k in ("document_id", "source_id", "source_filename"):
                val = p.get(k)
                if val:
                    vector_doc_keys.add(str(val))

    db_missing_in_vector = []
    for rel, row in db_by_rel.items():
        if not ({row.document_id, row.source_id, row.filename} & vector_doc_keys):
            db_missing_in_vector.append(row.filename)

    vector_index_payload_parity = (
        index_ntotal == payload_count
        and orphan_index_ids == 0
        and orphan_payload_ids == 0
        and duplicate_vector_ids == 0
    )
    in_sync = (
        vector_index_payload_parity
        and len(disk_only) == 0
        and len(db_missing_disk) == 0
        and len(db_missing_in_vector) == 0
    )

    graph_reachable = False
    if graph_client is not None:
        graph_reachable = bool(getattr(graph_client, "_driver", None) is not None)

    return {
        "in_sync": in_sync,
        "source_docs_count": len(disk_files),
        "registered_documents_count": db_total,
        "vector_index_ntotal": index_ntotal,
        "vector_payload_count": payload_count,
        "vector_index_payload_parity": vector_index_payload_parity,
        "orphan_index_ids": orphan_index_ids,
        "orphan_payload_ids": orphan_payload_ids,
        "duplicate_vector_ids": duplicate_vector_ids,
        "synthetic_patch_chunks": synthetic_patch_chunks,
        "disk_only_files": disk_only,
        "db_missing_disk": db_missing_disk,
        "db_missing_in_vector": sorted(db_missing_in_vector),
        "db_unsynced_vector": sorted(db_unsynced_vector),
        "db_unsynced_graph": sorted(db_unsynced_graph),
        "graph_connected": graph_reachable,
    }
