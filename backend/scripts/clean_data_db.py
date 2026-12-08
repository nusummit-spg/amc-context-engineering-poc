#!/usr/bin/env python
# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
#
# Script: clean_data_db.py
# Description: Complete and selective cleanup utility for the application while
#              preserving its database schema, tables, columns, and relations.
#              - Clears all feedback records, feedback issues & category counts
#              - Clears all repair tasks, repair proposals, reindex/outbox jobs & review_queue.db
#              - Clears all repair/correction patches (data.db, memory, Redis, Repair Engine, Neo4j ShadowPatch)
#              - Deletes all recent chat conversations & disk artifacts
#              - Clears the entire intent cache & cached data stores
#              - Truncates application records in data.db (preserving schemas & alembic_version)
#              - Keeps only 'amc_admin' (Compliance@2026) and clears all data for that user
#              - Supports selective flags (--clear-feedback-issues, --clear-repair-tasks,
#                --clear-repair-patches, --user <username>)
#              - Recursively deletes all __pycache__ directories
#              - Clears backend & repair-engine log files without disrupting future logging
#              - Synchronizes running backend (8000) & repair-engine (8002) runtime caches
#              - Verifies amc_admin account authentication accessibility
# ===========================================================================
"""Operational and maintenance script for complete and selective application cleanup."""

import argparse
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import stat
import sys
from typing import Any, Dict, List, Optional, Set, Tuple

# Ensure UTF-8 output if console supports reconfiguration
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

# Setup base paths
BACKEND_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = BACKEND_DIR.parent
sys.path.insert(0, str(BACKEND_DIR))

# Default path configurations
DEFAULT_DB_PATH = BACKEND_DIR / "data.db"
DEFAULT_REVIEW_QUEUE_DB_PATH = BACKEND_DIR / "app" / "data" / "review_queue.db"
DEFAULT_PROVENANCE_DB_PATH = BACKEND_DIR / "app" / "engine" / "logs" / "provenance.db"
DEFAULT_BACKEND_LOGS_DIR = BACKEND_DIR / "logs"
DEFAULT_ROOT_LOGS_DIR = PROJECT_ROOT / "logs"
DEFAULT_REPAIR_ENGINE_DIR = PROJECT_ROOT / "packages" / "amc-repair-engine"
DEFAULT_CHAT_SESSIONS_DIR = DEFAULT_BACKEND_LOGS_DIR / "chat_sessions"
DEFAULT_CHAT_EVIDENCE_DIR = DEFAULT_BACKEND_LOGS_DIR / "chat_query_evidence"
DEFAULT_CACHE_DIR = BACKEND_DIR / "cache"
DEFAULT_USERS_RBAC_PATH = BACKEND_DIR / "config" / "users_rbac.json"
DEFAULT_USERS_DATA_PATH = BACKEND_DIR / "app" / "auth" / "data" / "users.json"

DEFAULT_BACKEND_URL = os.getenv("BACKEND_URL", "http://localhost:8000")
DEFAULT_REPAIR_SERVICE_URL = os.getenv("REPAIR_SERVICE_URL", "http://localhost:8002")

# Target administrative account specifications
AMC_ADMIN_USERNAME = "amc_admin"
AMC_ADMIN_PASSWORD = "Compliance@2026"
AMC_ADMIN_ROLE = "Compliance & Regulatory Officer"
AMC_ADMIN_DEPARTMENT = "Regulatory & Legal Compliance"
AMC_ADMIN_EMAIL = "amc_admin@amc.com"
AMC_ADMIN_DISPLAY_NAME = "AMC Administrator"
AMC_ADMIN_AVATAR = "AA"

# Domain-grouped tables in dependency-safe deletion order
FEEDBACK_TABLES = [
    "feedback_issue_category_counts",
    "feedback_publication_link_v2",
    "pilot_feedback_v40",
    "response_feedback",
    "feedback_issues",
    "unified_evaluation_records",
]

REPAIR_TASK_TABLES = [
    "repair_proposals",
    "reindex_jobs",
    "outbox_events",
    "graph_mutations",
    "feedback_publication_link_v2",
    "publication_active_authority_v28",
    "publication_authority_preimage_v28",
    "publication_scope_claim_v31",
    "publication_effect_v2",
    "publication_pointer_v2",
    "publication_fence_v2",
    "publication_receipt_v2",
    "publication_receipts",
    "publication_work_v2",
    "publication_intents",
]

REPAIR_PATCH_TABLES = [
    "correction_patches",
]

CHAT_TABLES = [
    "graph_mutations",
    "repair_proposals",
    "unified_evaluation_records",
    "response_feedback",
    "query_evidence_v40",
    "query_evidence",
    "chat_sessions",
]

DEFAULT_EXEMPT_TABLES = {"auth_users", "alembic_version"}


# ===========================================================================
# Password Hashing & Verification (PBKDF2-SHA256, 260,000 iterations)
# ===========================================================================

def generate_pbkdf2_hash(plain_password: str, salt: Optional[str] = None) -> str:
    """Generate self-describing PBKDF2-SHA256 password hash."""
    try:
        from app.auth.security import hash_password as app_hash_password
        return app_hash_password(plain_password, salt=salt)
    except Exception:
        pass

    salt_bytes = bytes.fromhex(salt) if salt else secrets.token_bytes(16)
    iterations = 260_000
    derived = hashlib.pbkdf2_hmac("sha256", plain_password.encode("utf-8"), salt_bytes, iterations)
    return f"pbkdf2_sha256${iterations}${salt_bytes.hex()}${derived.hex()}"


def verify_pbkdf2_password(plain_password: str, stored_hash: str) -> bool:
    """Constant-time comparison against a pbkdf2_sha256 stored hash string."""
    try:
        from app.auth.security import verify_password as app_verify_password
        return app_verify_password(plain_password, stored_hash)
    except Exception:
        pass

    try:
        algo, iterations_s, salt_hex, hash_hex = stored_hash.split("$")
        if algo != "pbkdf2_sha256":
            return False
        iterations = int(iterations_s)
        salt_bytes = bytes.fromhex(salt_hex)
        expected = hashlib.pbkdf2_hmac("sha256", plain_password.encode("utf-8"), salt_bytes, iterations)
        return hmac.compare_digest(expected.hex(), hash_hex)
    except Exception:
        return False


# ===========================================================================
# Filesystem & SQLite Low-Level Helpers
# ===========================================================================

def safe_remove_directory(dir_path: Path | str) -> bool:
    """Safely remove a directory and its contents, handling Windows read-only attributes."""
    p = Path(dir_path).resolve()
    if not p.exists():
        return True

    try:
        for root, dirs, files in os.walk(str(p), topdown=False):
            for fname in files:
                fpath = os.path.join(root, fname)
                try:
                    os.chmod(fpath, stat.S_IWRITE)
                    os.unlink(fpath)
                except Exception:
                    pass
            for dname in dirs:
                dpath = os.path.join(root, dname)
                try:
                    os.chmod(dpath, stat.S_IWRITE)
                    os.rmdir(dpath)
                except Exception:
                    pass
        os.chmod(str(p), stat.S_IWRITE)
        os.rmdir(str(p))
        return not p.exists()
    except Exception:
        try:
            shutil.rmtree(str(p), ignore_errors=True)
            return not p.exists()
        except Exception:
            return False


def safe_truncate_file(file_path: Path | str) -> bool:
    """Truncate a file to 0 bytes in-place to avoid disrupting open file handles."""
    p = Path(file_path).resolve()
    if not p.exists() or not p.is_file():
        return False
    try:
        os.chmod(str(p), stat.S_IWRITE)
        with open(str(p), "w", encoding="utf-8") as f:
            f.truncate(0)
        return True
    except Exception:
        try:
            with open(str(p), "wb") as f:
                f.truncate(0)
            return True
        except Exception:
            return False


def _safe_unlink(file_path: Path) -> bool:
    """Remove a single file safely on Windows."""
    try:
        os.chmod(str(file_path), stat.S_IWRITE)
        file_path.unlink()
        return True
    except Exception:
        return False


def get_all_tables(conn: sqlite3.Connection) -> List[str]:
    """Retrieve list of user-defined tables in SQLite database."""
    cursor = conn.cursor()
    cursor.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name ASC;"
    )
    return [row[0] for row in cursor.fetchall()]


def _get_table_columns(conn: sqlite3.Connection, table_name: str) -> List[str]:
    """Return column names for a given table."""
    cursor = conn.cursor()
    cursor.execute(f'PRAGMA table_info("{table_name}");')
    return [row[1] for row in cursor.fetchall()]


def _reset_sqlite_sequence(cursor: sqlite3.Cursor, table_name: str) -> None:
    """Reset AUTOINCREMENT sequence entry if sqlite_sequence exists."""
    try:
        cursor.execute("DELETE FROM sqlite_sequence WHERE name = ?;", (table_name,))
    except Exception:
        pass


def _delete_where_in(
    conn: sqlite3.Connection,
    table_name: str,
    column_name: str,
    values: List[str],
    dry_run: bool = False,
) -> int:
    """Delete or count rows where `column_name IN values` using chunked parameters."""
    if not values:
        return 0
    tables = set(get_all_tables(conn))
    if table_name not in tables or column_name not in set(_get_table_columns(conn, table_name)):
        return 0

    total = 0
    cursor = conn.cursor()
    chunk_size = 500
    for i in range(0, len(values), chunk_size):
        chunk = values[i : i + chunk_size]
        placeholders = ",".join("?" for _ in chunk)
        if dry_run:
            cursor.execute(
                f'SELECT COUNT(*) FROM "{table_name}" WHERE "{column_name}" IN ({placeholders});',
                chunk,
            )
            total += int(cursor.fetchone()[0])
        else:
            cursor.execute(
                f'DELETE FROM "{table_name}" WHERE "{column_name}" IN ({placeholders});',
                chunk,
            )
            total += max(0, cursor.rowcount)
    return total


def get_table_counts(conn: sqlite3.Connection, tables: Optional[List[str]] = None) -> Dict[str, int]:
    """Return dictionary mapping table name to current row count."""
    if tables is None:
        tables = get_all_tables(conn)
    cursor = conn.cursor()
    counts: Dict[str, int] = {}
    for table in tables:
        try:
            cursor.execute(f'SELECT COUNT(*) FROM "{table}";')
            counts[table] = cursor.fetchone()[0]
        except Exception:
            counts[table] = 0
    return counts


def create_atomic_backup(source_conn: sqlite3.Connection, db_path: Path) -> Path:
    """Create an atomic snapshot backup of the SQLite database before modifications."""
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = db_path.parent / f"{db_path.name}.bak_{timestamp}"
    dest_conn = sqlite3.connect(str(backup_path))
    try:
        source_conn.backup(dest_conn)
    finally:
        dest_conn.close()
    return backup_path


def ensure_database_schema(conn: sqlite3.Connection, db_path: Optional[Path] = None) -> None:
    """Ensure all core tables and columns exist in target SQLite database before cleanup."""
    try:
        from sqlalchemy import create_engine
        from app.core.database import engine, Base
        import app.schemas  # noqa: F401
        from app.schemas.auth_users_table import AuthUser  # noqa: F401

        if db_path is not None and Path(db_path).resolve() != DEFAULT_DB_PATH.resolve():
            tmp_engine = create_engine(f"sqlite:///{Path(db_path).resolve()}")
            try:
                Base.metadata.create_all(bind=tmp_engine)
            finally:
                tmp_engine.dispose()
        else:
            Base.metadata.create_all(bind=engine)
    except Exception:
        cursor = conn.cursor()
        cursor.execute(
            """CREATE TABLE IF NOT EXISTS auth_users (
                username VARCHAR(128) NOT NULL,
                password_hash VARCHAR(256) NOT NULL,
                display_name VARCHAR(256) NOT NULL,
                email VARCHAR(256) NOT NULL,
                role VARCHAR(128) NOT NULL,
                department VARCHAR(256) NOT NULL DEFAULT '',
                avatar_initials VARCHAR(10) NOT NULL DEFAULT '',
                status VARCHAR(20) NOT NULL DEFAULT 'Active',
                tenant_id VARCHAR(64),
                created_at DATETIME NOT NULL,
                updated_at DATETIME NOT NULL,
                is_superuser BOOLEAN NOT NULL DEFAULT 0,
                last_login DATETIME,
                last_login_ip VARCHAR(45),
                PRIMARY KEY (username)
            );"""
        )
        conn.commit()


# ===========================================================================
# User Scope Discovery Helper
# ===========================================================================

