"""Regression tests for root-cause fixes across admin, compliance, aggregation, and scripts."""
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from app.auth.security import issue_session_token
from app.config import get_settings
from app.core.database import SessionLocal
from app.main import create_app
from app.models.scheme_aggregation import AMCAggregationResponse
from app.retrieval.fast_path_interceptor import FastPathInterceptor
from app.schemas.auth_users_table import AuthUser


def _ensure_user_and_token(username: str, role: str) -> dict:
    with SessionLocal() as db:
        u = db.query(AuthUser).filter(AuthUser.username == username).first()
        if not u:
            u = AuthUser(
                username=username,
                password_hash="",
                display_name=username,
                email=f"{username}@amc.com",
                role=role,
                status="Active",
            )
            db.add(u)
        else:
            u.role = role
            u.status = "Active"
        db.commit()
    token, _ = issue_session_token(username, get_settings().auth_secret_key, 60)
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def client():
    from app.api import deps
    container = deps.init_container()
    old_graph = container.graph
    old_re_graph = getattr(getattr(container, "rules_engine", None), "graph", None)
    old_vd_graph = getattr(getattr(container, "violation_detector", None), "graph", None)

    mock_g = MagicMock()
    mock_g.run = AsyncMock(return_value=[])
    mock_g.ping = AsyncMock(return_value=True)
    mock_g.close = AsyncMock()
    container.graph = mock_g
    if getattr(container, "rules_engine", None):
        container.rules_engine.graph = mock_g
    if getattr(container, "violation_detector", None):
        container.violation_detector.graph = mock_g
    try:
        yield TestClient(create_app())
    finally:
        container.graph = old_graph
        if getattr(container, "rules_engine", None):
            container.rules_engine.graph = old_re_graph
        if getattr(container, "violation_detector", None):
            container.violation_detector.graph = old_vd_graph


def test_intent_cache_admin_endpoints(client):
    co_headers = _ensure_user_and_token("amc_admin", "Compliance & Regulatory Officer")
    analyst_headers = _ensure_user_and_token("rootfix_analyst", "analyst")

    # Analyst rejected
    assert client.get("/api/admin/intent-cache/stats", headers=analyst_headers).status_code == 403

    # Compliance officer / amc_admin gets complete UI-compatible stats
    res = client.get("/api/admin/intent-cache/stats", headers=co_headers)
    assert res.status_code == 200
    body = res.json()
    for key in ("cache", "savings", "domains", "thresholds", "ttls_seconds"):
        assert key in body

    inv = client.post(
        "/api/admin/intent-cache/invalidate-domain",
        json={"domain": "sebi_regulation"},
        headers=co_headers,
    )
    assert inv.status_code == 200
    assert inv.json()["status"] == "invalidated"

    clr = client.post("/api/admin/intent-cache/clear", headers=co_headers)
    assert clr.status_code == 200
    assert clr.json()["status"] == "cleared"


def test_admin_user_lifecycle_as_compliance_officer(client):
    co_headers = _ensure_user_and_token("amc_admin", "Compliance & Regulatory Officer")
    uname = "rootfix_temp_user"

    # Cleanup pre-existing
    with SessionLocal() as db:
        db.query(AuthUser).filter(AuthUser.username == uname).delete()
        db.commit()

    create_res = client.post(
        "/api/admin/users",
        json={
            "username": uname,
            "display_name": "Root Fix Temp",
            "email": "rootfix@amc.com",
            "role": "analyst",
            "department": "Research",
        },
        headers=co_headers,
    )
    assert create_res.status_code == 201
    assert create_res.json()["invitation_token"]

    list_res = client.get("/api/admin/users", headers=co_headers)
    assert list_res.status_code == 200
    assert isinstance(list_res.json(), list)
    assert any(u["username"] == uname for u in list_res.json())

    del_res = client.delete(f"/api/admin/users/{uname}", headers=co_headers)
    assert del_res.status_code == 204


