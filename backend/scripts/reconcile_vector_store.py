"""Reconcile FAISS index.faiss, payloads.json, source_docs/, and SQLite document registry.

Usage:
    python scripts/reconcile_vector_store.py --dry-run
    python scripts/reconcile_vector_store.py --apply
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import faiss
import numpy as np

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.contracts.identity import generate_document_version_id  # noqa: E402
from app.core.database import SessionLocal  # noqa: E402
from app.schemas.documents_registry_table import IngestedDocument  # noqa: E402
from app.services.document_registry import (  # noqa: E402
    SUPPORTED_NON_TABULAR_EXTS,
    canonical_source_root,
    ensure_registry_tables,
    resolve_document_identity,
    upsert_document_record,
)

TABULAR_EXTS = (".csv", ".xlsx", ".xls")


def _extract_id_map(index: faiss.Index) -> list[int]:
    if not hasattr(index, "id_map"):
        return list(range(index.ntotal))
    return [int(x) for x in faiss.vector_to_array(index.id_map).tolist()]


def main() -> int:
    parser = argparse.ArgumentParser(description="Reconcile vector store & seed document registry.")
    parser.add_argument("--corpus-version", default="v2_baseline_20260814")
    parser.add_argument("--apply", action="store_true", help="Persist backup + reconciled FAISS/payloads/DB.")
    parser.add_argument("--dry-run", action="store_true", help="Inspect mismatches without writing files.")
    args = parser.parse_args()

    do_apply = bool(args.apply and not args.dry_run)
    vs_dir = BACKEND_DIR / "data" / "vector_store" / args.corpus_version
    idx_path = vs_dir / "index.faiss"
    pay_path = vs_dir / "payloads.json"

    if not idx_path.exists() or not pay_path.exists():
        print(f"Missing vector store artifacts in {vs_dir}")
        return 1

    raw_idx = faiss.read_index(str(idx_path))
    with open(pay_path, "r", encoding="utf-8") as fh:
        payloads = {int(k): v for k, v in json.load(fh).items()}

    raw_ids = _extract_id_map(raw_idx)
    id_counts: dict[int, list[int]] = defaultdict(list)
    for pos, fid in enumerate(raw_ids):
        id_counts[fid].append(pos)

    unique_index_ids = set(id_counts.keys())
    payload_ids = set(payloads.keys())
    dup_ids = {fid: positions for fid, positions in id_counts.items() if len(positions) > 1}
    orphan_index_ids = sorted(unique_index_ids - payload_ids)
    orphan_payload_ids = sorted(payload_ids - unique_index_ids)
    matched_ids = sorted(unique_index_ids & payload_ids)

    # Index canonical source_docs files (skip internal source_docs/chunks directory)
    root = canonical_source_root()
    disk_files = [
        p for p in sorted(root.rglob("*"))
        if (
            p.is_file()
            and not p.name.startswith(".")
            and p.relative_to(root).parts[0] != "chunks"
            and p.suffix.lower() in SUPPORTED_NON_TABULAR_EXTS
        )
    ]
    by_name: dict[str, Path] = {p.name.lower(): p for p in disk_files}

    print(f"=== Vector Store Reconciliation ({'APPLY' if do_apply else 'DRY-RUN'}) ===")
    print(f"index.faiss ntotal       : {raw_idx.ntotal} (unique IDs={len(unique_index_ids)}, duplicate IDs={len(dup_ids)})")
    print(f"payloads.json count      : {len(payloads)}")
    print(f"orphan index IDs         : {len(orphan_index_ids)}")
    print(f"orphan payload IDs       : {len(orphan_payload_ids)}")
    print(f"matched unique IDs       : {len(matched_ids)}")
    print(f"canonical non-CSV files  : {len(disk_files)}")

    # Group matched payloads cleanly
    kept_entries: list[tuple[int, int, dict]] = []
    skipped_tabular = 0
    synthetic_kept = 0
    chunks_per_file: dict[str, int] = defaultdict(int)
    unmatched_payload_docs: set[str] = set()

    file_identities: dict[Path, tuple[str, str, str, str, str]] = {}
    for p in disk_files:
        rel, src_id, doc_id, sha = resolve_document_identity(p)
        ver_id = generate_document_version_id(doc_id, sha)
        file_identities[p] = (rel, src_id, doc_id, sha, ver_id)

    for fid in matched_ids:
        payload = dict(payloads[fid])
        doc_label = str(payload.get("source_filename") or payload.get("document_id") or "")
        chunk_id = str(payload.get("chunk_id") or "")

        if doc_label.lower().endswith(TABULAR_EXTS) and not chunk_id.startswith("synthetic_patch_"):
            skipped_tabular += 1
            continue

        pos = id_counts[fid][0]
        if chunk_id.startswith("synthetic_patch_"):
            synthetic_kept += 1
            payload.setdefault("corpus_version", args.corpus_version)
            kept_entries.append((fid, pos, payload))
            continue

        disk_match = by_name.get(doc_label.lower())
        if disk_match is not None:
            rel, src_id, doc_id, sha, ver_id = file_identities[disk_match]
            payload["document_id"] = doc_id
            payload["source_id"] = src_id
            payload["document_version_id"] = ver_id
            payload["content_sha256"] = sha
            payload["source_filename"] = disk_match.name
            payload["canonical_path"] = rel
            payload["corpus_version"] = args.corpus_version
            chunks_per_file[rel] += 1
        else:
            unmatched_payload_docs.add(doc_label or chunk_id)
            payload.setdefault("corpus_version", args.corpus_version)

        kept_entries.append((fid, pos, payload))

    print(f"kept clean vectors       : {len(kept_entries)} (synthetic_patch={synthetic_kept}, skipped_tabular={skipped_tabular})")
    print(f"matched disk files       : {len(chunks_per_file)} / {len(disk_files)}")
    disk_unindexed = [file_identities[p][0] for p in disk_files if file_identities[p][0] not in chunks_per_file]
    print(f"disk files w/o vectors   : {len(disk_unindexed)} -> {disk_unindexed}")
    print(f"vector docs not on disk  : {sorted(unmatched_payload_docs)}")

    if not do_apply:
        return 0

    # Backup before modifying
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    backup_dir = vs_dir.parent / f"{args.corpus_version}_backup_{ts}"
    backup_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(idx_path, backup_dir / "index.faiss")
    shutil.copy2(pay_path, backup_dir / "payloads.json")
    print(f"Backup written to: {backup_dir}")

    # Rebuild dense clean IndexIDMap2 preserving exact kept vectors
    dim = raw_idx.d
    new_index = faiss.IndexIDMap2(faiss.IndexFlatIP(dim))
    if isinstance(raw_idx, (faiss.IndexIDMap, faiss.IndexIDMap2)):
        flat_base = faiss.downcast_index(raw_idx.index)
    else:
        flat_base = raw_idx

    vecs = np.zeros((len(kept_entries), dim), dtype="float32")
    new_ids = np.arange(len(kept_entries), dtype="int64")
    clean_payloads: dict[str, dict] = {}
    for new_fid, (old_fid, pos, payload) in enumerate(kept_entries):
        try:
            vecs[new_fid] = raw_idx.reconstruct(old_fid)
        except Exception:
            vecs[new_fid] = flat_base.reconstruct(pos)
        clean_payloads[str(new_fid)] = payload

    if len(kept_entries) > 0:
        new_index.add_with_ids(vecs, new_ids)

    tmp_idx = str(idx_path) + ".tmp"
    tmp_pay = str(pay_path) + ".tmp"
    faiss.write_index(new_index, tmp_idx)
    with open(tmp_pay, "w", encoding="utf-8") as fh:
        json.dump(clean_payloads, fh, ensure_ascii=False)
    import os
    os.replace(tmp_idx, idx_path)
    os.replace(tmp_pay, pay_path)

    # Update DB registry + corpus ledger
    ensure_registry_tables()
    sess = SessionLocal()
    ledger_entries = {}
    try:
        for p in disk_files:
            rel, src_id, doc_id, sha, ver_id = file_identities[p]
            chunk_cnt = chunks_per_file.get(rel, 0)
            has_vectors = chunk_cnt > 0
            upsert_document_record(
                document_id=doc_id,
                source_id=src_id,
                document_version_id=ver_id,
                canonical_path=rel,
                filename=p.name,
                ext=p.suffix.lower(),
                content_sha256=sha,
                file_size_bytes=p.stat().st_size,
                corpus_version=args.corpus_version,
                chunk_count=chunk_cnt,
                vector_synced=has_vectors,
                graph_synced=False,
                status="active" if has_vectors else "pending",
                source_type="corpus_seed",
                db=sess,
            )
            if has_vectors:
                ledger_entries[source_key := src_id] = {
                    "source_id": src_id,
                    "document_id": doc_id,
                    "document_version_id": ver_id,
                    "content_sha256": sha,
                    "path": rel,
                    "stage": "ACTIVATED",
                    "chunk_count": chunk_cnt,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
        seeded_count = sess.query(IngestedDocument).count()
    finally:
        sess.close()

    ledger_path = BACKEND_DIR / "data" / "corpora" / args.corpus_version / "ledger.json"
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with open(ledger_path, "w", encoding="utf-8") as fh:
        json.dump({"corpus_version": args.corpus_version, "entries": ledger_entries}, fh, indent=2)

    print(f"Reconciled FAISS ntotal={new_index.ntotal}, payloads={len(clean_payloads)}, DB docs={seeded_count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
