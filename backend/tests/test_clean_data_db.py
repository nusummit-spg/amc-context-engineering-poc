"""Tests for backend/scripts/clean_data_db.py and runtime state clearing endpoints."""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = BACKEND_DIR / "scripts"
REPAIR_SRC = BACKEND_DIR.parent / "packages" / "amc-repair-engine" / "src"
for p in (str(BACKEND_DIR), str(SCRIPTS_DIR), str(REPAIR_SRC)):
    if p not in sys.path:
        sys.path.insert(0, p)

import clean_data_db  # noqa: E402


def _create_populated_fixture(tmp_path: Path) -> dict[str, Path]:
    """Create isolated temp DBs (data.db, review_queue.db, provenance.db) and disk artifacts."""
    proj = tmp_path / "proj"
    bdir = proj / "backend"
    logs_dir = bdir / "logs"
    root_logs_dir = proj / "logs"
    chat_sessions_dir = logs_dir / "chat_sessions"
    chat_evidence_dir = logs_dir / "chat_query_evidence"
    cache_dir = bdir / "cache"
    repair_dir = proj / "packages" / "amc-repair-engine"
    rbac_json = bdir / "config" / "users_rbac.json"
    users_json = bdir / "app" / "auth" / "data" / "users.json"

    for d in (
        logs_dir,
        root_logs_dir,
        chat_sessions_dir,
        chat_evidence_dir,
        cache_dir / "sub",
        logs_dir / "metrics",
        logs_dir / "session_sess_admin_1",
        repair_dir / "logs",
        rbac_json.parent,
        users_json.parent,
    ):
        d.mkdir(parents=True, exist_ok=True)

    rbac_json.write_text("[]", encoding="utf-8")
    users_json.write_text('{"users": []}', encoding="utf-8")
    (logs_dir / "app.log").write_text("log line\n", encoding="utf-8")
    (logs_dir / "app.jsonl.1").write_text("{}\n", encoding="utf-8")
    (logs_dir / "governance_audit.jsonl").write_text('{"action":"APPROVE"}\n', encoding="utf-8")
    (repair_dir / "logs" / "repair_engine.log").write_text("repair log\n", encoding="utf-8")
    (logs_dir / "intent_cache_store.json").write_text('{"k":"v"}', encoding="utf-8")
    (logs_dir / "savings_ledger.json").write_text('{"total_hits": 5}', encoding="utf-8")
    (logs_dir / "metrics" / "m1.json").write_text("{}", encoding="utf-8")
    (cache_dir / "sub" / "agg.parquet").write_text("cached", encoding="utf-8")

    # Session & evidence files for amc_admin and alice
    (chat_sessions_dir / "sess_admin_1.json").write_text(
        json.dumps({"session_id": "sess_admin_1", "user_id": "amc_admin", "history": []}),
        encoding="utf-8",
    )
    (chat_sessions_dir / "sess_alice_1.json").write_text(
        json.dumps({"session_id": "sess_alice_1", "user_id": "alice", "history": []}),
        encoding="utf-8",
    )
    (chat_evidence_dir / "chat_evidence_sess_admin_1.json").write_text(
        json.dumps({"session": {"session_id": "sess_admin_1", "user_id": "amc_admin"}, "query_evidence": []}),
        encoding="utf-8",
    )
    (chat_evidence_dir / "chat_evidence_sess_alice_1.json").write_text(
        json.dumps({"session": {"session_id": "sess_alice_1", "user_id": "alice"}, "query_evidence": []}),
        encoding="utf-8",
    )

    db_path = bdir / "data.db"
    rq_db_path = bdir / "app" / "data" / "review_queue.db"
    rq_db_path.parent.mkdir(parents=True, exist_ok=True)
    prov_db_path = bdir / "app" / "engine" / "logs" / "provenance.db"
    prov_db_path.parent.mkdir(parents=True, exist_ok=True)

    # Initialize full data.db schema using SQLAlchemy metadata
    conn = sqlite3.connect(str(db_path))
    clean_data_db.ensure_database_schema(conn, db_path=db_path)

    # Add alembic_version table to confirm migration tracking is preserved
    conn.execute("CREATE TABLE IF NOT EXISTS alembic_version (version_num VARCHAR(32) NOT NULL);")
    conn.execute("INSERT INTO alembic_version (version_num) VALUES ('018_correction_patches_durable');")

    now = "2026-12-01T10:00:00+00:00"
    admin_hash = clean_data_db.generate_pbkdf2_hash(clean_data_db.AMC_ADMIN_PASSWORD)
    alice_hash = clean_data_db.generate_pbkdf2_hash("AliceSecret@2026")

    conn.execute(
        """INSERT INTO auth_users (
            username, password_hash, display_name, email, role, department,
            avatar_initials, status, tenant_id, created_at, updated_at, is_superuser, last_login, last_login_ip
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);""",
        ("amc_admin", admin_hash, "Old Name", "amc_admin@amc.com", "Compliance & Regulatory Officer",
         "Compliance", "AA", "Active", "t1", now, now, 1, now, "127.0.0.1"),
    )
    conn.execute(
        """INSERT INTO auth_users (
            username, password_hash, display_name, email, role, department,
            avatar_initials, status, tenant_id, created_at, updated_at, is_superuser, last_login, last_login_ip
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);""",
        ("alice", alice_hash, "Alice", "alice@amc.com", "Analyst",
         "Research", "AL", "Active", "t1", now, now, 0, now, "127.0.0.2"),
    )

    conn.execute(
        "INSERT INTO chat_sessions (session_id, user_id, created_at, updated_at) VALUES (?, ?, ?, ?);",
        ("sess_admin_1", "amc_admin", now, now),
    )
    conn.execute(
        "INSERT INTO chat_sessions (session_id, user_id, created_at, updated_at) VALUES (?, ?, ?, ?);",
        ("sess_alice_1", "alice", now, now),
    )
    conn.execute(
        """INSERT INTO query_evidence (
            response_id, session_id, user_id, query_text, retrieval_mode,
            assembled_context_json, synthesis_output_json, created_at, archived, has_feedback
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 1);""",
        ("resp_admin_1", "sess_admin_1", "amc_admin", "Q1 admin", "hybrid", "{}", "{}", now),
    )
    conn.execute(
        """INSERT INTO query_evidence (
            response_id, session_id, user_id, query_text, retrieval_mode,
            assembled_context_json, synthesis_output_json, created_at, archived, has_feedback
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 1);""",
        ("resp_admin_2", "sess_admin_1", "amc_admin", "Shared Q", "hybrid", "{}", "{}", now),
    )
    conn.execute(
        """INSERT INTO query_evidence (
            response_id, session_id, user_id, query_text, retrieval_mode,
            assembled_context_json, synthesis_output_json, created_at, archived, has_feedback
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 1);""",
        ("resp_alice_1", "sess_alice_1", "alice", "Q2 alice", "hybrid", "{}", "{}", now),
    )

    # Exclusive issue for amc_admin, shared issue for amc_admin + alice
    conn.execute(
        """INSERT INTO feedback_issues (
            issue_id, canonical_query_text, query_hash, primary_entities, taxonomy_paths,
            status, repair_task_id, contributor_count, created_at, updated_at
        ) VALUES (?, ?, ?, '[]', '[]', ?, ?, ?, ?, ?);""",
        ("iss_admin_only", "Q1 admin", "hash_admin", "in_repair", "task_admin_1", 1, now, now),
    )
    conn.execute(
        """INSERT INTO feedback_issues (
            issue_id, canonical_query_text, query_hash, primary_entities, taxonomy_paths,
            status, repair_task_id, contributor_count, created_at, updated_at
        ) VALUES (?, ?, ?, '[]', '[]', ?, ?, ?, ?, ?);""",
        ("iss_shared", "Shared Q", "hash_shared", "in_repair", "task_shared_1", 2, now, now),
    )
    conn.execute(
        "INSERT INTO feedback_issue_category_counts (issue_id, category_code, count, updated_at) VALUES (?, ?, ?, ?);",
        ("iss_admin_only", "F01", 1, now),
    )
    conn.execute(
        "INSERT INTO feedback_issue_category_counts (issue_id, category_code, count, updated_at) VALUES (?, ?, ?, ?);",
        ("iss_shared", "F01", 1, now),
    )
    conn.execute(
        "INSERT INTO feedback_issue_category_counts (issue_id, category_code, count, updated_at) VALUES (?, ?, ?, ?);",
        ("iss_shared", "F09", 1, now),
    )

    conn.execute(
        """INSERT INTO response_feedback (
            feedback_id, response_id, interaction_id, session_id, turn_number, query_text,
            actor_id, selected_categories, categories, issue_id, created_at, updated_at
        ) VALUES (?, ?, ?, ?, 1, ?, ?, '["F01"]', '["F01"]', ?, ?, ?);""",
        ("fb_admin_1", "resp_admin_1", "int_1", "sess_admin_1", "Q1 admin", "amc_admin", "iss_admin_only", now, now),
    )
    conn.execute(
        """INSERT INTO response_feedback (
            feedback_id, response_id, interaction_id, session_id, turn_number, query_text,
            actor_id, selected_categories, categories, issue_id, created_at, updated_at
        ) VALUES (?, ?, ?, ?, 1, ?, ?, '["F01"]', '["F01"]', ?, ?, ?);""",
        ("fb_admin_shared", "resp_admin_2", "int_2", "sess_admin_1", "Shared Q", "amc_admin", "iss_shared", now, now),
    )
    conn.execute(
        """INSERT INTO response_feedback (
            feedback_id, response_id, interaction_id, session_id, turn_number, query_text,
            actor_id, selected_categories, categories, issue_id, created_at, updated_at
        ) VALUES (?, ?, ?, ?, 1, ?, ?, '["F09"]', '["F09"]', ?, ?, ?);""",
        ("fb_alice_shared", "resp_alice_1", "int_3", "sess_alice_1", "Shared Q", "alice", "iss_shared", now, now),
    )

    conn.execute(
        """INSERT INTO unified_evaluation_records (
            session_id, response_id, entry_route, feedback_ref, evidence_snapshot_ref,
            root_cause, severity, lifecycle_status, repair, repair_target, created_at, updated_at, created_by
        ) VALUES (?, ?, 'hitl', ?, ?, 'knowledge', 'high', 'open', 1, 'graph', ?, ?, 'test');""",
        ("sess_admin_1", "resp_admin_1", "fb_admin_1", "resp_admin_1", now, now),
    )
    conn.execute(
        """INSERT INTO unified_evaluation_records (
            session_id, response_id, entry_route, feedback_ref, evidence_snapshot_ref,
            root_cause, severity, lifecycle_status, repair, repair_target, created_at, updated_at, created_by
        ) VALUES (?, ?, 'hitl', ?, ?, 'knowledge', 'high', 'open', 1, 'graph', ?, ?, 'test');""",
        ("sess_alice_1", "resp_alice_1", "fb_alice_shared", "resp_alice_1", now, now),
    )

    conn.execute(
        """INSERT INTO repair_proposals (
            proposal_id, unified_record_ref, proposal_type, entity_id, attribute,
            confidence, status, created_at, reindex_required
        ) VALUES (?, ?, 'graph', 'FUND1', 'TER', 0.9, 'pending', ?, 0);""",
        ("prop_admin_1", "resp_admin_1", now),
    )
    conn.execute(
        """INSERT INTO repair_proposals (
            proposal_id, unified_record_ref, proposal_type, entity_id, attribute,
            confidence, status, created_at, reindex_required
        ) VALUES (?, ?, 'graph', 'FUND2', 'NAV', 0.9, 'pending', ?, 0);""",
        ("prop_alice_1", "resp_alice_1", now),
    )

    conn.execute(
        "INSERT INTO reindex_jobs (job_id, proposal_id, document_count, status, started_at, verified) VALUES (?, ?, 1, 'pending', ?, 0);",
        ("rj_admin_1", "prop_admin_1", now),
    )
    conn.execute(
        "INSERT INTO outbox_events (event_id, aggregate_type, aggregate_id, event_type, payload, status, created_at, retry_count, max_retries) VALUES (?, 'patch', 'patch_admin_1', 'TEST', '{}', 'pending', ?, 0, 3);",
        ("evt_1", now),
    )
    conn.execute(
        """INSERT INTO correction_patches (patch_id, entity_id, attribute, status, payload_json, updated_at)
           VALUES (?, 'FUND1', 'TER', 'ACTIVE', ?, ?);""",
        ("patch_admin_1", json.dumps({"patch_id": "patch_admin_1", "provenance": {"proposer_username": "amc_admin"}}), now),
    )
    conn.execute(
        """INSERT INTO correction_patches (patch_id, entity_id, attribute, status, payload_json, updated_at)
           VALUES (?, 'FUND2', 'NAV', 'PENDING', ?, ?);""",
        ("patch_alice_1", json.dumps({"patch_id": "patch_alice_1", "provenance": {"proposer_username": "alice"}}), now),
    )
    conn.execute(
        "INSERT INTO revoked_tokens (jti, username, revoked_at, expires_at, reason) VALUES (?, ?, ?, ?, 'logout');",
        ("jti_admin_1", "amc_admin", now, now),
    )
    conn.execute(
        "INSERT INTO revoked_tokens (jti, username, revoked_at, expires_at, reason) VALUES (?, ?, ?, ?, 'logout');",
        ("jti_alice_1", "alice", now, now),
    )
    conn.execute(
        "INSERT INTO invitation_tokens (token_hash, username, expires_at, created_by, created_at, used, redemption_attempts) VALUES (?, ?, ?, ?, ?, 0, 0);",
        ("th_alice", "alice", now, "amc_admin", now),
    )
    conn.commit()
    conn.close()

    # Populate review_queue.db
    rconn = sqlite3.connect(str(rq_db_path))
    rconn.execute(
        """CREATE TABLE IF NOT EXISTS review_queue (
            id TEXT PRIMARY KEY,
            response_id TEXT NOT NULL,
            query TEXT NOT NULL,
            user_answer TEXT NOT NULL,
            reason TEXT NOT NULL,
            confidence_score REAL NOT NULL,
            priority INTEGER NOT NULL,
            status TEXT NOT NULL,
            assigned_to TEXT,
            verdict TEXT,
            notes TEXT,
            rejection_reason TEXT,
            rejected_by TEXT,
            rejected_at TEXT,
            resolved_by TEXT,
            resolved_at TEXT,
            created_at TEXT NOT NULL,
            metadata_json TEXT
        );"""
    )
    rconn.execute(
        "INSERT INTO review_queue (id, response_id, query, user_answer, reason, confidence_score, priority, status, assigned_to, created_at, metadata_json) VALUES (?, ?, 'Q1', 'A1', 'confidence_low', 0.3, 4, 'pending', ?, ?, ?);",
        ("rq_admin_1", "resp_admin_1", "amc_admin", now, json.dumps({"escalated_by": "amc_admin"})),
    )
    rconn.execute(
        "INSERT INTO review_queue (id, response_id, query, user_answer, reason, confidence_score, priority, status, assigned_to, created_at, metadata_json) VALUES (?, ?, 'Q2', 'A2', 'confidence_low', 0.3, 4, 'pending', ?, ?, ?);",
        ("rq_alice_1", "resp_alice_1", "alice", now, json.dumps({"escalated_by": "alice"})),
    )
    rconn.commit()
    rconn.close()

    # Populate provenance.db
    pconn = sqlite3.connect(str(prov_db_path))
    pconn.execute("CREATE TABLE IF NOT EXISTS provenance (id INTEGER PRIMARY KEY AUTOINCREMENT, document_hash TEXT);")
    pconn.execute("INSERT INTO provenance (document_hash) VALUES ('abc123');")
    pconn.commit()
    pconn.close()

    return {
        "project_dir": proj,
        "db_path": db_path,
        "rq_db_path": rq_db_path,
        "prov_db_path": prov_db_path,
        "logs_dir": logs_dir,
        "root_logs_dir": root_logs_dir,
        "chat_sessions_dir": chat_sessions_dir,
        "chat_evidence_dir": chat_evidence_dir,
        "cache_dir": cache_dir,
        "repair_dir": repair_dir,
        "rbac_json": rbac_json,
        "users_json": users_json,
    }