def _collect_user_scope(conn: sqlite3.Connection, username: str) -> Dict[str, Any]:
    """Discover all session, response, feedback, and issue IDs tied to a specific user."""
    tables = set(get_all_tables(conn))
    cursor = conn.cursor()

    session_ids: Set[str] = set()
    response_ids: Set[str] = set()
    feedback_ids: Set[str] = set()
    issue_ids: Set[str] = set()

    if "chat_sessions" in tables:
        cursor.execute(
            'SELECT session_id FROM "chat_sessions" WHERE LOWER(user_id) = LOWER(?);',
            (username,),
        )
        session_ids.update(r[0] for r in cursor.fetchall() if r[0])

    if "query_evidence" in tables:
        cursor.execute(
            'SELECT response_id, session_id FROM "query_evidence" WHERE LOWER(user_id) = LOWER(?);',
            (username,),
        )
        for rid, sid in cursor.fetchall():
            if rid:
                response_ids.add(rid)
            if sid:
                session_ids.add(sid)
        if session_ids:
            for sid in list(session_ids):
                cursor.execute('SELECT response_id FROM "query_evidence" WHERE session_id = ?;', (sid,))
                response_ids.update(r[0] for r in cursor.fetchall() if r[0])

    if "response_feedback" in tables:
        cursor.execute(
            'SELECT feedback_id, response_id, session_id, issue_id FROM "response_feedback" WHERE LOWER(actor_id) = LOWER(?);',
            (username,),
        )
        for fid, rid, sid, iid in cursor.fetchall():
            if fid:
                feedback_ids.add(fid)
            if rid:
                response_ids.add(rid)
            if sid:
                session_ids.add(sid)
            if iid:
                issue_ids.add(iid)

        for sid in list(session_ids):
            cursor.execute(
                'SELECT feedback_id, response_id, issue_id FROM "response_feedback" WHERE session_id = ?;',
                (sid,),
            )
            for fid, rid, iid in cursor.fetchall():
                if fid:
                    feedback_ids.add(fid)
                if rid:
                    response_ids.add(rid)
                if iid:
                    issue_ids.add(iid)

        for rid in list(response_ids):
            cursor.execute(
                'SELECT feedback_id, issue_id FROM "response_feedback" WHERE response_id = ?;',
                (rid,),
            )
            for fid, iid in cursor.fetchall():
                if fid:
                    feedback_ids.add(fid)
                if iid:
                    issue_ids.add(iid)

    return {
        "session_ids": sorted(session_ids),
        "response_ids": sorted(response_ids),
        "feedback_ids": sorted(feedback_ids),
        "issue_ids": sorted(issue_ids),
    }


def _extract_patch_actors(payload_json: Optional[str]) -> Set[str]:
    """Extract lowercase usernames/actor identifiers from CorrectionPatch payload JSON."""
    if not payload_json:
        return set()
    try:
        data = json.loads(payload_json)
    except Exception:
        return set()
    if not isinstance(data, dict):
        return set()
    prov = data.get("provenance") if isinstance(data.get("provenance"), dict) else {}
    actors = {
        str(v).strip().lower()
        for v in (
            data.get("approved_by"),
            prov.get("proposer_username"),
            prov.get("actor_id"),
            prov.get("proposer_id"),
            prov.get("user_id"),
            prov.get("approver_username"),
        )
        if v
    }
    return actors


def _patch_belongs_to_user(
    payload_json: Optional[str],
    username: str,
    user_response_ids: Set[str],
    user_feedback_ids: Set[str],
) -> bool:
    """Determine if a durable correction_patches row belongs to `username`."""
    if not payload_json:
        return False
    lower_user = username.strip().lower()
    if lower_user in _extract_patch_actors(payload_json):
        return True
    try:
        data = json.loads(payload_json)
        prov = data.get("provenance") if isinstance(data.get("provenance"), dict) else {}
        if prov.get("response_id") and prov.get("response_id") in user_response_ids:
            return True
        if prov.get("feedback_id") and prov.get("feedback_id") in user_feedback_ids:
            return True
    except Exception:
        pass
    return False


# ===========================================================================
# Core Cleanup Steps
# ===========================================================================

def clean_chat_history(
    conn: sqlite3.Connection,
    dry_run: bool = False,
    chat_sessions_dir: Path = DEFAULT_CHAT_SESSIONS_DIR,
    chat_evidence_dir: Path = DEFAULT_CHAT_EVIDENCE_DIR,
    logs_dir: Path = DEFAULT_BACKEND_LOGS_DIR,
    root_logs_dir: Path = DEFAULT_ROOT_LOGS_DIR,
    target_user: Optional[str] = None,
    keep_chat_logs: bool = False,
) -> Dict[str, Any]:
    """Delete recent chat conversations and permanently remove their DB & disk records."""
    summary: Dict[str, Any] = {
        "db_records_removed": {},
        "session_files_removed": 0,
        "evidence_files_removed": 0,
        "session_folders_removed": 0,
    }

    tables = set(get_all_tables(conn))
    cursor = conn.cursor()
    scope = _collect_user_scope(conn, target_user) if target_user else None

    # Discover disk artifacts
    session_files: List[Path] = []
    evidence_files: List[Path] = []
    session_dirs: List[Path] = []

    if not keep_chat_logs:
        if target_user:
            target_low = target_user.strip().lower()
            user_sids = set(scope["session_ids"]) if scope else set()
            for d in [chat_sessions_dir, root_logs_dir / "chat_sessions"]:
                if d.exists():
                    for fp in d.glob("*.json"):
                        if fp.stem in user_sids:
                            session_files.append(fp)
                            continue
                        try:
                            data = json.loads(fp.read_text(encoding="utf-8"))
                            if isinstance(data, dict) and str(data.get("user_id") or "").strip().lower() == target_low:
                                session_files.append(fp)
                        except Exception:
                            pass
            for d in [chat_evidence_dir, root_logs_dir / "chat_query_evidence"]:
                if d.exists():
                    for fp in d.glob("*.json"):
                        stem_sid = fp.stem.removeprefix("chat_evidence_")
                        if stem_sid in user_sids:
                            evidence_files.append(fp)
                            continue
                        try:
                            data = json.loads(fp.read_text(encoding="utf-8"))
                            sess_uid = str((data.get("session") or {}).get("user_id") or "").strip().lower()
                            if sess_uid == target_low:
                                evidence_files.append(fp)
                        except Exception:
                            pass
            for d in [logs_dir, root_logs_dir]:
                if d.exists():
                    for sid in user_sids:
                        cand = d / f"session_{sid}"
                        if cand.exists() and cand.is_dir():
                            session_dirs.append(cand)
        else:
            for d in [chat_sessions_dir, root_logs_dir / "chat_sessions"]:
                if d.exists():
                    session_files.extend(list(d.glob("*.json")))
            for d in [chat_evidence_dir, root_logs_dir / "chat_query_evidence"]:
                if d.exists():
                    evidence_files.extend(list(d.glob("*.json")))
            for d in [logs_dir, root_logs_dir]:
                if d.exists():
                    session_dirs.extend(sub for sub in d.glob("session_*") if sub.is_dir())

    if dry_run:
        if target_user and scope is not None:
            summary["db_records_removed"]["repair_proposals"] = _delete_where_in(
                conn, "repair_proposals", "unified_record_ref", scope["response_ids"], dry_run=True
            )
            summary["db_records_removed"]["unified_evaluation_records"] = _delete_where_in(
                conn, "unified_evaluation_records", "response_id", scope["response_ids"], dry_run=True
            )
            summary["db_records_removed"]["response_feedback"] = _delete_where_in(
                conn, "response_feedback", "feedback_id", scope["feedback_ids"], dry_run=True
            )
            summary["db_records_removed"]["query_evidence"] = _delete_where_in(
                conn, "query_evidence", "response_id", scope["response_ids"], dry_run=True
            )
            summary["db_records_removed"]["chat_sessions"] = _delete_where_in(
                conn, "chat_sessions", "session_id", scope["session_ids"], dry_run=True
            )
        else:
            for tbl in CHAT_TABLES:
                if tbl in tables:
                    cursor.execute(f'SELECT COUNT(*) FROM "{tbl}";')
                    summary["db_records_removed"][tbl] = cursor.fetchone()[0]
        summary["session_files_removed"] = len(session_files)
        summary["evidence_files_removed"] = len(evidence_files)
        summary["session_folders_removed"] = len(session_dirs)
        return summary

    cursor.execute("PRAGMA foreign_keys = OFF;")
    if target_user and scope is not None:
        summary["db_records_removed"]["repair_proposals"] = _delete_where_in(
            conn, "repair_proposals", "unified_record_ref", scope["response_ids"], dry_run=False
        )
        summary["db_records_removed"]["unified_evaluation_records"] = _delete_where_in(
            conn, "unified_evaluation_records", "response_id", scope["response_ids"], dry_run=False
        )
        summary["db_records_removed"]["response_feedback"] = _delete_where_in(
            conn, "response_feedback", "feedback_id", scope["feedback_ids"], dry_run=False
        )
        if "query_evidence_v40" in tables and "user_id" in _get_table_columns(conn, "query_evidence_v40"):
            cursor.execute(
                'DELETE FROM "query_evidence_v40" WHERE LOWER(user_id) = LOWER(?);',
                (target_user,),
            )
            summary["db_records_removed"]["query_evidence_v40"] = max(0, cursor.rowcount)
        summary["db_records_removed"]["query_evidence"] = _delete_where_in(
            conn, "query_evidence", "response_id", scope["response_ids"], dry_run=False
        )
        summary["db_records_removed"]["chat_sessions"] = _delete_where_in(
            conn, "chat_sessions", "session_id", scope["session_ids"], dry_run=False
        )
    else:
        for tbl in CHAT_TABLES:
            if tbl in tables:
                cursor.execute(f'DELETE FROM "{tbl}";')
                summary["db_records_removed"][tbl] = max(0, cursor.rowcount)
                _reset_sqlite_sequence(cursor, tbl)
    conn.commit()
    cursor.execute("PRAGMA foreign_keys = ON;")

    for f in session_files:
        if _safe_unlink(f):
            summary["session_files_removed"] += 1
    for f in evidence_files:
        if _safe_unlink(f):
            summary["evidence_files_removed"] += 1
    for d in session_dirs:
        if safe_remove_directory(d):
            summary["session_folders_removed"] += 1

    if not keep_chat_logs:
        chat_sessions_dir.mkdir(parents=True, exist_ok=True)
        chat_evidence_dir.mkdir(parents=True, exist_ok=True)

    return summary


