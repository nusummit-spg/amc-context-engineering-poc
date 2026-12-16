"""Tests for Feedback Triage issue detail enrichment and User Profile Management."""

import uuid
from fastapi.testclient import TestClient
import pytest

from app.auth.security import hash_password, issue_session_token
from app.config import get_settings
from app.core.database import SessionLocal
from app.core.rate_limiter import get_auth_rate_limiter
from app.main import app
from app.schemas.auth_users_table import AuthUser
from app.schemas.feedback_issue_category_counts_table import FeedbackIssueCategoryCount
from app.schemas.feedback_issues_table import FeedbackIssue, IssueStatus
from app.schemas.invitation_token import InvitationToken
from app.schemas.response_feedback_table import ResponseFeedback


@pytest.fixture
def client():
    return TestClient(app)


def _create_temp_user(username: str, role: str = "compliance_officer", tenant_id: str = "default", password: str = "StrongPassword123!") -> str:
    with SessionLocal() as db:
        db.query(InvitationToken).filter(InvitationToken.username == username).delete()
        db.query(AuthUser).filter(AuthUser.username == username).delete()
        db.add(
            AuthUser(
                username=username,
                password_hash=hash_password(password),
                display_name=f"Display {username}",
                email=f"{username}@amc.com",
                role=role,
                department="Compliance",
                status="Active",
                tenant_id=tenant_id,
            )
        )
        db.commit()
    token, _ = issue_session_token(username, get_settings().auth_secret_key, 60)
    return token


def _delete_temp_user(username: str) -> None:
    with SessionLocal() as db:
        db.query(InvitationToken).filter(InvitationToken.username == username).delete()
        db.query(AuthUser).filter(AuthUser.username == username).delete()
        db.commit()


def test_feedback_issue_details_include_submitted_text_and_categories(client):
    suffix = uuid.uuid4().hex[:8]
    admin_name = f"triage_admin_{suffix}"
    token = _create_temp_user(admin_name, role="admin", tenant_id="tenant_triage")
    headers = {"Authorization": f"Bearer {token}"}
    issue_id = f"iss_triage_{suffix}"

    try:
        with SessionLocal() as db:
            db.add(
                FeedbackIssue(
                    issue_id=issue_id,
                    canonical_query_text="What is the TER limit for equity schemes?",
                    query_hash=f"hash_{suffix}",
                    status=IssueStatus.REPORTED.value,
                    contributor_count=3,
                    primary_entities=["TER", "Equity Scheme"],
                    taxonomy_paths=["sebi_regulation/expense_ratio"],
                    tenant_id="tenant_triage",
                )
            )
            # 1. Submission with both categories and feedback text
            db.add(
                ResponseFeedback(
                    feedback_id=f"fb_1_{suffix}",
                    response_id=f"resp_1_{suffix}",
                    interaction_id=f"int_1_{suffix}",
                    session_id=f"sess_1_{suffix}",
                    turn_number=1,
                    query_text="What is the TER limit for equity schemes?",
                    actor_id="alice_reviewer",
                    actor_role="Fund Manager / Portfolio Manager",
                    selected_categories=["F08", "F04"],
                    categories=["F08", "F04"],
                    feedback_text="TER cap stated as 2.50% instead of 2.25%.",
                    issue_id=issue_id,
                    match_type="exact",
                )
            )
            # 2. Category-only submission (no written comment)
            db.add(
                ResponseFeedback(
                    feedback_id=f"fb_2_{suffix}",
                    response_id=f"resp_2_{suffix}",
                    interaction_id=f"int_2_{suffix}",
                    session_id=f"sess_2_{suffix}",
                    turn_number=1,
                    query_text="What is the TER limit for equity schemes?",
                    actor_id="bob_reviewer",
                    actor_role="Compliance & Regulatory Officer",
                    selected_categories=["F08"],
                    categories=["F08"],
                    feedback_text=None,
                    issue_id=issue_id,
                    match_type="semantic",
                )
            )
            # 3. Comment-only submission (no categories selected)
            db.add(
                ResponseFeedback(
                    feedback_id=f"fb_3_{suffix}",
                    response_id=f"resp_3_{suffix}",
                    interaction_id=f"int_3_{suffix}",
                    session_id=f"sess_3_{suffix}",
                    turn_number=2,
                    query_text="What is the TER limit for equity schemes?",
                    actor_id="charlie_analyst",
                    actor_role="ESG & Sustainability Analyst",
                    selected_categories=[],
                    categories=[],
                    feedback_text="Please include slab-wise AUM breakdown.",
                    issue_id=issue_id,
                    match_type="semantic",
                )
            )
            db.commit()

        res = client.get(f"/api/feedback/issues/{issue_id}", headers=headers)
        assert res.status_code == 200
        body = res.json()

        assert body["issue_id"] == issue_id
        assert body["linked_feedback_count"] == 3

        breakdown = {item["code"]: item for item in body["category_breakdown"]}
        assert breakdown["F08"]["count"] == 2
        assert "Wrong Numbers" in breakdown["F08"]["label"]
        assert breakdown["F04"]["count"] == 1

        entries = {e["feedback_id"]: e for e in body["feedback_entries"]}
        assert entries[f"fb_1_{suffix}"]["feedback_text"] == "TER cap stated as 2.50% instead of 2.25%."
        assert entries[f"fb_1_{suffix}"]["selected_categories"] == ["F08", "F04"]
        assert entries[f"fb_1_{suffix}"]["selected_category_details"][0]["label"]

        assert entries[f"fb_2_{suffix}"]["feedback_text"] is None
        assert entries[f"fb_2_{suffix}"]["selected_categories"] == ["F08"]

        assert entries[f"fb_3_{suffix}"]["feedback_text"] == "Please include slab-wise AUM breakdown."
        assert entries[f"fb_3_{suffix}"]["selected_categories"] == []
    finally:
        with SessionLocal() as db:
            db.query(FeedbackIssueCategoryCount).filter(FeedbackIssueCategoryCount.issue_id == issue_id).delete()
            db.query(ResponseFeedback).filter(ResponseFeedback.issue_id == issue_id).delete()
            db.query(FeedbackIssue).filter(FeedbackIssue.issue_id == issue_id).delete()
            db.commit()
        _delete_temp_user(admin_name)