def test_full_cleanup_preserves_schemas_and_keeps_only_clean_amc_admin(tmp_path: Path):
    fx = _create_populated_fixture(tmp_path)

    conn_before = sqlite3.connect(str(fx["db_path"]))
    tables_before = clean_data_db.get_all_tables(conn_before)
    cols_before = {t: clean_data_db._get_table_columns(conn_before, t) for t in tables_before}
    conn_before.close()

    ok = clean_data_db.run_complete_cleanup(
        db_path=fx["db_path"],
        project_dir=fx["project_dir"],
        backend_logs_dir=fx["logs_dir"],
        root_logs_dir=fx["root_logs_dir"],
        chat_sessions_dir=fx["chat_sessions_dir"],
        chat_evidence_dir=fx["chat_evidence_dir"],
        cache_dir=fx["cache_dir"],
        review_queue_db_path=fx["rq_db_path"],
        provenance_db_path=fx["prov_db_path"],
        repair_engine_dir=fx["repair_dir"],
        rbac_json_path=fx["rbac_json"],
        users_data_path=fx["users_json"],
        dry_run=False,
        backup=False,
        skip_vacuum=False,
        skip_venv=True,
        force=True,
        skip_running_services=True,
    )
    assert ok is True

    conn = sqlite3.connect(str(fx["db_path"]))
    tables_after = clean_data_db.get_all_tables(conn)
    assert tables_after == tables_before
    for t in tables_after:
        assert clean_data_db._get_table_columns(conn, t) == cols_before[t]

    counts = clean_data_db.get_table_counts(conn, tables_after)
    assert counts["auth_users"] == 1
    assert counts["alembic_version"] == 1
    for tbl, cnt in counts.items():
        if tbl not in ("auth_users", "alembic_version"):
            assert cnt == 0, f"Expected {tbl} to be empty, got {cnt}"

    row = conn.execute(
        "SELECT username, last_login, last_login_ip, tenant_id, status, is_superuser FROM auth_users"
    ).fetchone()
    assert tuple(row) == ("amc_admin", None, None, None, "Active", 1)
    conn.close()

    # Check review_queue.db & provenance.db empty with schema intact
    rconn = sqlite3.connect(str(fx["rq_db_path"]))
    assert rconn.execute("SELECT COUNT(*) FROM review_queue").fetchone()[0] == 0
    assert len(rconn.execute("PRAGMA table_info('review_queue')").fetchall()) == 18
    rconn.close()

    pconn = sqlite3.connect(str(fx["prov_db_path"]))
    assert pconn.execute("SELECT COUNT(*) FROM provenance").fetchone()[0] == 0
    pconn.close()

    # Check logs, caches, and session files cleared
    assert list(fx["chat_sessions_dir"].glob("*.json")) == []
    assert list(fx["chat_evidence_dir"].glob("*.json")) == []
    assert (fx["logs_dir"] / "governance_audit.jsonl").read_text(encoding="utf-8") == ""
    assert not (fx["logs_dir"] / "app.jsonl.1").exists()
    assert (fx["repair_dir"] / "logs" / "repair_engine.log").read_text(encoding="utf-8") == ""


