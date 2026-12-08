"""Regression tests verifying production-hardening root-cause fixes across Phases 1-4."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import pytest
from fastapi.testclient import TestClient

from app.auth.security import hash_password, issue_session_token
from app.config import get_settings
from app.core.database import SessionLocal
from app.graph.correction_patch_layer import CorrectionPatch, PatchStatus, get_correction_patch_layer
from app.schemas.auth_users_table import AuthUser
from app.schemas.repair_proposals import RepairProposal
from app.schemas.response_feedback_table import ResponseFeedback
from app.services.governance_scheduler import GovernanceBatchScheduler
from app.services.repair_proposal_service import RepairProposalService
from app.validation.feedback_validator import FeedbackValidator
from app.validation.metrics import get_validation_metrics


@pytest.fixture
def client():
    from app.main import app
    return TestClient(app)


def _ensure_user_token(username: str, role: str) -> tuple[str, dict[str, str]]:
    db = SessionLocal()
    try:
        u = db.query(AuthUser).filter(AuthUser.username == username).first()
        if not u:
            u = AuthUser(
                username=username,
                password_hash=hash_password("TestPass123!"),
                display_name=username,
                email=f"{username}@amc.local",
                role=role,
                department="QA",
                status="Active",
                tenant_id="tenant_qa",
            )
            db.add(u)
        else:
            u.role = role
            u.status = "Active"
        db.commit()
    finally:
        db.close()

    token, _ = issue_session_token(username, get_settings().auth_secret_key, 300)
    return username, {"Authorization": f"Bearer {token}"}


def test_actor_id_spoofing_blocked_and_four_eyes_enforced(client):
    """Submitting feedback with forged actor_id still attributes patch to JWT user and blocks self-approval."""
    patch_layer = get_correction_patch_layer()
    patch_layer._mem_store.clear()

    uname, headers = _ensure_user_token("qa_spoof_approver", "compliance_officer")
    resp = client.post(
        "/api/feedback",
        headers=headers,
        json={
            "response_id": f"resp_qa_spoof_{uuid.uuid4().hex[:8]}",
            "interaction_id": "int_qa_1",
            "session_id": f"sess_qa_{uuid.uuid4().hex[:8]}",
            "turn_number": 1,
            "query_text": "What is TER of SBI Bluechip Fund?",
            "actor_id": "innocent_bystander",
            "selected_categories": ["F08"],
            "feedback_text": "For SBI Bluechip Fund, TER should be 1.15% instead of 1.40%",
        },
    )
    assert resp.status_code == 201
    fb_id = resp.json()["feedback_id"]

    patches = [
        p for p in patch_layer.get_all_patches()
        if isinstance(p.provenance, dict) and p.provenance.get("feedback_id") == fb_id
    ]
    assert len(patches) == 1
    patch = patches[0]
    assert patch.provenance["proposer_username"] == uname
    assert patch.provenance["actor_id"] == uname
    assert patch.provenance["feedback_validation_status"] == "PENDING_VALIDATION"

    get_validation_metrics().reset()
    approve_resp = client.post(
        f"/api/governance/approve/{patch.patch_id}",
        headers=headers,
        json={"comment": "attempt self approve"},
    )
    assert approve_resp.status_code == 403
    assert get_validation_metrics().snapshot()["four_eyes_violation_total"] == 1

    batch_resp = client.post(
        "/api/governance/batch-approve",
        headers=headers,
        json={"patch_ids": [patch.patch_id], "action": "approve"},
    )
    assert batch_resp.status_code == 200
    assert batch_resp.json()["four_eyes_violations_count"] == 1
    assert get_validation_metrics().snapshot()["four_eyes_violation_total"] == 2


def test_get_feedback_idor_scoped_for_non_admin_and_viewer(client):
    """Non-admin/compliance roles can only read their own feedback records via GET /api/feedback."""
    _, h_sub = _ensure_user_token("qa_idor_sub", "reviewer")
    _, h_view = _ensure_user_token("qa_idor_viewer", "viewer")
    _, h_adm = _ensure_user_token("qa_idor_admin", "admin")

    rid = f"resp_qa_idor_{uuid.uuid4().hex[:8]}"
    post_r = client.post(
        "/api/feedback",
        headers=h_sub,
        json={
            "response_id": rid,
            "interaction_id": "int_idor",
            "session_id": f"sess_idor_{uuid.uuid4().hex[:6]}",
            "turn_number": 1,
            "query_text": "Secret reviewer query?",
            "selected_categories": ["F08"],
            "feedback_text": "Private reviewer note",
        },
    )
    assert post_r.status_code == 201

    viewer_read = client.get(f"/api/feedback?response_id={rid}", headers=h_view)
    assert viewer_read.status_code == 200
    assert viewer_read.json() == []

    owner_read = client.get(f"/api/feedback?response_id={rid}", headers=h_sub)
    assert owner_read.status_code == 200
    assert len(owner_read.json()) == 1

    admin_read = client.get(f"/api/feedback?response_id={rid}", headers=h_adm)
    assert admin_read.status_code == 200
    assert len(admin_read.json()) == 1


def test_metrics_reset_requires_admin_and_prometheus_exports_validation_counters(client):
    """POST /api/metrics/reset rejects unauth/viewer; /api/metrics/prometheus exports validation metrics."""
    assert client.post("/api/metrics/reset").status_code == 401
    _, h_view = _ensure_user_token("qa_metrics_view", "viewer")
    assert client.post("/api/metrics/reset", headers=h_view).status_code == 403

    _, h_adm = _ensure_user_token("qa_metrics_adm", "admin")
    assert client.post("/api/metrics/reset", headers=h_adm).status_code == 200

    vm = get_validation_metrics()
    vm.reset()
    vm.record_confidence_audit(reliable=False, reasons=["synthetic_claim"])
    vm.record_auto_approval_blocked(["confidence_unreliable"])
    vm.record_four_eyes_violation()

    prom = client.get("/api/metrics/prometheus")
    assert prom.status_code == 200
    body = prom.text
    assert 'amc_confidence_audit_total{reliable="false"} 1' in body
    assert 'amc_confidence_unreliable_total{reason="synthetic_claim"} 1' in body
    assert 'amc_auto_approval_blocked_total{reason="confidence_unreliable"} 1' in body
    assert "amc_four_eyes_violation_total 1" in body
    assert prom.headers.get("cache-control") == "no-store"


def test_non_dict_provenance_does_not_crash_manual_approve(client):
    """Manual approve safely ignores malformed non-dict provenance without crashing."""
    patch_layer = get_correction_patch_layer()
    patch_layer._mem_store.clear()
    created = patch_layer.add_correction(
        entity_id="INF846K01DP5",
        attribute="TER",
        canonical_value="0.79%",
        corrected_value="0.82%",
        confidence=0.90,
        provenance={},
    )
    patch = patch_layer.get_patch_by_id(created["patch_id"])
    patch.provenance = ["legacy-list-provenance"]  # type: ignore[assignment]

    _, h_adm = _ensure_user_token("qa_nondict_adm", "admin")
    resp = client.post(f"/api/governance/approve/{patch.patch_id}", headers=h_adm, json={"comment": "ok"})
    assert resp.status_code == 200
    assert resp.json()["status"] == "approved"


def test_repair_proposal_uses_override_confidence():
    """RepairProposalService honors capped override_confidence instead of raw adjudication_confidence."""
    svc = RepairProposalService()
    mock_db = MagicMock()
    mock_db.query.return_value.filter.return_value.first.return_value = None
    record = SimpleNamespace(
        response_id="resp_cap_1",
        repair=True,
        repair_target="vector",
        adjudication_confidence=1.0,
        dissatisfaction_evidence_json={"structured_claim": {"entity_id": "INF1", "attribute": "TER", "asserted_value": "0.8"}},
    )
    prop = svc.create_proposal_from_record(record, mock_db, is_approved=False, override_confidence=0.85)
    assert prop.confidence == 0.85


@pytest.mark.asyncio
async def test_governance_scheduler_blocks_unlinked_or_unvalidated_proposals(monkeypatch):
    """GovernanceBatchScheduler refuses auto-approval without linked validated & audited patches."""
    prop = RepairProposal(
        proposal_id="prop_sched_1",
        unified_record_ref="resp_sched_1",
        proposal_type="graph",
        entity_id="INF846K01DP5",
        attribute="TER",
        corrected_value="0.81",
        mutation_cypher="MATCH (n {isin:'INF846K01DP5'}) SET n.ter = '0.81'",
        confidence=0.995,
        status="pending",
    )
    mock_db = MagicMock()
    mock_db.query.return_value.filter.return_value.order_by.return_value.all.return_value = [prop]

    scheduler = GovernanceBatchScheduler()
    assert scheduler.confidence_threshold >= 0.98

    patch_layer = get_correction_patch_layer()
    patch_layer._mem_store.clear()

    with (
        patch("app.services.governance_scheduler.SessionLocal", return_value=mock_db),
        patch.object(scheduler, "_run_regression_test", new=AsyncMock(return_value=0.01)),
    ):
        res = await scheduler.run_weekly_batch()

    assert res["auto_approved"] == 0
    assert res["manual_review"] == 1
    assert prop.status == "pending"


@pytest.mark.asyncio
async def test_feedback_validator_stage4_penalizes_numeric_contradiction_above_070():
    """High semantic similarity FAISS chunks must still be penalized when numbers contradict."""
    validator = FeedbackValidator()
    mock_vstore = MagicMock()
    mock_vstore.search = AsyncMock(
        return_value=[{"score": 0.88, "text": "HDFC Top 100 Fund has expense ratio 0.79% as of 2026."}]
    )
    record = SimpleNamespace(
        response_id="resp_stage4_num",
        feedback_ref=None,
        dissatisfaction_evidence_json={
            "correction_claims": [
                {"entity_name": "HDFC Top 100 Fund", "attribute": "TER", "asserted_value": "9.5%"}
            ]
        },
    )
    with patch("app.vector.client.get_vector_store", return_value=mock_vstore):
        ctx = {
            "valid_claims": [{"entity_name": "HDFC Top 100 Fund", "attribute": "TER", "asserted_value": "9.5%"}],
            "feedback_text": "HDFC Top 100 Fund TER is 9.5%",
            "query_text": "TER of HDFC Top 100 Fund",
            "categories": ["F08"],
        }
        res = await validator._cross_reference_canonical(record, None, ctx=ctx)

    assert res.alignment_score < 0.70
    assert res.reason == "Low canonical alignment"


def test_rate_limit_middleware_honors_x_forwarded_for_on_loopback(client):
    """Proxied requests over loopback with X-Forwarded-For are rate-limited instead of exempted."""
    from app.api.middleware import get_ip_rate_limiter
    limiter = get_ip_rate_limiter()
    spoof_ip = f"203.0.113.{uuid.uuid4().int % 200 + 10}"
    with limiter._lock:
        limiter._requests[spoof_ip] = [__import__("time").time()] * 1000
    r = client.get("/api/feedback/telemetry", headers={"X-Forwarded-For": spoof_ip})
    assert r.status_code == 429


def test_cleanup_qa_users():
    """Clean up temporary QA users created in data.db by this module."""
    db = SessionLocal()
    try:
        db.query(AuthUser).filter(AuthUser.username.like("qa_%")).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()
