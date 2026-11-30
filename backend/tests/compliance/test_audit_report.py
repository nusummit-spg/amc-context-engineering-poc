# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
# 
# Author: NuSummit Developers
#
# ===========================================================================

"""
test_audit_report.py
====================
Tests GET /api/compliance/audit-report, metrics, and RBAC via AsyncClient.
"""
import pytest
from unittest.mock import AsyncMock, MagicMock
from httpx import ASGITransport, AsyncClient
from app.main import create_app


@pytest.fixture
def app_instance():
    from app.api import deps
    container = deps.init_container()
    mock_g = MagicMock()
    mock_g.run = AsyncMock(return_value=[])
    mock_g.ping = AsyncMock(return_value=True)
    container.graph = mock_g
    if hasattr(container, "rules_engine") and container.rules_engine:
        container.rules_engine.graph = mock_g
    if hasattr(container, "violation_detector") and container.violation_detector:
        container.violation_detector.graph = mock_g
    return create_app()


def _audit_auth_headers() -> dict:
    from app.config import get_settings
    from app.auth.security import issue_session_token
    from app.core.database import SessionLocal
    from app.schemas.auth_users_table import AuthUser

    with SessionLocal() as db:
        if not db.query(AuthUser).filter(AuthUser.username == "comp_audit_reader").first():
            db.add(AuthUser(username="comp_audit_reader", password_hash="", display_name="Reader", email="comp_audit@amc.com", role="compliance_officer", status="Active"))
            db.commit()
    token, _ = issue_session_token("comp_audit_reader", get_settings().auth_secret_key, 60)
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_get_agent_metrics_api(app_instance):
    headers = _audit_auth_headers()
    async with AsyncClient(
        transport=ASGITransport(app=app_instance),
        base_url="http://test"
    ) as client:
        response = await client.get("/api/compliance/agents/metrics?region=SEBI", headers=headers)
        assert response.status_code == 200
        data = response.json()
        assert "agents" in data
        assert "overall_latency_ms" in data
        assert "PortfolioAgent" in data["agents"]
        assert "GovernanceAgent" in data["agents"]


@pytest.mark.asyncio
async def test_get_audit_report_api(app_instance):
    headers = _audit_auth_headers()
    async with AsyncClient(
        transport=ASGITransport(app=app_instance),
        base_url="http://test"
    ) as client:
        response = await client.get(
            "/api/compliance/audit-report",
            params={"start_date": "2026-01-01", "end_date": "2026-12-31", "region": "SEBI"},
            headers=headers,
        )
        assert response.status_code == 200
        data = response.json()
        assert "period" in data
        assert "total_violations" in data
        assert "remediation_rate" in data
        assert "generated_at" in data


@pytest.mark.asyncio
async def test_scorecard_latency_header(app_instance):
    headers = _audit_auth_headers()
    async with AsyncClient(
        transport=ASGITransport(app=app_instance),
        base_url="http://test"
    ) as client:
        response = await client.get("/api/compliance/scorecard?region=SEBI", headers=headers)
        assert response.status_code == 200
        assert "x-process-time" in response.headers
        assert response.json()["overall_compliance_score"] >= 0.0


@pytest.mark.asyncio
async def test_resolve_violation_rbac(app_instance):
    from app.config import get_settings
    from app.auth.security import issue_session_token
    from app.core.database import SessionLocal
    from app.schemas.auth_users_table import AuthUser

    settings = get_settings()
    with SessionLocal() as db:
        for uname, urole in [("comp_viewer_test", "viewer"), ("comp_resolver_test", "resolver")]:
            if not db.query(AuthUser).filter(AuthUser.username == uname).first():
                db.add(AuthUser(
                    username=uname,
                    password_hash="",
                    display_name=uname,
                    email=f"{uname}@amc.com",
                    role=urole,
                    status="Active",
                ))
        db.commit()

    viewer_token, _ = issue_session_token("comp_viewer_test", settings.auth_secret_key, 60)
    resolver_token, _ = issue_session_token("comp_resolver_test", settings.auth_secret_key, 60)

    async with AsyncClient(
        transport=ASGITransport(app=app_instance),
        base_url="http://test"
    ) as client:
        # Unauthenticated rejected with 401
        res_unauth = await client.post(
            "/api/compliance/violations/V_TEST_001/resolve",
            json={"resolution_action": "Fixed portfolio weight to 12%"},
        )
        assert res_unauth.status_code == 401

        # Viewer role cannot resolve (403)
        res_viewer = await client.post(
            "/api/compliance/violations/V_TEST_001/resolve",
            json={"resolution_action": "Fixed portfolio weight to 12%"},
            headers={"Authorization": f"Bearer {viewer_token}"},
        )
        assert res_viewer.status_code == 403

        # Resolver role can resolve (200)
        res_resolver = await client.post(
            "/api/compliance/violations/V_TEST_001/resolve",
            json={"resolution_action": "Fixed portfolio weight to 12%"},
            headers={"Authorization": f"Bearer {resolver_token}"},
        )
        assert res_resolver.status_code == 200
        assert res_resolver.json()["status"] == "remediated"