def test_selective_repair_tasks_unlinks_issues_and_preserves_feedback_and_patches(tmp_path: Path):
    fx = _create_populated_fixture(tmp_path)

    ok = clean_data_db.run_complete_cleanup(
        db_path=fx["db_path"],
        project_dir=fx["project_dir"],
        backend_logs_dir=fx["logs_dir"],
        root_logs_dir=fx["root_logs_dir"],
        chat_sessions_dir=fx["chat_sessions_dir"],
        chat_evidence_dir=fx["chat_evidence_dir"],
        cache_dir=fx["cache_dir"],
        review_queue_db_path=fx["rq_db_path"],
        provenance_db_path=fx["prov_db_path"],
        repair_engine_dir=fx["repair_dir"],
        rbac_json_path=fx["rbac_json"],
        users_data_path=fx["users_json"],
        dry_run=False,
        backup=False,
        skip_vacuum=True,
        force=True,
        clear_repair_tasks=True,
        skip_running_services=True,
    )
    assert ok is True

    conn = sqlite3.connect(str(fx["db_path"]))
    assert conn.execute("SELECT COUNT(*) FROM repair_proposals").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM reindex_jobs").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM outbox_events").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM feedback_issues").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM feedback_issues WHERE repair_task_id IS NOT NULL").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM feedback_issues WHERE status = 'in_repair'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM correction_patches").fetchone()[0] == 2
    conn.close()

    rconn = sqlite3.connect(str(fx["rq_db_path"]))
    assert rconn.execute("SELECT COUNT(*) FROM review_queue").fetchone()[0] == 0
    rconn.close()