def test_password_reset_for_another_user_clears_lockout_and_allows_login(client):
    suffix = uuid.uuid4().hex[:6]
    admin_name = f"pw_admin_{suffix}"
    target_name = f"pw_user_{suffix}"
    wildcard_twin = f"pwXuser_{suffix}"  # ensures '_' in target_name is never a SQL wildcard

    admin_token = _create_temp_user(admin_name, role="compliance_officer", tenant_id="default")
    _create_temp_user(target_name, role="analyst", tenant_id="default", password="OldPassword12345!")
    _create_temp_user(wildcard_twin, role="analyst", tenant_id="default", password="TwinPassword12345!")

    headers = {"Authorization": f"Bearer {admin_token}"}
    try:
        # Simulate multiple failed login attempts to trigger lockout on target_name
        for _ in range(5):
            r = client.post("/api/auth/login", json={"username": target_name, "password": "WrongPassword999!"})
            assert r.status_code == 401
        locked = client.post("/api/auth/login", json={"username": target_name, "password": "OldPassword12345!"})
        assert locked.status_code == 429

        # Admin resets password for target_name (case-insensitive check too)
        new_pw = "BrandNewStrongPass2026!"
        reset_res = client.post(
            f"/api/admin/users/{target_name.upper()}/password",
            json={"new_password": new_pw},
            headers=headers,
        )
        assert reset_res.status_code == 200
        assert reset_res.json()["username"] == target_name

        # Target user can log in immediately with new password (no 401, no stale 429)
        login_res = client.post("/api/auth/login", json={"username": target_name, "password": new_pw})
        assert login_res.status_code == 200
        assert login_res.json()["user"]["username"] == target_name

        # Wildcard twin's password must NOT have been changed
        twin_login = client.post("/api/auth/login", json={"username": wildcard_twin, "password": "TwinPassword12345!"})
        assert twin_login.status_code == 200

        # Self-protection on PATCH and case-insensitive DELETE
        self_deact = client.patch(
            f"/api/admin/users/{admin_name}",
            json={"status": "Inactive"},
            headers=headers,
        )
        assert self_deact.status_code == 400

        self_del = client.delete(f"/api/admin/users/{admin_name.upper()}", headers=headers)
        assert self_del.status_code == 400
    finally:
        _delete_temp_user(admin_name)
        _delete_temp_user(target_name)
        _delete_temp_user(wildcard_twin)