def clean_feedback_and_issues(
    conn: sqlite3.Connection,
    dry_run: bool = False,
    target_user: Optional[str] = None,
    logs_dir: Path = DEFAULT_BACKEND_LOGS_DIR,
    root_logs_dir: Path = DEFAULT_ROOT_LOGS_DIR,
) -> Dict[str, Any]:
    """Clear all feedback records, feedback issues, category counts, and feedback caches."""
    summary: Dict[str, Any] = {
        "db_records_removed": {},
        "issues_recalculated": 0,
        "in_memory_layers_cleared": [],
        "log_files_cleared": [],
        "session_folders_removed": 0,
    }

    tables = set(get_all_tables(conn))
    cursor = conn.cursor()

    if target_user is None:
        if dry_run:
            for tbl in FEEDBACK_TABLES:
                if tbl in tables:
                    cursor.execute(f'SELECT COUNT(*) FROM "{tbl}";')
                    summary["db_records_removed"][tbl] = cursor.fetchone()[0]
            return summary

        cursor.execute("PRAGMA foreign_keys = OFF;")
        # Clear any repair_proposals tied to unified_evaluation_records so FK check stays clean
        if "repair_proposals" in tables and "unified_evaluation_records" in tables:
            cursor.execute(
                'DELETE FROM "repair_proposals" WHERE unified_record_ref IN (SELECT response_id FROM "unified_evaluation_records");'
            )
            if cursor.rowcount > 0:
                summary["db_records_removed"]["repair_proposals_cascaded"] = cursor.rowcount
        if "query_evidence" in tables and "unified_record_ref" in _get_table_columns(conn, "query_evidence"):
            cursor.execute('UPDATE "query_evidence" SET unified_record_ref = NULL WHERE unified_record_ref IS NOT NULL;')

        for tbl in FEEDBACK_TABLES:
            if tbl in tables:
                cursor.execute(f'DELETE FROM "{tbl}";')
                summary["db_records_removed"][tbl] = max(0, cursor.rowcount)
                _reset_sqlite_sequence(cursor, tbl)
        conn.commit()
        cursor.execute("PRAGMA foreign_keys = ON;")

        for base in [logs_dir, root_logs_dir]:
            if not base.exists():
                continue
            for name in ("feedback_loop.log", "feedback_loop.jsonl"):
                target = base / name
                if target.exists() and safe_truncate_file(target):
                    summary["log_files_cleared"].append(str(target))
            for sub in base.glob("session_*"):
                if sub.is_dir() and safe_remove_directory(sub):
                    summary["session_folders_removed"] += 1
    else:
        scope = _collect_user_scope(conn, target_user)
        user_fb_ids = scope["feedback_ids"]
        user_resp_ids = scope["response_ids"]
        user_sess_ids = scope["session_ids"]
        affected_issue_ids = scope["issue_ids"]

        if dry_run:
            summary["db_records_removed"]["response_feedback"] = _delete_where_in(
                conn, "response_feedback", "feedback_id", user_fb_ids, dry_run=True
            )
            summary["db_records_removed"]["unified_evaluation_records"] = _delete_where_in(
                conn, "unified_evaluation_records", "response_id", user_resp_ids, dry_run=True
            )
            if "pilot_feedback_v40" in tables and "user_id" in _get_table_columns(conn, "pilot_feedback_v40"):
                cursor.execute(
                    'SELECT COUNT(*) FROM "pilot_feedback_v40" WHERE LOWER(user_id) = LOWER(?);',
                    (target_user,),
                )
                summary["db_records_removed"]["pilot_feedback_v40"] = cursor.fetchone()[0]
            # Estimate exclusive issues that would be deleted
            exclusive_issues = []
            for iid in affected_issue_ids:
                cursor.execute(
                    'SELECT COUNT(*) FROM "response_feedback" WHERE issue_id = ? AND LOWER(COALESCE(actor_id, \'\')) != LOWER(?);',
                    (iid, target_user),
                )
                if cursor.fetchone()[0] == 0:
                    exclusive_issues.append(iid)
            summary["db_records_removed"]["feedback_issues"] = len(exclusive_issues)
            return summary

        cursor.execute("PRAGMA foreign_keys = OFF;")
        if "repair_proposals" in tables and user_resp_ids:
            casc = _delete_where_in(conn, "repair_proposals", "unified_record_ref", user_resp_ids, dry_run=False)
            if casc:
                summary["db_records_removed"]["repair_proposals_cascaded"] = casc

        if "query_evidence" in tables and user_resp_ids:
            for i in range(0, len(user_resp_ids), 500):
                chunk = user_resp_ids[i : i + 500]
                ph = ",".join("?" for _ in chunk)
                cursor.execute(
                    f'UPDATE "query_evidence" SET unified_record_ref = NULL, has_feedback = 0, feedback_summary_json = NULL WHERE response_id IN ({ph});',
                    chunk,
                )

        if "pilot_feedback_v40" in tables and "user_id" in _get_table_columns(conn, "pilot_feedback_v40"):
            cursor.execute(
                'DELETE FROM "pilot_feedback_v40" WHERE LOWER(user_id) = LOWER(?);',
                (target_user,),
            )
            summary["db_records_removed"]["pilot_feedback_v40"] = max(0, cursor.rowcount)

        summary["db_records_removed"]["unified_evaluation_records"] = _delete_where_in(
            conn, "unified_evaluation_records", "response_id", user_resp_ids, dry_run=False
        )
        if user_sess_ids:
            extra_uer = _delete_where_in(
                conn, "unified_evaluation_records", "session_id", user_sess_ids, dry_run=False
            )
            summary["db_records_removed"]["unified_evaluation_records"] += extra_uer

        summary["db_records_removed"]["response_feedback"] = _delete_where_in(
            conn, "response_feedback", "feedback_id", user_fb_ids, dry_run=False
        )

        deleted_issues = 0
        deleted_cat_counts = 0
        for iid in affected_issue_ids:
            cursor.execute(
                'SELECT actor_id, selected_categories, categories FROM "response_feedback" WHERE issue_id = ?;',
                (iid,),
            )
            remaining = cursor.fetchall()
            if not remaining:
                if "feedback_issue_category_counts" in tables:
                    cursor.execute('DELETE FROM "feedback_issue_category_counts" WHERE issue_id = ?;', (iid,))
                    deleted_cat_counts += max(0, cursor.rowcount)
                if "feedback_issues" in tables:
                    cursor.execute('DELETE FROM "feedback_issues" WHERE issue_id = ?;', (iid,))
                    deleted_issues += max(0, cursor.rowcount)
            else:
                distinct_actors = {str(r[0]).strip().lower() for r in remaining if r[0]}
                new_contrib = max(1, len(distinct_actors))
                cursor.execute(
                    'UPDATE "feedback_issues" SET contributor_count = ?, updated_at = ? WHERE issue_id = ?;',
                    (new_contrib, datetime.now(timezone.utc).isoformat(), iid),
                )
                if "feedback_issue_category_counts" in tables:
                    cursor.execute('DELETE FROM "feedback_issue_category_counts" WHERE issue_id = ?;', (iid,))
                    cat_totals: Dict[str, int] = {}
                    for _, sel_raw, cat_raw in remaining:
                        raw_val = cat_raw if cat_raw is not None else sel_raw
                        try:
                            cats = json.loads(raw_val) if isinstance(raw_val, str) else (raw_val or [])
                        except Exception:
                            cats = []
                        if isinstance(cats, list):
                            for c in {str(x).strip().upper() for x in cats if x and str(x).strip()}:
                                cat_totals[c] = cat_totals.get(c, 0) + 1
                    now_iso = datetime.now(timezone.utc).isoformat()
                    for code, cnt in cat_totals.items():
                        cursor.execute(
                            'INSERT INTO "feedback_issue_category_counts" (issue_id, category_code, count, updated_at) VALUES (?, ?, ?, ?);',
                            (iid, code, cnt, now_iso),
                        )
                summary["issues_recalculated"] += 1

        summary["db_records_removed"]["feedback_issues"] = deleted_issues
        summary["db_records_removed"]["feedback_issue_category_counts"] = deleted_cat_counts
        conn.commit()
        cursor.execute("PRAGMA foreign_keys = ON;")

    # Clear local in-process feedback caches
    if not dry_run:
        try:
            from app.feedback.feedback_cache import get_feedback_cache
            fb_cache = get_feedback_cache()
            fb_cache.invalidate_all()
            fb_cache.reset_metrics()
            summary["in_memory_layers_cleared"].append("app.feedback.feedback_cache")
        except Exception:
            pass

        try:
            from app.feedback.issue_matcher import reset_issue_matcher
            reset_issue_matcher()
            summary["in_memory_layers_cleared"].append("app.feedback.issue_matcher")
        except Exception:
            pass

        try:
            from app.feedback.intent_matcher import clear_pending_feedback_cache
            clear_pending_feedback_cache(suppress_prior_feedbacks=True)
            summary["in_memory_layers_cleared"].append("app.feedback.intent_matcher")
        except Exception:
            pass

    return summary