def test_admin_upload_and_proposed_edges_four_eyes(client, tmp_path):
    co_headers = _ensure_user_and_token("amc_admin", "Compliance & Regulatory Officer")

    # Multipart upload
    up_res = client.post(
        "/api/admin/ingestion/upload",
        files={"file": ("sample_circular.txt", b"SEBI circular test payload", "text/plain")},
        data={"doc_type": "circular", "department": "IMD"},
        headers=co_headers,
    )
    assert up_res.status_code == 200
    assert up_res.json()["status"] == "accepted"
    assert up_res.json()["filename"] == "sample_circular.txt"

    # Proposed edges real lifecycle + four-eyes check
    from app.engine import regulatory_lifecycle_enricher as enricher
    mgr = enricher.SupersessionManager(edges_log=tmp_path / "edges.jsonl")
    old_mgr = enricher._manager
    enricher._manager = mgr
    try:
        self_edge = mgr.propose_supersession("h1", "h2", "Old Doc", "New Doc", confidence=0.9, proposed_by="amc_admin")
        assert self_edge.proposed_by == "amc_admin"

        other_edge = mgr.propose_supersession("h3", "h4", "Old Doc 2", "New Doc 2", confidence=0.95, proposed_by="other_officer")
        assert other_edge.proposed_by == "other_officer"

        listed = client.get("/api/admin/ingestion/proposed-edges", headers=co_headers)
        assert listed.status_code == 200
        assert listed.json()["count"] == 2

        # Self-approval blocked by four-eyes (403)
        self_conf = client.post(f"/api/admin/ingestion/edges/{self_edge.edge_id}/confirm", headers=co_headers)
        assert self_conf.status_code == 403

        # Other proposer's edge succeeds (200)
        ok_conf = client.post(f"/api/admin/ingestion/edges/{other_edge.edge_id}/confirm", headers=co_headers)
        assert ok_conf.status_code == 200
        assert ok_conf.json()["status"] == "confirmed"

        # Nonexistent edge returns 404
        miss_conf = client.post("/api/admin/ingestion/edges/missing_id/confirm", headers=co_headers)
        assert miss_conf.status_code == 404
    finally:
        enricher._manager = old_mgr


def test_compliance_status_all_and_jwt_resolve(client):
    co_headers = _ensure_user_and_token("amc_admin", "Compliance & Regulatory Officer")
    viewer_headers = _ensure_user_and_token("rootfix_viewer", "viewer")

    # GET /api/compliance/violations enforces JWT (rejects unauthenticated & X-User-Role-only)
    assert client.get("/api/compliance/violations?region=SEBI&status=all").status_code == 401
    assert client.get(
        "/api/compliance/violations?region=SEBI&status=all",
        headers={"X-User-Role": "admin"},
    ).status_code == 401

    res_all = client.get("/api/compliance/violations?region=SEBI&status=all", headers=co_headers)
    assert res_all.status_code == 200
    assert isinstance(res_all.json(), list)

    res_bad = client.get("/api/compliance/violations?region=SEBI&status=not_a_status", headers=co_headers)
    assert res_bad.status_code == 422

    # Spoofed X-User-Role without JWT is rejected (401)
    res_spoof = client.post(
        "/api/compliance/violations/V_20260819_001/resolve",
        json={"resolution_action": "Test resolution"},
        headers={"X-User-Role": "admin"},
    )
    assert res_spoof.status_code == 401

    # Viewer JWT rejected (403)
    res_viewer = client.post(
        "/api/compliance/violations/V_20260819_001/resolve",
        json={"resolution_action": "Test resolution"},
        headers=viewer_headers,
    )
    assert res_viewer.status_code == 403

    # Verified compliance officer JWT succeeds (200)
    res_ok = client.post(
        "/api/compliance/violations/V_20260819_001/resolve",
        json={"resolution_action": "Verified rebalance executed."},
        headers=co_headers,
    )
    assert res_ok.status_code == 200


def test_files_download_requires_jwt_and_serves_pdf(client):
    co_headers = _ensure_user_and_token("amc_admin", "Compliance & Regulatory Officer")

    assert client.get("/api/files/Borrowing%20by%20Mutual%20Funds.pdf").status_code == 401
    assert client.get(
        "/api/files/Borrowing%20by%20Mutual%20Funds.pdf",
        headers={"X-User-Role": "admin"},
    ).status_code == 401

    res = client.get("/api/files/Borrowing%20by%20Mutual%20Funds.pdf", headers=co_headers)
    assert res.status_code == 200
    assert "application/pdf" in res.headers.get("content-type", "")
    assert res.content.startswith(b"%PDF")