def test_selective_feedback_issues_and_repair_patches(tmp_path: Path):
    fx = _create_populated_fixture(tmp_path)

    ok = clean_data_db.run_complete_cleanup(
        db_path=fx["db_path"],
        project_dir=fx["project_dir"],
        backend_logs_dir=fx["logs_dir"],
        root_logs_dir=fx["root_logs_dir"],
        chat_sessions_dir=fx["chat_sessions_dir"],
        chat_evidence_dir=fx["chat_evidence_dir"],
        cache_dir=fx["cache_dir"],
        review_queue_db_path=fx["rq_db_path"],
        provenance_db_path=fx["prov_db_path"],
        repair_engine_dir=fx["repair_dir"],
        rbac_json_path=fx["rbac_json"],
        users_data_path=fx["users_json"],
        dry_run=False,
        backup=False,
        skip_vacuum=True,
        force=True,
        clear_feedback_issues=True,
        clear_repair_patches=True,
        skip_running_services=True,
    )
    assert ok is True

    conn = sqlite3.connect(str(fx["db_path"]))
    assert conn.execute("SELECT COUNT(*) FROM feedback_issues").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM feedback_issue_category_counts").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM response_feedback").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM unified_evaluation_records").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM correction_patches").fetchone()[0] == 0
    # Chat sessions & users remain intact in selective mode
    assert conn.execute("SELECT COUNT(*) FROM chat_sessions").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM auth_users").fetchone()[0] == 2
    conn.close()