def clean_review_queue_db(
    review_queue_db_path: Path = DEFAULT_REVIEW_QUEUE_DB_PATH,
    dry_run: bool = False,
    target_user: Optional[str] = None,
    user_response_ids: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """Clear review queue records in backend/app/data/review_queue.db while preserving schema."""
    summary: Dict[str, Any] = {
        "exists": review_queue_db_path.exists(),
        "db_path": str(review_queue_db_path),
        "rows_removed": 0,
    }
    if not review_queue_db_path.exists():
        return summary

    rconn = sqlite3.connect(str(review_queue_db_path), timeout=30.0)
    rconn.row_factory = sqlite3.Row
    try:
        tables = set(get_all_tables(rconn))
        if "review_queue" not in tables:
            return summary
        rcur = rconn.cursor()

        if target_user is None:
            if dry_run:
                rcur.execute('SELECT COUNT(*) FROM "review_queue";')
                summary["rows_removed"] = rcur.fetchone()[0]
                return summary
            rcur.execute('DELETE FROM "review_queue";')
            summary["rows_removed"] = max(0, rcur.rowcount)
            _reset_sqlite_sequence(rcur, "review_queue")
            rconn.commit()
            return summary

        # User-scoped filtering in review_queue.db
        target_low = target_user.strip().lower()
        resp_set = user_response_ids or set()
        rcur.execute(
            'SELECT id, response_id, assigned_to, rejected_by, resolved_by, metadata_json FROM "review_queue";'
        )
        matching_ids: List[str] = []
        for row in rcur.fetchall():
            actors = {
                str(v).strip().lower()
                for v in (row["assigned_to"], row["rejected_by"], row["resolved_by"])
                if v
            }
            meta_esc = ""
            if row["metadata_json"]:
                try:
                    meta = json.loads(row["metadata_json"])
                    if isinstance(meta, dict):
                        meta_esc = str(meta.get("escalated_by") or "").strip().lower()
                except Exception:
                    pass
            if target_low in actors or meta_esc == target_low or (row["response_id"] in resp_set):
                matching_ids.append(row["id"])

        if dry_run:
            summary["rows_removed"] = len(matching_ids)
            return summary

        summary["rows_removed"] = _delete_where_in(rconn, "review_queue", "id", matching_ids, dry_run=False)
        rconn.commit()
        return summary
    finally:
        rconn.close()


def clean_repair_tasks(
    conn: sqlite3.Connection,
    dry_run: bool = False,
    target_user: Optional[str] = None,
    review_queue_db_path: Path = DEFAULT_REVIEW_QUEUE_DB_PATH,
    clear_feedback_issues: bool = True,
) -> Dict[str, Any]:
    """Clear repair tasks, repair proposals, reindex jobs, outbox/publication jobs,
    issue repair_task_id linkages, and review_queue.db records while preserving schemas."""
    summary: Dict[str, Any] = {
        "db_records_removed": {},
        "issues_unlinked": 0,
        "review_queue_removed": 0,
        "removed_proposal_ids": [],
    }

    tables = set(get_all_tables(conn))
    cursor = conn.cursor()
    scope = _collect_user_scope(conn, target_user) if target_user else None

    if target_user is None:
        # Check if fin_publication_receipt_v40 references publication_work_v2 when running selectively
        protected_work_ids: List[str] = []
        if not clear_feedback_issues and "fin_publication_receipt_v40" in tables:
            cursor.execute('SELECT DISTINCT work_id FROM "fin_publication_receipt_v40" WHERE work_id IS NOT NULL;')
            protected_work_ids = [r[0] for r in cursor.fetchall() if r[0]]

        if dry_run:
            for tbl in REPAIR_TASK_TABLES:
                if tbl in tables:
                    cursor.execute(f'SELECT COUNT(*) FROM "{tbl}";')
                    summary["db_records_removed"][tbl] = cursor.fetchone()[0]
            if not clear_feedback_issues and "feedback_issues" in tables:
                cursor.execute('SELECT COUNT(*) FROM "feedback_issues" WHERE repair_task_id IS NOT NULL;')
                summary["issues_unlinked"] = cursor.fetchone()[0]
            rq_res = clean_review_queue_db(review_queue_db_path, dry_run=True)
            summary["review_queue_removed"] = rq_res["rows_removed"]
            return summary

        cursor.execute("PRAGMA foreign_keys = OFF;")
        for tbl in REPAIR_TASK_TABLES:
            if tbl not in tables:
                continue
            if tbl == "publication_work_v2" and protected_work_ids:
                placeholders = ",".join("?" for _ in protected_work_ids)
                cursor.execute(f'DELETE FROM "{tbl}" WHERE id NOT IN ({placeholders});', protected_work_ids)
                summary["db_records_removed"][tbl] = max(0, cursor.rowcount)
            else:
                cursor.execute(f'DELETE FROM "{tbl}";')
                summary["db_records_removed"][tbl] = max(0, cursor.rowcount)
                _reset_sqlite_sequence(cursor, tbl)

        if not clear_feedback_issues and "feedback_issues" in tables:
            cursor.execute(
                """
                UPDATE "feedback_issues"
                SET repair_task_id = NULL,
                    status = CASE WHEN status = 'in_repair' THEN 'reported' ELSE status END,
                    resolution_notes = NULL,
                    updated_at = ?
                WHERE repair_task_id IS NOT NULL OR status = 'in_repair';
                """,
                (datetime.now(timezone.utc).isoformat(),),
            )
            summary["issues_unlinked"] = max(0, cursor.rowcount)

        conn.commit()
        cursor.execute("PRAGMA foreign_keys = ON;")

        rq_res = clean_review_queue_db(review_queue_db_path, dry_run=False)
        summary["review_queue_removed"] = rq_res["rows_removed"]
        return summary

    # User-scoped repair task cleanup
    user_resp_ids = set(scope["response_ids"]) if scope else set()
    user_issue_ids = scope["issue_ids"] if scope else []
    prop_ids: List[str] = []
    if "repair_proposals" in tables:
        cursor.execute('SELECT proposal_id, unified_record_ref, reviewed_by FROM "repair_proposals";')
        for pid, uref, rby in cursor.fetchall():
            if (uref and uref in user_resp_ids) or (rby and rby.strip().lower() == target_user.strip().lower()):
                prop_ids.append(pid)

    if dry_run:
        summary["db_records_removed"]["repair_proposals"] = len(prop_ids)
        summary["db_records_removed"]["reindex_jobs"] = _delete_where_in(
            conn, "reindex_jobs", "proposal_id", prop_ids, dry_run=True
        )
        summary["db_records_removed"]["graph_mutations"] = _delete_where_in(
            conn, "graph_mutations", "proposal_id", prop_ids, dry_run=True
        )
        if not clear_feedback_issues and "feedback_issues" in tables and user_issue_ids:
            placeholders = ",".join("?" for _ in user_issue_ids)
            cursor.execute(
                f'SELECT COUNT(*) FROM "feedback_issues" WHERE issue_id IN ({placeholders}) AND repair_task_id IS NOT NULL;',
                user_issue_ids,
            )
            summary["issues_unlinked"] = cursor.fetchone()[0]
        rq_res = clean_review_queue_db(
            review_queue_db_path, dry_run=True, target_user=target_user, user_response_ids=user_resp_ids
        )
        summary["review_queue_removed"] = rq_res["rows_removed"]
        return summary

    cursor.execute("PRAGMA foreign_keys = OFF;")
    summary["db_records_removed"]["graph_mutations"] = _delete_where_in(
        conn, "graph_mutations", "proposal_id", prop_ids, dry_run=False
    )
    summary["db_records_removed"]["reindex_jobs"] = _delete_where_in(
        conn, "reindex_jobs", "proposal_id", prop_ids, dry_run=False
    )
    summary["db_records_removed"]["repair_proposals"] = _delete_where_in(
        conn, "repair_proposals", "proposal_id", prop_ids, dry_run=False
    )
    summary["removed_proposal_ids"] = prop_ids

    if not clear_feedback_issues and "feedback_issues" in tables and user_issue_ids:
        now_iso = datetime.now(timezone.utc).isoformat()
        for i in range(0, len(user_issue_ids), 500):
            chunk = user_issue_ids[i : i + 500]
            placeholders = ",".join("?" for _ in chunk)
            cursor.execute(
                f"""
                UPDATE "feedback_issues"
                SET repair_task_id = NULL,
                    status = CASE WHEN status = 'in_repair' THEN 'reported' ELSE status END,
                    updated_at = ?
                WHERE issue_id IN ({placeholders}) AND (repair_task_id IS NOT NULL OR status = 'in_repair');
                """,
                [now_iso, *chunk],
            )
            summary["issues_unlinked"] += max(0, cursor.rowcount)

    conn.commit()
    cursor.execute("PRAGMA foreign_keys = ON;")

    rq_res = clean_review_queue_db(
        review_queue_db_path, dry_run=False, target_user=target_user, user_response_ids=user_resp_ids
    )
    summary["review_queue_removed"] = rq_res["rows_removed"]
    return summary


def clean_redis_patches(
    dry_run: bool = False,
    target_user: Optional[str] = None,
    patch_ids: Optional[Set[str]] = None,
) -> int:
    """Clear patch:* and amc_repair:* keys from Redis if Redis is reachable."""
    try:
        import redis
        from app.config import get_settings
        settings = get_settings()
        redis_url = getattr(settings, "redis_url", None) or os.getenv("REDIS_URL")
        if redis_url:
            client = redis.from_url(redis_url, decode_responses=True, socket_connect_timeout=0.5, socket_timeout=0.5)
        else:
            client = redis.Redis(
                host=getattr(settings, "redis_host", None) or os.getenv("REDIS_HOST", "localhost"),
                port=int(getattr(settings, "redis_port", None) or os.getenv("REDIS_PORT", "6379")),
                db=int(getattr(settings, "redis_db", 0) or os.getenv("REDIS_DB", "0")),
                password=getattr(settings, "redis_password", None) or os.getenv("REDIS_PASSWORD"),
                ssl=bool(getattr(settings, "redis_ssl", False) or os.getenv("REDIS_SSL", "").lower() in ("1", "true", "yes")),
                decode_responses=True,
                socket_connect_timeout=0.4,
                socket_timeout=0.4,
            )
        client.ping()
    except Exception:
        return 0

    deleted = 0
    try:
        for pattern in ("patch:*", "amc_repair:*"):
            for key in client.scan_iter(match=pattern, count=200):
                if target_user is not None:
                    raw = client.get(key)
                    if not raw:
                        continue
                    try:
                        parsed = json.loads(raw)
                    except Exception:
                        continue
                    pid = str(parsed.get("patch_id") or "")
                    actors = _extract_patch_actors(raw)
                    if target_user.strip().lower() not in actors and (not patch_ids or pid not in patch_ids):
                        continue
                deleted += 1
                if not dry_run:
                    client.delete(key)
    except Exception:
        pass
    finally:
        try:
            client.close()
        except Exception:
            pass
    return deleted


def clean_neo4j_shadow_patches(
    dry_run: bool = False,
    patch_ids: Optional[List[str]] = None,
) -> int:
    """Remove transient :ShadowPatch overlay nodes from Neo4j if Neo4j is reachable."""
    try:
        from neo4j import GraphDatabase
        from app.config import get_settings
        settings = get_settings()
        uri = getattr(settings, "neo4j_uri", None) or os.getenv("NEO4J_URI", "bolt://localhost:7687")
        user = getattr(settings, "neo4j_user", None) or os.getenv("NEO4J_USER", "neo4j")
        password = getattr(settings, "neo4j_password", None) or os.getenv("NEO4J_PASSWORD", "contextgraph")
        database = getattr(settings, "neo4j_database", None) or os.getenv("NEO4J_DATABASE", "neo4j")
        driver = GraphDatabase.driver(uri, auth=(user, password), connection_timeout=2.0)
    except Exception:
        return 0

    deleted = 0
    try:
        with driver.session(database=database) as session:
            if patch_ids is None:
                if dry_run:
                    rec = session.run("MATCH (p:ShadowPatch) RETURN count(p) AS cnt").single()
                    deleted = int(rec["cnt"]) if rec else 0
                else:
                    rec = session.run("MATCH (p:ShadowPatch) DETACH DELETE p RETURN count(p) AS cnt").single()
                    deleted = int(rec["cnt"]) if rec else 0
            elif patch_ids:
                if dry_run:
                    rec = session.run(
                        "MATCH (p:ShadowPatch) WHERE p.patch_id IN $pids RETURN count(p) AS cnt",
                        pids=list(patch_ids),
                    ).single()
                    deleted = int(rec["cnt"]) if rec else 0
                else:
                    rec = session.run(
                        "MATCH (p:ShadowPatch) WHERE p.patch_id IN $pids DETACH DELETE p RETURN count(p) AS cnt",
                        pids=list(patch_ids),
                    ).single()
                    deleted = int(rec["cnt"]) if rec else 0
    except Exception:
        deleted = 0
    finally:
        try:
            driver.close()
        except Exception:
            pass
    return deleted


def clean_repair_patches(
    conn: sqlite3.Connection,
    dry_run: bool = False,
    target_user: Optional[str] = None,
    logs_dir: Path = DEFAULT_BACKEND_LOGS_DIR,
    root_logs_dir: Path = DEFAULT_ROOT_LOGS_DIR,
    repair_engine_dir: Path = DEFAULT_REPAIR_ENGINE_DIR,
    repair_service_url: Optional[str] = DEFAULT_REPAIR_SERVICE_URL,
    skip_running_services: bool = False,
) -> Dict[str, Any]:
    """Clear all repair/correction patches across data.db, memory, Redis, Neo4j ShadowPatch,
    Repair Engine microservice, and repair/governance audit logs."""
    summary: Dict[str, Any] = {
        "db_records_removed": {},
        "redis_keys_removed": 0,
        "neo4j_shadow_patches_removed": 0,
        "repair_service_patches_removed": 0,
        "in_memory_layers_cleared": [],
        "log_files_cleared": [],
        "removed_patch_ids": [],
    }

    tables = set(get_all_tables(conn))
    cursor = conn.cursor()
    scope = _collect_user_scope(conn, target_user) if target_user else None

    target_patch_ids: List[str] = []
    if "correction_patches" in tables:
        if target_user is None:
            cursor.execute('SELECT patch_id FROM "correction_patches";')
            target_patch_ids = [r[0] for r in cursor.fetchall() if r[0]]
        else:
            user_resp_set = set(scope["response_ids"]) if scope else set()
            user_fb_set = set(scope["feedback_ids"]) if scope else set()
            cursor.execute('SELECT patch_id, payload_json FROM "correction_patches";')
            for pid, pjson in cursor.fetchall():
                if _patch_belongs_to_user(pjson, target_user, user_resp_set, user_fb_set):
                    target_patch_ids.append(pid)

    if dry_run:
        summary["db_records_removed"]["correction_patches"] = len(target_patch_ids)
        summary["redis_keys_removed"] = clean_redis_patches(
            dry_run=True, target_user=target_user, patch_ids=set(target_patch_ids)
        )
        summary["neo4j_shadow_patches_removed"] = clean_neo4j_shadow_patches(
            dry_run=True,
            patch_ids=None if target_user is None else target_patch_ids,
        )
        return summary

    # 1. Durable correction_patches table
    if "correction_patches" in tables:
        if target_user is None:
            cursor.execute('DELETE FROM "correction_patches";')
            summary["db_records_removed"]["correction_patches"] = max(0, cursor.rowcount)
            _reset_sqlite_sequence(cursor, "correction_patches")
        else:
            summary["db_records_removed"]["correction_patches"] = _delete_where_in(
                conn, "correction_patches", "patch_id", target_patch_ids, dry_run=False
            )
        conn.commit()

    summary["removed_patch_ids"] = target_patch_ids

    # 2. Local in-process CorrectionPatchLayer
    try:
        from app.graph.correction_patch_layer import get_correction_patch_layer
        layer = get_correction_patch_layer()
        if target_user is None:
            layer.clear_all()
        else:
            for pid in target_patch_ids:
                layer.delete_patch(pid)
        summary["in_memory_layers_cleared"].append("app.graph.correction_patch_layer")
    except Exception:
        pass

    # 3. Direct Redis patch key cleanup
    summary["redis_keys_removed"] = clean_redis_patches(
        dry_run=False, target_user=target_user, patch_ids=set(target_patch_ids)
    )

    # 4. Neo4j ShadowPatch cleanup
    summary["neo4j_shadow_patches_removed"] = clean_neo4j_shadow_patches(
        dry_run=False,
        patch_ids=None if target_user is None else target_patch_ids,
    )

    # 5. Running Repair Engine microservice (if configured & reachable)
    if not skip_running_services and repair_service_url:
        try:
            import httpx
            from app.services.repair_service_auth import build_repair_user_headers
            headers = build_repair_user_headers(AMC_ADMIN_USERNAME, roles=["admin", "reviewer"])
            payload = (
                {"patch_ids": target_patch_ids, "username": target_user}
                if target_user is not None
                else {}
            )
            res = httpx.post(
                f"{repair_service_url.rstrip('/')}/api/patches/clear",
                json=payload,
                headers=headers,
                timeout=8.0,
            )
            if res.status_code == 200:
                data = res.json()
                summary["repair_service_patches_removed"] = int(data.get("patches_cleared", 0))
                summary["in_memory_layers_cleared"].append(f"repair_service({repair_service_url})")
        except Exception:
            pass

    # 6. Truncate repair & governance audit logs on full cleanup
    if target_user is None:
        audit_targets = [
            logs_dir / "governance_audit.jsonl",
            logs_dir / "compliance_audit.jsonl",
            logs_dir / "audit_trail.jsonl",
            logs_dir / "audit_trail_immutable.jsonl",
            root_logs_dir / "governance_audit.jsonl",
            root_logs_dir / "compliance_audit.jsonl",
            repair_engine_dir / "logs" / "repair_engine.log",
            repair_engine_dir / "logs" / "repair_engine.jsonl",
            repair_engine_dir / "src" / "logs" / "repair_engine.log",
            repair_engine_dir / "src" / "logs" / "repair_engine.jsonl",
        ]
        for tf in audit_targets:
            if tf.exists() and safe_truncate_file(tf):
                summary["log_files_cleared"].append(str(tf))

    return summary


def clean_intent_cache(
    dry_run: bool = False,
    logs_dir: Path = DEFAULT_BACKEND_LOGS_DIR,
    root_logs_dir: Path = DEFAULT_ROOT_LOGS_DIR,
    cache_dir: Path = DEFAULT_CACHE_DIR,
) -> Dict[str, Any]:
    """Clear or delete the entire intent cache, savings ledger, and associated cached data."""
    summary: Dict[str, Any] = {
        "files_cleared": [],
        "directories_cleaned": [],
        "in_memory_layers_cleared": [],
    }

    target_files = [
        logs_dir / "intent_cache_store.json",
        root_logs_dir / "intent_cache_store.json",
        logs_dir / "savings_ledger.json",
        root_logs_dir / "savings_ledger.json",
    ]

    for tf in target_files:
        if tf.exists():
            summary["files_cleared"].append(str(tf))
            if not dry_run:
                try:
                    if "intent_cache_store" in tf.name:
                        tf.write_text("{}", encoding="utf-8")
                    elif "savings_ledger" in tf.name:
                        empty_ledger = {
                            "total_hits": 0,
                            "total_misses": 0,
                            "tokens_saved_cumulative": 0,
                            "cost_saved_cumulative_usd": 0.0,
                            "co2_saved_grams": 0.0,
                        }
                        tf.write_text(json.dumps(empty_ledger, indent=2), encoding="utf-8")
                except Exception:
                    _safe_unlink(tf)

    if cache_dir.exists():
        for item in cache_dir.iterdir():
            summary["directories_cleaned"].append(str(item))
            if not dry_run:
                if item.is_dir():
                    safe_remove_directory(item)
                    item.mkdir(parents=True, exist_ok=True)
                else:
                    _safe_unlink(item)
        cache_dir.mkdir(parents=True, exist_ok=True)

    if not dry_run:
        try:
            from app.engine import intent_cache
            intent_cache.clear_cache()
            summary["in_memory_layers_cleared"].append("app.engine.intent_cache")
        except Exception:
            pass

        try:
            from app.engine import semantic_cache
            semantic_cache.get_cache().clear()
            summary["in_memory_layers_cleared"].append("app.engine.semantic_cache")
        except Exception:
            pass

        try:
            from app.retrieval import cache as ret_cache
            ret_cache.get_semantic_cache().clear()
            summary["in_memory_layers_cleared"].append("app.retrieval.cache")
        except Exception:
            pass

        try:
            from app.feedback.intent_matcher import clear_pending_feedback_cache
            clear_pending_feedback_cache(suppress_prior_feedbacks=True)
            summary["in_memory_layers_cleared"].append("app.feedback.intent_matcher")
        except Exception:
            pass

    return summary


def clean_database_records(
    conn: sqlite3.Connection,
    dry_run: bool = False,
    exempt_tables: Optional[Set[str]] = None,
) -> Dict[str, int]:
    """Remove all records from data.db while preserving the existing database structure,
    including all tables, columns, indexes, relationships, and schema definitions."""
    if exempt_tables is None:
        exempt_tables = set(DEFAULT_EXEMPT_TABLES)

    tables = get_all_tables(conn)
    cursor = conn.cursor()
    deleted_counts: Dict[str, int] = {}

    if dry_run:
        for tbl in tables:
            if tbl not in exempt_tables:
                cursor.execute(f'SELECT COUNT(*) FROM "{tbl}";')
                deleted_counts[tbl] = cursor.fetchone()[0]
        return deleted_counts

    cursor.execute("PRAGMA foreign_keys = OFF;")
    for tbl in tables:
        if tbl not in exempt_tables:
            cursor.execute(f'DELETE FROM "{tbl}";')
            deleted_counts[tbl] = max(0, cursor.rowcount)
            _reset_sqlite_sequence(cursor, tbl)
    conn.commit()
    cursor.execute("PRAGMA foreign_keys = ON;")

    return deleted_counts


def clean_and_seed_users(
    conn: sqlite3.Connection,
    dry_run: bool = False,
    target_username: str = AMC_ADMIN_USERNAME,
    target_password: str = AMC_ADMIN_PASSWORD,
    rbac_json_path: Path = DEFAULT_USERS_RBAC_PATH,
    users_data_path: Path = DEFAULT_USERS_DATA_PATH,
    delete_other_users: bool = True,
) -> Dict[str, Any]:
    """Ensure `target_username` ('amc_admin') exists, is Active with clean session metadata,
    and optionally remove all other user accounts from auth_users and JSON fallbacks."""
    summary: Dict[str, Any] = {
        "deleted_users_count": 0,
        "deleted_usernames": [],
        "admin_action": "verified",
        "admin_accessible": False,
    }

    cursor = conn.cursor()
    tables = get_all_tables(conn)
    if "auth_users" not in tables:
        ensure_database_schema(conn)

    cursor.execute("SELECT username FROM auth_users;")
    all_users = [row[0] for row in cursor.fetchall()]
    other_users = [u for u in all_users if u.lower() != target_username.lower()]

    if delete_other_users:
        summary["deleted_usernames"] = other_users
        summary["deleted_users_count"] = len(other_users)

    if dry_run:
        summary["admin_action"] = "would_update_or_seed"
        return summary

    cursor.execute("PRAGMA foreign_keys = OFF;")
    if delete_other_users:
        cursor.execute('DELETE FROM "auth_users" WHERE LOWER(username) != LOWER(?);', (target_username,))
        conn.commit()

    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")
    admin_hash = generate_pbkdf2_hash(target_password)

    cursor.execute("SELECT * FROM auth_users WHERE LOWER(username) = LOWER(?);", (target_username,))
    existing_admin = cursor.fetchone()
    cols = _get_table_columns(conn, "auth_users")

    if existing_admin:
        summary["admin_action"] = "updated_password_and_reset_metadata"
        update_clauses = ["password_hash = ?", "status = 'Active'", "is_superuser = 1"]
        update_params: List[Any] = [admin_hash]
        optional_updates = {
            "updated_at": now_str,
            "display_name": AMC_ADMIN_DISPLAY_NAME,
            "role": AMC_ADMIN_ROLE,
            "department": AMC_ADMIN_DEPARTMENT,
            "email": AMC_ADMIN_EMAIL,
            "avatar_initials": AMC_ADMIN_AVATAR,
            "tenant_id": None,
            "last_login": None,
            "last_login_ip": None,
        }
        for col_name, col_val in optional_updates.items():
            if col_name in cols:
                update_clauses.append(f'"{col_name}" = ?')
                update_params.append(col_val)

        update_params.append(target_username)
        sql = f'UPDATE "auth_users" SET {", ".join(update_clauses)} WHERE LOWER(username) = LOWER(?);'
        cursor.execute(sql, update_params)
    else:
        summary["admin_action"] = "created_and_seeded"
        payload = {
            "username": target_username,
            "password_hash": admin_hash,
            "display_name": AMC_ADMIN_DISPLAY_NAME,
            "email": AMC_ADMIN_EMAIL,
            "role": AMC_ADMIN_ROLE,
            "department": AMC_ADMIN_DEPARTMENT,
            "avatar_initials": AMC_ADMIN_AVATAR,
            "status": "Active",
            "tenant_id": None,
            "created_at": now_str,
            "updated_at": now_str,
            "is_superuser": 1,
            "last_login": None,
            "last_login_ip": None,
        }
        insert_cols = [c for c in cols if c in payload]
        placeholders = ",".join("?" for _ in insert_cols)
        col_names = ",".join(f'"{c}"' for c in insert_cols)
        values = [payload[c] for c in insert_cols]
        cursor.execute(f'INSERT INTO "auth_users" ({col_names}) VALUES ({placeholders});', values)

    conn.commit()
    cursor.execute("PRAGMA foreign_keys = ON;")

    cursor.execute("SELECT password_hash, status FROM auth_users WHERE LOWER(username) = LOWER(?);", (target_username,))
    admin_row = cursor.fetchone()
    if admin_row and verify_pbkdf2_password(target_password, admin_row[0]) and admin_row[1] == "Active":
        summary["admin_accessible"] = True

    if delete_other_users:
        admin_profile = {
            "username": target_username,
            "password_hash": admin_hash,
            "display_name": AMC_ADMIN_DISPLAY_NAME,
            "full_name": AMC_ADMIN_DISPLAY_NAME,
            "role": AMC_ADMIN_ROLE,
            "department": AMC_ADMIN_DEPARTMENT,
            "email": AMC_ADMIN_EMAIL,
            "avatar_initials": AMC_ADMIN_AVATAR,
            "status": "Active",
            "is_superuser": 1,
        }
        if rbac_json_path.exists():
            try:
                with open(rbac_json_path, "w", encoding="utf-8") as f:
                    json.dump([admin_profile], f, indent=2, ensure_ascii=False)
            except Exception:
                pass
        if users_data_path.exists():
            try:
                with open(users_data_path, "w", encoding="utf-8") as f:
                    json.dump({"users": [admin_profile]}, f, indent=2, ensure_ascii=False)
            except Exception:
                pass

    return summary


def clean_user_tokens(
    conn: sqlite3.Connection,
    username: str,
    dry_run: bool = False,
) -> Dict[str, int]:
    """Delete revoked_tokens and invitation_tokens associated with `username`."""
    tables = set(get_all_tables(conn))
    cursor = conn.cursor()
    counts = {"revoked_tokens": 0, "invitation_tokens": 0}

    if "revoked_tokens" in tables:
        if dry_run:
            cursor.execute('SELECT COUNT(*) FROM "revoked_tokens" WHERE LOWER(username) = LOWER(?);', (username,))
            counts["revoked_tokens"] = cursor.fetchone()[0]
        else:
            cursor.execute('DELETE FROM "revoked_tokens" WHERE LOWER(username) = LOWER(?);', (username,))
            counts["revoked_tokens"] = max(0, cursor.rowcount)

    if "invitation_tokens" in tables:
        if dry_run:
            cursor.execute(
                'SELECT COUNT(*) FROM "invitation_tokens" WHERE LOWER(username) = LOWER(?) OR LOWER(COALESCE(created_by, \'\')) = LOWER(?);',
                (username, username),
            )
            counts["invitation_tokens"] = cursor.fetchone()[0]
        else:
            cursor.execute(
                'DELETE FROM "invitation_tokens" WHERE LOWER(username) = LOWER(?) OR LOWER(COALESCE(created_by, \'\')) = LOWER(?);',
                (username, username),
            )
            counts["invitation_tokens"] = max(0, cursor.rowcount)

    if not dry_run:
        conn.commit()
    return counts


def clean_user_data(
    conn: sqlite3.Connection,
    username: str,
    dry_run: bool = False,
    chat_sessions_dir: Path = DEFAULT_CHAT_SESSIONS_DIR,
    chat_evidence_dir: Path = DEFAULT_CHAT_EVIDENCE_DIR,
    logs_dir: Path = DEFAULT_BACKEND_LOGS_DIR,
    root_logs_dir: Path = DEFAULT_ROOT_LOGS_DIR,
    review_queue_db_path: Path = DEFAULT_REVIEW_QUEUE_DB_PATH,
    repair_engine_dir: Path = DEFAULT_REPAIR_ENGINE_DIR,
    repair_service_url: Optional[str] = DEFAULT_REPAIR_SERVICE_URL,
    keep_chat_logs: bool = False,
    skip_running_services: bool = False,
) -> Dict[str, Any]:
    """Clear ALL application data belonging to `username` (e.g. 'amc_admin') while keeping their user account."""
    patch_res = clean_repair_patches(
        conn=conn,
        dry_run=dry_run,
        target_user=username,
        logs_dir=logs_dir,
        root_logs_dir=root_logs_dir,
        repair_engine_dir=repair_engine_dir,
        repair_service_url=repair_service_url,
        skip_running_services=skip_running_services,
    )
    repair_res = clean_repair_tasks(
        conn=conn,
        dry_run=dry_run,
        target_user=username,
        review_queue_db_path=review_queue_db_path,
        clear_feedback_issues=True,
    )
    fb_res = clean_feedback_and_issues(
        conn=conn,
        dry_run=dry_run,
        target_user=username,
        logs_dir=logs_dir,
        root_logs_dir=root_logs_dir,
    )
    if not dry_run and "feedback_issues" in set(get_all_tables(conn)):
        removed_refs: Set[str] = set()
        for pid in patch_res.get("removed_patch_ids", []):
            removed_refs.add(pid)
            removed_refs.add(f"task_{pid}")
        for prop_id in repair_res.get("removed_proposal_ids", []):
            removed_refs.add(prop_id)
        if removed_refs:
            cur = conn.cursor()
            refs_list = sorted(removed_refs)
            for i in range(0, len(refs_list), 500):
                chunk = refs_list[i : i + 500]
                ph = ",".join("?" for _ in chunk)
                cur.execute(
                    f"""
                    UPDATE "feedback_issues"
                    SET repair_task_id = NULL,
                        status = CASE WHEN status = 'in_repair' THEN 'reported' ELSE status END,
                        updated_at = ?
                    WHERE repair_task_id IN ({ph});
                    """,
                    [datetime.now(timezone.utc).isoformat(), *chunk],
                )
            conn.commit()
    chat_res = clean_chat_history(
        conn=conn,
        dry_run=dry_run,
        chat_sessions_dir=chat_sessions_dir,
        chat_evidence_dir=chat_evidence_dir,
        logs_dir=logs_dir,
        root_logs_dir=root_logs_dir,
        target_user=username,
        keep_chat_logs=keep_chat_logs,
    )
    token_res = clean_user_tokens(conn, username=username, dry_run=dry_run)

    return {
        "patches": patch_res,
        "repair_tasks": repair_res,
        "feedback": fb_res,
        "chat": chat_res,
        "tokens": token_res,
    }


def clean_pycache_directories(
    project_dir: Path = PROJECT_ROOT,
    dry_run: bool = False,
    skip_venv: bool = False,
) -> Dict[str, Any]:
    """Recursively find and delete all __pycache__ directories within the project."""
    summary: Dict[str, Any] = {
        "found_count": 0,
        "deleted_count": 0,
        "failed_count": 0,
        "pycache_paths": [],
    }

    target_dirs: List[Path] = []
    for root, dirs, _ in os.walk(str(project_dir)):
        if ".git" in dirs:
            dirs.remove(".git")
        if skip_venv and ".venv" in dirs:
            dirs.remove(".venv")

        for d in list(dirs):
            if d == "__pycache__":
                target_dirs.append(Path(root) / d)
                dirs.remove(d)

    summary["found_count"] = len(target_dirs)
    summary["pycache_paths"] = [str(p) for p in target_dirs]

    if dry_run:
        summary["deleted_count"] = len(target_dirs)
        return summary

    for p in target_dirs:
        if safe_remove_directory(p):
            summary["deleted_count"] += 1
        else:
            summary["failed_count"] += 1

    return summary


def clean_backend_logs(
    dry_run: bool = False,
    logs_dir: Path = DEFAULT_BACKEND_LOGS_DIR,
    root_logs_dir: Path = DEFAULT_ROOT_LOGS_DIR,
    provenance_db_path: Path = DEFAULT_PROVENANCE_DB_PATH,
    repair_engine_dir: Path = DEFAULT_REPAIR_ENGINE_DIR,
) -> Dict[str, Any]:
    """Clear all backend and repair-engine log files and provenance logs without disrupting future logging."""
    summary: Dict[str, Any] = {
        "truncated_log_files": [],
        "removed_rotated_log_files": 0,
        "removed_audit_files": 0,
        "removed_session_folders": 0,
        "metrics_cleaned": 0,
        "provenance_rows_removed": 0,
    }

    standard_log_names = [
        "app.log",
        "app.jsonl",
        "feedback_loop.log",
        "feedback_loop.jsonl",
        "repair_engine.log",
        "repair_engine.jsonl",
        "cypher_audit.jsonl",
        "governance_audit.jsonl",
        "compliance_audit.jsonl",
        "audit_trail.jsonl",
        "audit_trail_immutable.jsonl",
    ]

    for base in [logs_dir, root_logs_dir, repair_engine_dir / "logs", repair_engine_dir / "src" / "logs"]:
        if not base.exists():
            continue
        for name in standard_log_names:
            target = base / name
            if target.exists():
                summary["truncated_log_files"].append(str(target))
                if not dry_run:
                    safe_truncate_file(target)

        # Remove rotated log files (e.g. app.jsonl.1, app.log.1) and ephemeral audit JSONL/MD files
        for f in base.iterdir():
            if not f.is_file() or f.name in standard_log_names:
                continue
            if f.name.startswith("app.log.") or f.name.startswith("app.jsonl."):
                if dry_run:
                    summary["removed_rotated_log_files"] += 1
                elif _safe_unlink(f) or safe_truncate_file(f):
                    summary["removed_rotated_log_files"] += 1
            elif f.name.startswith("query_execution_audit_") or f.name.startswith("evidence_action_logs_"):
                if dry_run:
                    summary["removed_audit_files"] += 1
                elif _safe_unlink(f) or safe_truncate_file(f):
                    summary["removed_audit_files"] += 1

    metrics_dir = logs_dir / "metrics"
    if metrics_dir.exists():
        for mf in metrics_dir.glob("*.json"):
            if dry_run:
                summary["metrics_cleaned"] += 1
            elif _safe_unlink(mf):
                summary["metrics_cleaned"] += 1
        if not dry_run:
            metrics_dir.mkdir(parents=True, exist_ok=True)

    for base in [logs_dir, root_logs_dir]:
        if not base.exists():
            continue
        for sub in base.glob("session_*"):
            if sub.is_dir():
                if dry_run:
                    summary["removed_session_folders"] += 1
                elif safe_remove_directory(sub):
                    summary["removed_session_folders"] += 1

    if provenance_db_path.exists():
        try:
            pconn = sqlite3.connect(str(provenance_db_path), timeout=30.0)
            pcursor = pconn.cursor()
            ptables = get_all_tables(pconn)
            for pt in ptables:
                if dry_run:
                    pcursor.execute(f'SELECT COUNT(*) FROM "{pt}";')
                    summary["provenance_rows_removed"] += pcursor.fetchone()[0]
                else:
                    pcursor.execute(f'DELETE FROM "{pt}";')
                    summary["provenance_rows_removed"] += max(0, pcursor.rowcount)
                    _reset_sqlite_sequence(pcursor, pt)
            if not dry_run:
                pconn.commit()
            pconn.close()
        except Exception:
            pass

    if not dry_run:
        logs_dir.mkdir(parents=True, exist_ok=True)
        (logs_dir / "chat_sessions").mkdir(parents=True, exist_ok=True)
        (logs_dir / "chat_query_evidence").mkdir(parents=True, exist_ok=True)
        (logs_dir / "metrics").mkdir(parents=True, exist_ok=True)

    return summary


def notify_running_services(
    *,
    backend_url: Optional[str] = DEFAULT_BACKEND_URL,
    repair_service_url: Optional[str] = DEFAULT_REPAIR_SERVICE_URL,
    clear_feedback: bool = True,
    clear_repair_tasks: bool = True,
    clear_repair_patches: bool = True,
    clear_caches: bool = True,
    target_user: Optional[str] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Notify running backend (8000) and repair engine (8002) servers to flush in-memory state."""
    results: Dict[str, Any] = {
        "backend_cleared": False,
        "backend_layers": [],
        "repair_service_cleared": False,
        "repair_service_patches_cleared": 0,
    }
    if dry_run:
        return results

    if backend_url:
        try:
            import httpx
            from app.auth.security import issue_session_token
            from app.config import get_settings

            settings = get_settings()
            token, _ = issue_session_token(AMC_ADMIN_USERNAME, settings.auth_secret_key, ttl_minutes=5)
            payload = {
                "clear_feedback": clear_feedback,
                "clear_repair_tasks": clear_repair_tasks,
                "clear_repair_patches": clear_repair_patches,
                "clear_caches": clear_caches,
                "username": target_user,
            }
            res = httpx.post(
                f"{backend_url.rstrip('/')}/api/admin/runtime-state/clear",
                json=payload,
                headers={"Authorization": f"Bearer {token}"},
                timeout=8.0,
            )
            if res.status_code == 200:
                body = res.json()
                results["backend_cleared"] = True
                results["backend_layers"] = body.get("cleared_layers", [])
        except Exception:
            pass

    if repair_service_url and clear_repair_patches:
        try:
            import httpx
            from app.services.repair_service_auth import build_repair_user_headers
            headers = build_repair_user_headers(AMC_ADMIN_USERNAME, roles=["admin", "reviewer"])
            payload = {"username": target_user} if target_user else {}
            res = httpx.post(
                f"{repair_service_url.rstrip('/')}/api/patches/clear",
                json=payload,
                headers=headers,
                timeout=8.0,
            )
            if res.status_code == 200:
                body = res.json()
                results["repair_service_cleared"] = True
                results["repair_service_patches_cleared"] = int(body.get("patches_cleared", 0))
        except Exception:
            pass

    return results


# ===========================================================================
# Verification Routine
# ===========================================================================

def verify_amc_admin_accessibility(
    conn: sqlite3.Connection,
    target_username: str = AMC_ADMIN_USERNAME,
    target_password: str = AMC_ADMIN_PASSWORD,
    db_path: Optional[Path] = None,
) -> Tuple[bool, str]:
    """Verify that the amc_admin account exists, is active, and authenticates properly."""
    cursor = conn.cursor()
    cursor.execute(
        "SELECT username, password_hash, status, role, email FROM auth_users WHERE LOWER(username) = LOWER(?);",
        (target_username,),
    )
    row = cursor.fetchone()

    if not row:
        return False, f"User '{target_username}' does not exist in 'auth_users'."

    username, password_hash, status_val, role, email = row[0], row[1], row[2], row[3], row[4]

    if status_val.lower() != "active":
        return False, f"User '{username}' status is '{status_val}', expected 'Active'."

    if not verify_pbkdf2_password(target_password, password_hash):
        return False, f"Password hash verification failed for '{username}'."

    auth_service_status = "verified via direct PBKDF2 hash check"
    tmp_engine = None
    try:
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from app.auth.service import AuthService
        from app.auth.sql_repository import SqlUserRepository
        from app.core.database import SessionLocal

        if db_path is not None and Path(db_path).resolve() != DEFAULT_DB_PATH.resolve():
            tmp_engine = create_engine(f"sqlite:///{Path(db_path).resolve()}")
            session_factory = sessionmaker(bind=tmp_engine, autoflush=False, autocommit=False)
        else:
            session_factory = SessionLocal

        repo = SqlUserRepository(session_factory=session_factory)
        auth_service = AuthService(repository=repo, secret_key="verify-secret", session_ttl_minutes=60)
        auth_res = auth_service.authenticate(target_username, target_password)
        if auth_res.success:
            auth_service_status = "fully verified via AuthService + SqlUserRepository"
        else:
            return False, f"AuthService failed to authenticate '{username}': {auth_res.error}"
    except Exception as exc:
        auth_service_status += f" (AuthService test skipped: {exc})"
    finally:
        if tmp_engine is not None:
            tmp_engine.dispose()

    return True, f"User '{username}' verified active (Role: '{role}', Email: '{email}', {auth_service_status})."


# ===========================================================================
# Complete & Selective Cleanup Orchestrator
# ===========================================================================

def _vacuum_and_checkpoint(conn: sqlite3.Connection, label: str = "data.db") -> None:
    """Safely checkpoint WAL and VACUUM SQLite without crashing if another worker holds a transient lock."""
    cursor = conn.cursor()
    try:
        cursor.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    except Exception:
        pass
    try:
        conn.isolation_level = None
        cursor.execute("VACUUM;")
        conn.isolation_level = ""
        print(f"  [OK] {label} VACUUM completed.")
    except sqlite3.OperationalError as exc:
        conn.isolation_level = ""
        print(f"  [INFO] {label} VACUUM skipped (database busy/in use by running server: {exc})")


def run_complete_cleanup(
    db_path: Path = DEFAULT_DB_PATH,
    project_dir: Path = PROJECT_ROOT,
    backend_logs_dir: Path = DEFAULT_BACKEND_LOGS_DIR,
    root_logs_dir: Path = DEFAULT_ROOT_LOGS_DIR,
    chat_sessions_dir: Path = DEFAULT_CHAT_SESSIONS_DIR,
    chat_evidence_dir: Path = DEFAULT_CHAT_EVIDENCE_DIR,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    review_queue_db_path: Path = DEFAULT_REVIEW_QUEUE_DB_PATH,
    provenance_db_path: Path = DEFAULT_PROVENANCE_DB_PATH,
    repair_engine_dir: Path = DEFAULT_REPAIR_ENGINE_DIR,
    rbac_json_path: Optional[Path] = None,
    users_data_path: Optional[Path] = None,
    backend_url: Optional[str] = DEFAULT_BACKEND_URL,
    repair_service_url: Optional[str] = DEFAULT_REPAIR_SERVICE_URL,
    dry_run: bool = False,
    backup: bool = True,
    skip_vacuum: bool = False,
    skip_venv: bool = False,
    force: bool = False,
    clear_feedback_issues: Optional[bool] = None,
    clear_repair_tasks: Optional[bool] = None,
    clear_repair_patches: Optional[bool] = None,
    user_filter: str = "all",
    keep_user: str = AMC_ADMIN_USERNAME,
    keep_chat_logs: bool = False,
    skip_running_services: bool = False,
) -> bool:
    """Execute complete or selective application cleanup while preserving DB schemas & amc_admin."""
    db_path = Path(db_path).resolve()
    project_dir = Path(project_dir).resolve()
    backend_logs_dir = Path(backend_logs_dir).resolve()
    root_logs_dir = Path(root_logs_dir).resolve()
    chat_sessions_dir = Path(chat_sessions_dir).resolve()
    chat_evidence_dir = Path(chat_evidence_dir).resolve()
    cache_dir = Path(cache_dir).resolve()
    review_queue_db_path = Path(review_queue_db_path).resolve()
    provenance_db_path = Path(provenance_db_path).resolve()
    repair_engine_dir = Path(repair_engine_dir).resolve()
    resolved_rbac_json = Path(rbac_json_path).resolve() if rbac_json_path else (
        DEFAULT_USERS_RBAC_PATH if project_dir == PROJECT_ROOT.resolve() else project_dir / "backend" / "config" / "users_rbac.json"
    )
    resolved_users_json = Path(users_data_path).resolve() if users_data_path else (
        DEFAULT_USERS_DATA_PATH if project_dir == PROJECT_ROOT.resolve() else project_dir / "backend" / "app" / "auth" / "data" / "users.json"
    )

    has_selective_domains = any(
        flag is True for flag in (clear_feedback_issues, clear_repair_tasks, clear_repair_patches)
    )
    scoped_user = None if user_filter.strip().lower() == "all" else user_filter.strip()
    is_full_cleanup = (not has_selective_domains) and (scoped_user is None)

    do_feedback = True if is_full_cleanup else bool(clear_feedback_issues)
    do_repair_tasks = True if is_full_cleanup else bool(clear_repair_tasks)
    do_repair_patches = True if is_full_cleanup else bool(clear_repair_patches)
    is_user_full_wipe = (not has_selective_domains) and (scoped_user is not None)

    mode_label = "FULL APPLICATION CLEANUP"
    if is_user_full_wipe:
        mode_label = f"USER-SCOPED FULL DATA CLEANUP (user={scoped_user})"
    elif has_selective_domains:
        selected = [
            name
            for name, active in (
                ("feedback_issues", do_feedback),
                ("repair_tasks", do_repair_tasks),
                ("repair_patches", do_repair_patches),
            )
            if active
        ]
        mode_label = f"SELECTIVE CLEANUP ({', '.join(selected)}; user={scoped_user or 'all'})"

    print("=" * 80)
    print(f" AMC CLEANUP UTILITY - {mode_label}")
    print("=" * 80)
    print(f"Target Database      : {db_path}")
    print(f"Review Queue DB      : {review_queue_db_path}")
    print(f"Project Root         : {project_dir}")
    print(f"Preserved Admin User : {keep_user}")
    print(f"Backup Mode          : {'Atomic snapshot enabled' if backup else 'DISABLED'}")
    print(f"Dry Run Mode         : {'ENABLED (Simulate only)' if dry_run else 'DISABLED (Apply changes)'}")
    print("=" * 80)

    if not db_path.exists():
        print(f"\n[ERROR] Database file not found at: {db_path}")
        return False

    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row

    try:
        ensure_database_schema(conn, db_path=db_path)
        initial_tables = get_all_tables(conn)
        initial_counts = get_table_counts(conn, initial_tables)

        cursor = conn.cursor()
        cursor.execute("SELECT username FROM auth_users;")
        initial_users = [row[0] for row in cursor.fetchall()]

        print(f"\nInitial Database State: {len(initial_tables)} table(s), {sum(initial_counts.values())} total rows.")
        print(f"Initial Users Count   : {len(initial_users)} user(s) in 'auth_users'.")

        if not force and not dry_run:
            print("\n" + "!" * 80)
            print(" CONFIRMATION REQUIRED:")
            if is_full_cleanup:
                print(" This operation will permanently delete:")
                print("  1. All feedback entries, feedback issues, category counts & evaluation records")
                print("  2. All repair tasks, repair proposals, reindex/outbox jobs & review_queue.db")
                print("  3. All correction/repair patches (DB, memory, Redis, Repair Engine, Neo4j ShadowPatch)")
                print("  4. All recent chat history, sessions & cached data")
                print(f"  5. All data records in data.db & user accounts except '{keep_user}' (whose data is also cleared)")
                print("  6. All __pycache__ directories and backend/repair logs (preserving schemas & configs)")
            else:
                print(f" Mode: {mode_label}")
                print(" Confirm proceeding with cleanup (database columns & schemas are preserved).")
            print("!" * 80)
            try:
                confirmation = input("Type 'yes' to proceed with cleanup: ").strip().lower()
            except (KeyboardInterrupt, EOFError):
                print("\n[ABORTED] Operation cancelled by user.")
                return False
            if confirmation != "yes":
                print("[ABORTED] Confirmation not received ('yes' required). No changes made.")
                return False

        if backup and not dry_run:
            print("\n[PRE-FLIGHT] Creating atomic SQLite backup of data.db...")
            backup_path = create_atomic_backup(conn, db_path)
            print(f"  [OK] Snapshot saved to: {backup_path.name}")
        else:
            print("\n[PRE-FLIGHT] Skipping database backup.")

        if is_full_cleanup:
            print("\n[Step 1/9] Deleting recent chat history and sessions...")
            chat_res = clean_chat_history(
                conn=conn,
                dry_run=dry_run,
                chat_sessions_dir=chat_sessions_dir,
                chat_evidence_dir=chat_evidence_dir,
                logs_dir=backend_logs_dir,
                root_logs_dir=root_logs_dir,
                keep_chat_logs=keep_chat_logs,
            )
            for tbl, cnt in chat_res["db_records_removed"].items():
                print(f"  [OK] Table '{tbl}': removed {cnt} record(s)")
            print(f"  [OK] Removed {chat_res['session_files_removed']} chat session JSON file(s)")
            print(f"  [OK] Removed {chat_res['evidence_files_removed']} chat query evidence JSON file(s)")

            print("\n[Step 2/9] Clearing feedback records, feedback issues & category counts...")
            fb_res = clean_feedback_and_issues(
                conn=conn,
                dry_run=dry_run,
                logs_dir=backend_logs_dir,
                root_logs_dir=root_logs_dir,
            )
            for tbl, cnt in fb_res["db_records_removed"].items():
                print(f"  [OK] Table '{tbl}': removed {cnt} record(s)")

            print("\n[Step 3/9] Clearing repair tasks, proposals & review_queue.db...")
            rt_res = clean_repair_tasks(
                conn=conn,
                dry_run=dry_run,
                review_queue_db_path=review_queue_db_path,
                clear_feedback_issues=True,
            )
            for tbl, cnt in rt_res["db_records_removed"].items():
                print(f"  [OK] Table '{tbl}': removed {cnt} record(s)")
            print(f"  [OK] Review Queue DB: removed {rt_res['review_queue_removed']} record(s)")

            print("\n[Step 4/9] Clearing repair/correction patches across all stores...")
            rp_res = clean_repair_patches(
                conn=conn,
                dry_run=dry_run,
                logs_dir=backend_logs_dir,
                root_logs_dir=root_logs_dir,
                repair_engine_dir=repair_engine_dir,
                repair_service_url=repair_service_url,
                skip_running_services=skip_running_services,
            )
            for tbl, cnt in rp_res["db_records_removed"].items():
                print(f"  [OK] Table '{tbl}': removed {cnt} record(s)")
            print(f"  [OK] Redis keys removed: {rp_res['redis_keys_removed']}, Neo4j ShadowPatch removed: {rp_res['neo4j_shadow_patches_removed']}, Repair Service removed: {rp_res['repair_service_patches_removed']}")

            print("\n[Step 5/9] Clearing intent cache and associated cached data...")
            cache_res = clean_intent_cache(
                dry_run=dry_run,
                logs_dir=backend_logs_dir,
                root_logs_dir=root_logs_dir,
                cache_dir=cache_dir,
            )
            for cf in cache_res["files_cleared"]:
                print(f"  [OK] Reset cache store file: {Path(cf).name}")
            for layer in cache_res["in_memory_layers_cleared"]:
                print(f"  [OK] In-memory cache invalidated: {layer}")

            print("\n[Step 6/9] Removing remaining records from data.db while preserving schema...")
            db_res = clean_database_records(
                conn=conn,
                dry_run=dry_run,
                exempt_tables=set(DEFAULT_EXEMPT_TABLES),
            )
            for tbl, cnt in db_res.items():
                print(f"  [OK] Table '{tbl}': truncated {cnt} row(s)")

            print(f"\n[Step 7/9] Cleaning user accounts and preserving '{keep_user}' (clearing all its data)...")
            user_res = clean_and_seed_users(
                conn=conn,
                dry_run=dry_run,
                target_username=keep_user,
                target_password=AMC_ADMIN_PASSWORD,
                rbac_json_path=resolved_rbac_json,
                users_data_path=resolved_users_json,
                delete_other_users=True,
            )
            print(f"  [OK] Deleted {user_res['deleted_users_count']} other user account(s)")
            print(f"  [OK] Target user '{keep_user}': {user_res['admin_action']} with password '{AMC_ADMIN_PASSWORD}'")

            print("\n[Step 8/9] Recursively deleting __pycache__ directories and clearing logs...")
            pycache_res = clean_pycache_directories(project_dir=project_dir, dry_run=dry_run, skip_venv=skip_venv)
            print(f"  [OK] Removed {pycache_res['deleted_count']}/{pycache_res['found_count']} '__pycache__' directories")
            log_res = clean_backend_logs(
                dry_run=dry_run,
                logs_dir=backend_logs_dir,
                root_logs_dir=root_logs_dir,
                provenance_db_path=provenance_db_path,
                repair_engine_dir=repair_engine_dir,
            )
            print(f"  [OK] Truncated {len(log_res['truncated_log_files'])} log file(s), removed {log_res['removed_rotated_log_files']} rotated log(s), {log_res['removed_audit_files']} audit file(s), {log_res['provenance_rows_removed']} provenance row(s)")

            print("\n[Step 9/9] Synchronizing running backend/repair services...")
            if not skip_running_services:
                srv_res = notify_running_services(
                    backend_url=backend_url,
                    repair_service_url=None,  # Already cleared in Step 4
                    clear_feedback=True,
                    clear_repair_tasks=True,
                    clear_repair_patches=True,
                    clear_caches=True,
                    dry_run=dry_run,
                )
                if srv_res["backend_cleared"]:
                    print(f"  [OK] Running backend runtime state cleared: {', '.join(srv_res['backend_layers'])}")
                else:
                    print("  [INFO] No live backend server notified (not running or skipped).")
        elif is_user_full_wipe and scoped_user is not None:
            print(f"\n[Step 1/3] Clearing all application data for user '{scoped_user}'...")
            u_res = clean_user_data(
                conn=conn,
                username=scoped_user,
                dry_run=dry_run,
                chat_sessions_dir=chat_sessions_dir,
                chat_evidence_dir=chat_evidence_dir,
                logs_dir=backend_logs_dir,
                root_logs_dir=root_logs_dir,
                review_queue_db_path=review_queue_db_path,
                repair_engine_dir=repair_engine_dir,
                repair_service_url=repair_service_url,
                keep_chat_logs=keep_chat_logs,
                skip_running_services=skip_running_services,
            )
            print(f"  [OK] Feedback removed: {u_res['feedback']['db_records_removed']}")
            print(f"  [OK] Repair tasks removed: {u_res['repair_tasks']['db_records_removed']} (review_queue={u_res['repair_tasks']['review_queue_removed']})")
            print(f"  [OK] Repair patches removed: {u_res['patches']['db_records_removed']}")
            print(f"  [OK] Chat records removed: {u_res['chat']['db_records_removed']}")
            print(f"  [OK] User tokens removed: {u_res['tokens']}")

            print(f"\n[Step 2/3] Ensuring '{keep_user}' account stays active and clean...")
            clean_and_seed_users(
                conn=conn,
                dry_run=dry_run,
                target_username=keep_user,
                target_password=AMC_ADMIN_PASSWORD,
                rbac_json_path=resolved_rbac_json,
                users_data_path=resolved_users_json,
                delete_other_users=False,
            )

            print("\n[Step 3/3] Synchronizing running services for user-scoped cleanup...")
            if not skip_running_services:
                srv_res = notify_running_services(
                    backend_url=backend_url,
                    repair_service_url=None,
                    clear_feedback=True,
                    clear_repair_tasks=True,
                    clear_repair_patches=True,
                    clear_caches=True,
                    target_user=scoped_user,
                    dry_run=dry_run,
                )
                if srv_res["backend_cleared"]:
                    print(f"  [OK] Running backend runtime state cleared for '{scoped_user}'")
        else:
            # Selective domain cleanup (--clear-feedback-issues / --clear-repair-tasks / --clear-repair-patches)
            if do_repair_patches:
                print("\n[Selective] Clearing repair/correction patches...")
                rp_res = clean_repair_patches(
                    conn=conn,
                    dry_run=dry_run,
                    target_user=scoped_user,
                    logs_dir=backend_logs_dir,
                    root_logs_dir=root_logs_dir,
                    repair_engine_dir=repair_engine_dir,
                    repair_service_url=repair_service_url,
                    skip_running_services=skip_running_services,
                )
                print(f"  [OK] Patches removed: {rp_res['db_records_removed']} (Redis={rp_res['redis_keys_removed']}, Neo4j={rp_res['neo4j_shadow_patches_removed']}, RepairSvc={rp_res['repair_service_patches_removed']})")

            if do_repair_tasks:
                print("\n[Selective] Clearing repair tasks, proposals & review_queue.db...")
                rt_res = clean_repair_tasks(
                    conn=conn,
                    dry_run=dry_run,
                    target_user=scoped_user,
                    review_queue_db_path=review_queue_db_path,
                    clear_feedback_issues=do_feedback,
                )
                print(f"  [OK] Repair tasks removed: {rt_res['db_records_removed']} (review_queue={rt_res['review_queue_removed']}, issues_unlinked={rt_res['issues_unlinked']})")

            if do_feedback:
                print("\n[Selective] Clearing feedback & feedback issues...")
                fb_res = clean_feedback_and_issues(
                    conn=conn,
                    dry_run=dry_run,
                    target_user=scoped_user,
                    logs_dir=backend_logs_dir,
                    root_logs_dir=root_logs_dir,
                )
                print(f"  [OK] Feedback/issues removed: {fb_res['db_records_removed']}")

            if not skip_running_services:
                notify_running_services(
                    backend_url=backend_url,
                    repair_service_url=None,
                    clear_feedback=do_feedback,
                    clear_repair_tasks=do_repair_tasks,
                    clear_repair_patches=do_repair_patches,
                    clear_caches=(do_feedback or do_repair_patches),
                    target_user=scoped_user,
                    dry_run=dry_run,
                )

        if not skip_vacuum and not dry_run:
            print("\n[POST-CLEANUP] Checkpointing WAL and vacuuming SQLite databases...")
            _vacuum_and_checkpoint(conn, "data.db")
            if review_queue_db_path.exists() and (is_full_cleanup or do_repair_tasks or is_user_full_wipe):
                rconn = sqlite3.connect(str(review_queue_db_path), timeout=30.0)
                try:
                    _vacuum_and_checkpoint(rconn, "review_queue.db")
                finally:
                    rconn.close()

        print("\n" + "=" * 80)
        print(" DATABASE TABLES AND RECORD SUMMARY")
        print("=" * 80)
        final_tables = get_all_tables(conn)
        final_counts = get_table_counts(conn, final_tables)

        print(f"{'Table Name':<35} | {'Initial':>8} | {'Final':>8} | {'Removed':>8} | {'Status'}")
        print("-" * 80)
        for tbl in final_tables:
            i_cnt = initial_counts.get(tbl, 0)
            f_cnt = final_counts.get(tbl, 0)
            r_cnt = i_cnt - f_cnt
            if tbl == "auth_users":
                status_str = f"PRESERVED ({keep_user})"
            elif tbl == "alembic_version":
                status_str = "PRESERVED (Schema version)"
            elif f_cnt == 0:
                status_str = "EMPTY (Schema preserved)"
            else:
                status_str = "PRESERVED / FILTERED"
            print(f"{tbl:<35} | {i_cnt:>8} | {f_cnt:>8} | {r_cnt:>8} | {status_str}")
        print("=" * 80)

        cursor.execute("PRAGMA foreign_key_check;")
        fk_violations = cursor.fetchall()
        if fk_violations:
            print(f"\n[WARNING] PRAGMA foreign_key_check reported violations: {fk_violations}")
        else:
            print("\n[OK] Foreign key integrity check: 0 violations.")

        print(f"\n[VERIFICATION] Verifying '{keep_user}' account accessibility...")
        if dry_run:
            print(f"  [DRY RUN] Would verify '{keep_user}' with password '{AMC_ADMIN_PASSWORD}'.")
            return True

        admin_ok, admin_msg = verify_amc_admin_accessibility(conn, target_username=keep_user, db_path=db_path)
        if admin_ok:
            print(f"  [SUCCESS] {admin_msg}")
        else:
            print(f"  [FAILED] {admin_msg}")
            return False

        print("\n" + "=" * 80)
        print(" CLEANUP COMPLETE: Database schemas and columns preserved,")
        print(" target feedback, feedback issues, repair tasks, repair patches & user data cleared,")
        print(f" and '{keep_user}' remains active and accessible.")
        print("=" * 80)
        return True

    except Exception as exc:
        print(f"\n[ERROR] An unexpected error occurred during cleanup: {exc}")
        try:
            conn.rollback()
            print("[INFO] Transaction rolled back.")
        except Exception:
            pass
        raise
    finally:
        conn.close()


# ===========================================================================
# CLI Interface & Entry Point
# ===========================================================================

def main():
    """CLI Argument Parsing and Execution Entry Point."""
    parser = argparse.ArgumentParser(
        description=(
            "Complete and selective application cleanup utility: clears feedback, "
            "feedback issues, repair tasks, review_queue.db, repair/correction patches, "
            "recent chat history, intent cache, and data.db records while preserving "
            "schemas/columns and keeping 'amc_admin' (clearing all data for this user)."
        )
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        default=DEFAULT_DB_PATH,
        help=f"Path to data.db SQLite file (default: {DEFAULT_DB_PATH})",
    )
    parser.add_argument(
        "--review-queue-db-path",
        type=Path,
        default=DEFAULT_REVIEW_QUEUE_DB_PATH,
        help=f"Path to review_queue.db SQLite file (default: {DEFAULT_REVIEW_QUEUE_DB_PATH})",
    )
    parser.add_argument(
        "--project-dir",
        type=Path,
        default=PROJECT_ROOT,
        help=f"Root project directory to scan for __pycache__ (default: {PROJECT_ROOT})",
    )
    parser.add_argument(
        "--logs-dir",
        type=Path,
        default=DEFAULT_BACKEND_LOGS_DIR,
        help=f"Path to backend logs directory (default: {DEFAULT_BACKEND_LOGS_DIR})",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=DEFAULT_CACHE_DIR,
        help=f"Path to backend cache directory (default: {DEFAULT_CACHE_DIR})",
    )
    parser.add_argument(
        "--chat-sessions-dir",
        type=Path,
        default=DEFAULT_CHAT_SESSIONS_DIR,
        help=f"Path to chat sessions directory (default: {DEFAULT_CHAT_SESSIONS_DIR})",
    )
    parser.add_argument(
        "--chat-evidence-dir",
        type=Path,
        default=DEFAULT_CHAT_EVIDENCE_DIR,
        help=f"Path to chat query evidence directory (default: {DEFAULT_CHAT_EVIDENCE_DIR})",
    )
    parser.add_argument(
        "--backend-url",
        type=str,
        default=DEFAULT_BACKEND_URL,
        help=f"Running backend API base URL for runtime cache flush (default: {DEFAULT_BACKEND_URL})",
    )
    parser.add_argument(
        "--repair-service-url",
        type=str,
        default=DEFAULT_REPAIR_SERVICE_URL,
        help=f"Running Repair Engine service URL (default: {DEFAULT_REPAIR_SERVICE_URL})",
    )
    parser.add_argument(
        "--skip-running-services",
        action="store_true",
        help="Skip HTTP notifications to running backend / repair-engine servers",
    )
    parser.add_argument(
        "--clear-feedback-issues",
        "--clear-feedback",
        dest="clear_feedback_issues",
        action="store_true",
        help="Selectively clear feedback records, feedback_issues, category counts, and feedback caches",
    )
    parser.add_argument(
        "--clear-repair-tasks",
        action="store_true",
        help="Selectively clear repair tasks, repair_proposals, reindex/outbox jobs, issue task links, and review_queue.db",
    )
    parser.add_argument(
        "--clear-repair-patches",
        "--clear-patches",
        dest="clear_repair_patches",
        action="store_true",
        help="Selectively clear correction/repair patches across data.db, memory, Redis, Neo4j ShadowPatch, and Repair Engine",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simulate cleanup and report what would be deleted without making any changes",
    )
    parser.add_argument(
        "--no-backup",
        action="store_true",
        help="Do not create an atomic backup snapshot of data.db before cleanup",
    )
    parser.add_argument(
        "--skip-vacuum",
        action="store_true",
        help="Skip database VACUUM operation after deletion",
    )
    parser.add_argument(
        "--skip-venv-pycache",
        action="store_true",
        help="Skip cleaning __pycache__ inside .venv directory",
    )
    parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Bypass the interactive confirmation prompt",
    )
    parser.add_argument(
        "--verify-only",
        "--ensure-admin-only",
        action="store_true",
        help="Only verify 'amc_admin' account accessibility and schema without cleaning records",
    )
    parser.add_argument(
        "--user",
        "-u",
        type=str,
        default="all",
        help="Scope cleanup to a specific user's data (e.g. 'amc_admin') or 'all' for full cleanup (default: 'all')",
    )
    parser.add_argument(
        "--keep-chat-logs",
        action="store_true",
        help="Do not delete disk-based chat session JSON files",
    )
    parser.add_argument(
        "--all-tables",
        action="store_true",
        help="Truncate all non-exempt tables (default in full cleanup mode)",
    )
    parser.add_argument(
        "--keep-user",
        type=str,
        default=AMC_ADMIN_USERNAME,
        help=f"Admin user account to preserve (default: '{AMC_ADMIN_USERNAME}')",
    )

    args = parser.parse_args()

    if args.verify_only:
        db_path = Path(args.db_path).resolve()
        if not db_path.exists():
            print(f"[ERROR] Database file not found at: {db_path}")
            sys.exit(1)
        conn = sqlite3.connect(str(db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            print(f"Verifying '{args.keep_user}' account in {db_path}...")
            ok, msg = verify_amc_admin_accessibility(conn, target_username=args.keep_user)
            if ok:
                print(f"[SUCCESS] {msg}")
                sys.exit(0)
            else:
                print(f"[FAILED] {msg}")
                sys.exit(1)
        finally:
            conn.close()

    success = run_complete_cleanup(
        db_path=args.db_path,
        project_dir=args.project_dir,
        backend_logs_dir=args.logs_dir,
        root_logs_dir=PROJECT_ROOT / "logs",
        chat_sessions_dir=args.chat_sessions_dir,
        chat_evidence_dir=args.chat_evidence_dir,
        cache_dir=args.cache_dir,
        review_queue_db_path=args.review_queue_db_path,
        backend_url=args.backend_url,
        repair_service_url=args.repair_service_url,
        dry_run=args.dry_run,
        backup=not args.no_backup,
        skip_vacuum=args.skip_vacuum,
        skip_venv=args.skip_venv_pycache,
        force=args.yes,
        clear_feedback_issues=True if args.clear_feedback_issues else None,
        clear_repair_tasks=True if args.clear_repair_tasks else None,
        clear_repair_patches=True if args.clear_repair_patches else None,
        user_filter=args.user,
        keep_user=args.keep_user,
        keep_chat_logs=args.keep_chat_logs,
        skip_running_services=args.skip_running_services,
    )

    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