def test_x_user_role_header_disabled_across_routes(client):
    viewer_headers = _ensure_user_and_token("rootfix_viewer", "viewer")

    for method, url, kwargs in [
        ("GET", "/api/feedback/telemetry", {}),
        ("GET", "/api/feedback/pending-notice?query=SEBI%20borrowing", {}),
        ("GET", "/api/feedback/status?query=SEBI%20borrowing", {}),
        ("GET", "/api/feedback/issues", {}),
        ("GET", "/api/review-queue/stats", {}),
        ("GET", "/api/compliance/violations?region=SEBI", {}),
    ]:
        res = client.request(method, url, headers={"X-User-Role": "admin"}, **kwargs)
        assert res.status_code == 401, f"Expected 401 for {method} {url} with X-User-Role only, got {res.status_code}"

    # Authenticated viewer cannot escalate privileges by sending X-User-Role: admin
    spoof_viewer = {**viewer_headers, "X-User-Role": "admin"}
    assert client.get("/api/feedback/issues", headers=spoof_viewer).status_code == 403
    assert client.get("/api/review-queue/stats", headers=spoof_viewer).status_code == 403
    assert client.post(
        "/api/feedback",
        json={
            "response_id": "resp_spoof_test",
            "interaction_id": "int_spoof_test",
            "session_id": "sess_spoof_test",
            "turn_number": 1,
            "query_text": "test",
            "selected_categories": ["F01"],
            "feedback_text": "viewer trying to escalate",
        },
        headers=spoof_viewer,
    ).status_code == 403


def test_aaum_policy_blocked_message_not_silent_zero():
    interceptor = FastPathInterceptor()
    resp = AMCAggregationResponse(
        query="Top AMCs by AUM",
        generated_at="2026-11-27T00:00:00Z",
        data_period="January - March 2026",
        amc_rankings=[],
        total_unique_amcs=0,
        interpretation_guide="Blocked",
        policy_blocked=True,
        error_code="METRIC_POLICY_BLOCKED",
        error_message="METRIC_POLICY_BLOCKED: AAUM aggregation (RANK) requires data steward approval.",
    )
    rendered = interceptor._format_amc_aggregation_answer(resp)
    assert "METRIC_POLICY_BLOCKED" in rendered
    assert "Data Steward" in rendered
    assert "Showing 0 of" not in rendered


@pytest.mark.asyncio
async def test_repair_engine_service_auth_and_a03_separation():
    import httpx
    from amc_repair.server import app as repair_app
    from app.services.repair_integration import RepairEngineIntegration
    from app.services.repair_service_auth import build_repair_service_headers

    transport = httpx.ASGITransport(app=repair_app)
    integration = RepairEngineIntegration(repair_service_url="http://repair-test")

    # Unauthenticated POST /api/patches is rejected with 401
    async with httpx.AsyncClient(transport=transport, base_url="http://repair-test") as raw_client:
        unauth_res = await raw_client.post(
            "/api/patches",
            json={
                "entity_id": "HDFC Top 100",
                "attribute": "TER",
                "canonical_value": "1.2",
                "corrected_value": "1.5",
                "confidence": 0.9,
            },
        )
        assert unauth_res.status_code == 401

        # Authenticated service headers succeed for patch create + read
        created = await integration._create_patch_via_api(
            client=raw_client,
            claim={
                "entity_id": "HDFC Top 100",
                "attribute": "TER",
                "rejected_value": "1.2",
                "asserted_value": "1.5",
                "confidence": 0.9,
            },
            response_id="resp_repair_auth_test",
            approved=True,
        )
        assert created is not None
        assert created["status"] == "created"
        assert "patch_id" in created

        read_headers = build_repair_service_headers(["patch_read"])
        pending_res = await raw_client.get("/api/patches/pending", headers=read_headers)
        assert pending_res.status_code == 200

        entities_res = await raw_client.get(
            "/api/patches/for-entities",
            params={"entity_ids": "HDFC Top 100"},
            headers=read_headers,
        )
        assert entities_res.status_code == 200

        # A03 least-privilege separation: read/create service token cannot approve or run promotion batch (403)
        approve_attempt = await raw_client.post(
            f"/api/patches/{created['patch_id']}/approve",
            headers=build_repair_service_headers(["patch_read", "patch_create"]),
        )
        assert approve_attempt.status_code == 403

        batch_attempt = await raw_client.post(
            "/api/governance/run-batch",
            json={},
            headers=build_repair_service_headers(["patch_read", "patch_create"]),
        )
        assert batch_attempt.status_code == 403