def test_user_scoped_cleanup_clears_all_amc_admin_data_and_preserves_alice(tmp_path: Path):
    fx = _create_populated_fixture(tmp_path)

    ok = clean_data_db.run_complete_cleanup(
        db_path=fx["db_path"],
        project_dir=fx["project_dir"],
        backend_logs_dir=fx["logs_dir"],
        root_logs_dir=fx["root_logs_dir"],
        chat_sessions_dir=fx["chat_sessions_dir"],
        chat_evidence_dir=fx["chat_evidence_dir"],
        cache_dir=fx["cache_dir"],
        review_queue_db_path=fx["rq_db_path"],
        provenance_db_path=fx["prov_db_path"],
        repair_engine_dir=fx["repair_dir"],
        rbac_json_path=fx["rbac_json"],
        users_data_path=fx["users_json"],
        dry_run=False,
        backup=False,
        skip_vacuum=True,
        force=True,
        user_filter="amc_admin",
        keep_user="amc_admin",
        skip_running_services=True,
    )
    assert ok is True

    conn = sqlite3.connect(str(fx["db_path"]))
    # Both accounts preserved, amc_admin login metadata reset
    assert conn.execute("SELECT COUNT(*) FROM auth_users").fetchone()[0] == 2
    assert conn.execute("SELECT last_login FROM auth_users WHERE username = 'amc_admin'").fetchone()[0] is None

    # All amc_admin records deleted, alice's records retained
    assert conn.execute("SELECT COUNT(*) FROM chat_sessions").fetchone()[0] == 1
    assert conn.execute("SELECT user_id FROM chat_sessions").fetchone()[0] == "alice"
    assert conn.execute("SELECT COUNT(*) FROM query_evidence").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM response_feedback").fetchone()[0] == 1
    assert conn.execute("SELECT actor_id FROM response_feedback").fetchone()[0] == "alice"

    # Exclusive issue deleted, shared issue updated to contributor_count=1 and category F09 only
    issues = conn.execute("SELECT issue_id, contributor_count, status, repair_task_id FROM feedback_issues").fetchall()
    assert len(issues) == 1
    assert issues[0][0] == "iss_shared"
    assert issues[0][1] == 1
    assert issues[0][3] == "task_shared_1"

    cat_rows = conn.execute("SELECT issue_id, category_code, count FROM feedback_issue_category_counts").fetchall()
    assert cat_rows == [("iss_shared", "F09", 1)]

    assert conn.execute("SELECT proposal_id FROM repair_proposals").fetchall() == [("prop_alice_1",)]
    assert conn.execute("SELECT patch_id FROM correction_patches").fetchall() == [("patch_alice_1",)]
    assert conn.execute("SELECT username FROM revoked_tokens").fetchall() == [("alice",)]
    assert conn.execute("SELECT COUNT(*) FROM invitation_tokens").fetchone()[0] == 0
    conn.close()

    rconn = sqlite3.connect(str(fx["rq_db_path"]))
    assert rconn.execute("SELECT id FROM review_queue").fetchall() == [("rq_alice_1",)]
    rconn.close()

    assert not (fx["chat_sessions_dir"] / "sess_admin_1.json").exists()
    assert (fx["chat_sessions_dir"] / "sess_alice_1.json").exists()
    assert not (fx["chat_evidence_dir"] / "chat_evidence_sess_admin_1.json").exists()
    assert (fx["chat_evidence_dir"] / "chat_evidence_sess_alice_1.json").exists()