def test_clear_intent_cache_admin_only_and_user_scoped(client, tmp_path, monkeypatch):
    """POST /api/admin/intent-cache/clear is admin-only and invalidates only the caller's entries."""
    import numpy as np
    from app.engine import hyde, intent_cache, text_to_cypher
    from app.retrieval.cache import get_semantic_cache

    admin1_headers = _ensure_user_and_token("cache_admin_one", "admin")
    admin2_headers = _ensure_user_and_token("cache_admin_two", "Compliance & Regulatory Officer")
    fm_headers = _ensure_user_and_token("cache_fund_mgr", "Fund Manager / Portfolio Manager")
    analyst_headers = _ensure_user_and_token("cache_analyst", "analyst")

    # Isolate IntentAwareCache to temp disk so repo logs are untouched
    isolated_icache = intent_cache.IntentAwareCache(
        shadow_mode=False,
        disk_path=str(tmp_path / "intent_cache_store.json"),
    )
    monkeypatch.setattr(intent_cache, "_cache_instance", isolated_icache)

    sem_cache = get_semantic_cache()
    sem_cache.clear()
    hyde.clear_hyde_cache()
    text_to_cypher.clear_cypher_cache()

    vec = np.ones((1, 384), dtype=np.float32)

    # Seed entries for admin_one, admin_two, and analyst
    for uname in ("cache_admin_one", "cache_admin_two", "cache_analyst"):
        sem_cache.store(
            f"What is the TER of HDFC Flexi Cap for {uname}?",
            {"answer": f"Answer for {uname}", "confidence": "high"},
            embedder=lambda _q: vec,
            user_id=uname,
        )
        isolated_icache.store(
            query_vec=vec,
            query_type="v2_dual_regime_taxonomy",
            domain_intent="fund_performance",
            query_text=f"SEBI circular check {uname}",
            answer=f"ICache answer {uname}",
            provenance=[],
            confidence_label="high",
            confidence_reason="test",
            total_tokens=100,
            user_id=uname,
        )
        hyde_key = hyde._get_cache_key(f"hyde query {uname}", user_id=uname)
        hyde._HYDE_CACHE[hyde_key] = (f"doc {uname}", 1e12)
        cypher_key = text_to_cypher._get_cypher_cache_key(
            f"cypher query {uname}", set(), user_id=uname
        )
        text_to_cypher._CYPHER_CACHE[cypher_key] = f"MATCH (n) RETURN '{uname}'"

    # Non-admin users are rejected with 403 and must not clear any cache
    for non_admin_hdrs in (fm_headers, analyst_headers):
        res_forbidden = client.post("/api/admin/intent-cache/clear", headers=non_admin_hdrs)
        assert res_forbidden.status_code == 403

    assert sem_cache.lookup("What is the TER of HDFC Flexi Cap for cache_admin_one?", embedder=lambda _q: vec, user_id="cache_admin_one") is not None

    # Admin one clears intent cache -> only cache_admin_one is cleared
    res = client.post("/api/admin/intent-cache/clear", headers=admin1_headers)
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "cleared"
    assert body["scope"] == "user"
    assert body["user"] == "cache_admin_one"
    assert body["entries_cleared"] >= 4

    # cache_admin_one entries are gone
    assert sem_cache.lookup("What is the TER of HDFC Flexi Cap for cache_admin_one?", embedder=lambda _q: vec, user_id="cache_admin_one") is None
    assert isolated_icache.fingerprint_probe("SEBI circular check cache_admin_one", user_id="cache_admin_one") is None
    assert hyde._get_cache_key("hyde query cache_admin_one", user_id="cache_admin_one") not in hyde._HYDE_CACHE
    assert text_to_cypher._get_cypher_cache_key("cypher query cache_admin_one", set(), user_id="cache_admin_one") not in text_to_cypher._CYPHER_CACHE

    # Other admin (cache_admin_two) and non-admin (cache_analyst) entries remain intact
    for survivor in ("cache_admin_two", "cache_analyst"):
        assert sem_cache.lookup(f"What is the TER of HDFC Flexi Cap for {survivor}?", embedder=lambda _q: vec, user_id=survivor) is not None
        assert isolated_icache.fingerprint_probe(f"SEBI circular check {survivor}", user_id=survivor) is not None
        assert hyde._get_cache_key(f"hyde query {survivor}", user_id=survivor) in hyde._HYDE_CACHE
        assert text_to_cypher._get_cypher_cache_key(f"cypher query {survivor}", set(), user_id=survivor) in text_to_cypher._CYPHER_CACHE

    # Clean up test entries
    sem_cache.clear()
    hyde.clear_hyde_cache()
    text_to_cypher.clear_cypher_cache()
    # Keep admin2_headers referenced to verify it stays valid
    assert admin2_headers["Authorization"].startswith("Bearer ")