def test_runtime_state_clear_endpoint_auth_and_memory_flush(monkeypatch, tmp_path: Path):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.api.deps import get_current_user
    from app.api.routes import admin as admin_mod
    from app.core.database import Base
    from app.feedback.feedback_cache import get_feedback_cache
    from app.graph.correction_patch_layer import CorrectionPatch, CorrectionPatchLayer, PatchStatus

    tmp_engine = create_engine(f"sqlite:///{tmp_path / 'ep_test.db'}")
    Base.metadata.create_all(bind=tmp_engine)
    monkeypatch.setattr(admin_mod, "SessionLocal", sessionmaker(bind=tmp_engine, autoflush=False, autocommit=False))

    test_app = FastAPI()
    test_app.include_router(admin_mod.router, prefix="/api")

    # 1. Unauthenticated -> 401
    client_no_auth = TestClient(test_app)
    assert client_no_auth.post("/api/admin/runtime-state/clear").status_code == 401

    # 2. Analyst -> 403
    test_app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        username="analyst_user", role="Analyst", tenant_id=None
    )
    assert TestClient(test_app).post("/api/admin/runtime-state/clear").status_code == 403

    # 3. Admin / Compliance Officer -> 200 and clears in-memory stores
    isolated_layer = CorrectionPatchLayer()
    isolated_layer._mem_store["patch:p_test"] = CorrectionPatch(
        patch_id="p_test",
        entity_id="FUND1",
        attribute="TER",
        canonical_value="1.0",
        corrected_value="0.9",
        confidence=0.95,
        provenance={"proposer_username": "amc_admin"},
        status=PatchStatus.PENDING,
    ).to_dict()
    monkeypatch.setattr(isolated_layer, "_db_delete", lambda patch_id=None: None)
    monkeypatch.setattr("app.graph.correction_patch_layer.get_correction_patch_layer", lambda: isolated_layer)

    fb_cache = get_feedback_cache()
    fb_cache.set(None, "test query", {"has_existing_issue": True}, issue_id="iss_1")
    assert fb_cache.get(None, "test query") is not None

    test_app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        username="amc_admin", role="Compliance & Regulatory Officer", tenant_id=None
    )
    try:
        res = TestClient(test_app).post("/api/admin/runtime-state/clear", json={})
        assert res.status_code == 200
        body = res.json()
        assert body["status"] == "cleared"
        assert "correction_patch_layer" in body["cleared_layers"]
        assert "feedback_status_cache" in body["cleared_layers"]
        assert isolated_layer._mem_store == {}
        assert fb_cache.get(None, "test query") is None
    finally:
        tmp_engine.dispose()


@pytest.mark.asyncio
async def test_repair_engine_clear_patches_endpoint():
    from amc_repair import server as repair_server
    from amc_repair.auth import RepairUser, require_promoter

    engine = repair_server.get_repair_engine()
    await engine.patch_layer.clear_all()
    await engine.add_correction(
        entity_id="INF001",
        attribute="ter",
        canonical_value="1.2",
        corrected_value="0.9",
        provenance={"proposer_username": "amc_admin"},
        patch_id="patch_unit_1",
    )
    assert len(await engine.patch_layer.get_all_pending()) == 1

    # Override promoter auth dependency for isolated test
    repair_server.app.dependency_overrides[require_promoter] = lambda: RepairUser(
        username="amc_admin", roles=["admin"]
    )
    try:
        client = TestClient(repair_server.app)
        res = client.post("/api/patches/clear", json={})
        assert res.status_code == 200
        data = res.json()
        assert data["status"] == "cleared"
        assert data["patches_cleared"] >= 1
        assert await engine.patch_layer.get_all_pending() == []
    finally:
        repair_server.app.dependency_overrides.pop(require_promoter, None)
