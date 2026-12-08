# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
#
# Phase 4 Configuration Enforcement & Four-Eyes Auto-Approval Tests
# ===========================================================================

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.api.routes.governance import (
    apply_auto_approval_to_patch,
    approve_correction,
    get_pending_corrections,
    is_auto_approve_eligible,
)
from app.config import Settings, get_settings
from app.graph.correction_patch_layer import PatchStatus, get_correction_patch_layer
from app.services.repair_integration import RepairEngineIntegration, trigger_repair_on_feedback
from app.validation import get_validation_metrics


@pytest.fixture(autouse=True)
def reset_state():
    get_correction_patch_layer().clear_all()
    get_validation_metrics().reset()
    yield
    get_correction_patch_layer().clear_all()
    get_validation_metrics().reset()


def _make_record(
    *,
    response_id: str = "resp_p4_01",
    adjudication_confidence: float = 0.99,
    evidence: dict | None = None,
):
    return SimpleNamespace(
        response_id=response_id,
        feedback_ref=None,
        repair=True,
        lifecycle_status="open",
        root_cause="knowledge",
        adjudication_verdict="valid",
        adjudication_confidence=adjudication_confidence,
        dissatisfaction_evidence_json=evidence or {},
    )


# ---------------------------------------------------------------------------
# Unit: apply_auto_approval_to_patch (Task 4.1)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_apply_auto_approval_blocks_self_approval_when_proposer_equals_actor(monkeypatch, caplog):
    monkeypatch.setenv("AMC_VERIFIED_SERVING_MODE", "off")
    patch_layer = get_correction_patch_layer()
    p = patch_layer.add_correction(
        entity_id="INF846K01DP5",
        attribute="TER",
        canonical_value="0.79%",
        corrected_value="0.82%",
        confidence=0.99,
        provenance={
            "proposer_username": "alice_analyst",
            "proposer_id": "alice_analyst",
            "feedback_validation_status": "VALIDATED",
        },
        approved=False,
    )
    stored = patch_layer.get_patch_by_id(p["patch_id"])

    with caplog.at_level(logging.WARNING), patch(
        "app.api.routes.governance._sync_promote_to_microservice", new=AsyncMock()
    ) as mock_promote:
        outcome = await apply_auto_approval_to_patch(
            patch_layer,
            stored,
            actor="alice_analyst",
            repair_service_url="",
        )

    assert outcome == {"approved": False, "activated": False, "reason": "four_eyes_policy_violation"}
    after = patch_layer.get_patch_by_id(p["patch_id"])
    assert after.status == PatchStatus.PENDING
    assert after.approved is False
    mock_promote.assert_not_awaited()
    assert "FOUR_EYES_AUTO_APPROVAL_BLOCKED" in caplog.text
    snap = get_validation_metrics().snapshot()
    assert snap["four_eyes_violation_total"] == 1
    assert snap["auto_approval_blocked_reasons"]["four_eyes_policy_violation"] == 1


@pytest.mark.asyncio
async def test_apply_auto_approval_allows_validated_with_independent_proposer(monkeypatch):
    monkeypatch.setenv("AMC_VERIFIED_SERVING_MODE", "off")
    patch_layer = get_correction_patch_layer()
    p = patch_layer.add_correction(
        entity_id="INF846K01DP5",
        attribute="TER",
        canonical_value="0.79%",
        corrected_value="0.82%",
        confidence=0.99,
        provenance={
            "proposer_username": "alice_analyst",
            "feedback_validation_status": "VALIDATED",
        },
        approved=False,
    )
    stored = patch_layer.get_patch_by_id(p["patch_id"])

    outcome = await apply_auto_approval_to_patch(
        patch_layer,
        stored,
        actor="hands_free_auto_repair",
        repair_service_url="",
    )
    assert outcome["approved"] is True
    assert outcome["activated"] is True
    after = patch_layer.get_patch_by_id(p["patch_id"])
    assert after.status == PatchStatus.ACTIVE
    assert after.approved is True


@pytest.mark.asyncio
@pytest.mark.parametrize("status_val", [None, "FAILED", "REQUIRES_HUMAN_REVIEW"])
async def test_apply_auto_approval_blocks_missing_or_non_validated_status(
    monkeypatch, status_val, caplog
):
    monkeypatch.setenv("AMC_VERIFIED_SERVING_MODE", "off")
    patch_layer = get_correction_patch_layer()
    prov = {"proposer_username": "alice_analyst"}
    if status_val is not None:
        prov["feedback_validation_status"] = status_val

    p = patch_layer.add_correction(
        entity_id="INF846K01DP5",
        attribute="TER",
        canonical_value="0.79%",
        corrected_value="0.82%",
        confidence=0.99,
        provenance=prov,
        approved=False,
    )
    stored = patch_layer.get_patch_by_id(p["patch_id"])

    with caplog.at_level(logging.WARNING), patch.object(
        patch_layer, "stage_patch", new=AsyncMock()
    ) as mock_stage, patch.object(
        patch_layer, "activate_patch", new=AsyncMock()
    ) as mock_activate:
        outcome = await apply_auto_approval_to_patch(
            patch_layer,
            stored,
            actor="hands_free_auto_repair",
            repair_service_url="",
        )

    assert outcome == {"approved": False, "activated": False, "reason": "missing_independent_validation"}
    after = patch_layer.get_patch_by_id(p["patch_id"])
    assert after.status == PatchStatus.PENDING
    assert after.approved is False
    mock_stage.assert_not_awaited()
    mock_activate.assert_not_awaited()
    assert "AUTO_APPROVAL_BLOCKED" in caplog.text


@pytest.mark.asyncio
async def test_apply_auto_approval_unknown_proposer_logs_and_checks_validation_status(monkeypatch, caplog):
    monkeypatch.setenv("AMC_VERIFIED_SERVING_MODE", "off")
    patch_layer = get_correction_patch_layer()

    # Unknown proposer without VALIDATED -> warning + counter + blocked
    p_unval = patch_layer.add_correction(
        entity_id="INF846K01DP5",
        attribute="TER",
        canonical_value="0.79%",
        corrected_value="0.82%",
        confidence=0.99,
        provenance={},
        approved=False,
    )
    with caplog.at_level(logging.WARNING):
        res_unval = await apply_auto_approval_to_patch(
            patch_layer,
            patch_layer.get_patch_by_id(p_unval["patch_id"]),
            actor="hands_free_auto_repair",
            repair_service_url="",
        )
    assert res_unval == {"approved": False, "activated": False, "reason": "missing_independent_validation"}
    assert "FOUR_EYES_PROPOSER_UNKNOWN" in caplog.text
    assert get_validation_metrics().snapshot()["four_eyes_proposer_unknown_total"] == 1

    # Unknown proposer WITH VALIDATED -> warning + counter + proceeds
    p_val = patch_layer.add_correction(
        entity_id="INF846K01DP5",
        attribute="exit_load",
        canonical_value="1.00%",
        corrected_value="1.02%",
        confidence=0.99,
        provenance={"feedback_validation_status": "VALIDATED"},
        approved=False,
    )
    res_val = await apply_auto_approval_to_patch(
        patch_layer,
        patch_layer.get_patch_by_id(p_val["patch_id"]),
        actor="hands_free_auto_repair",
        repair_service_url="",
    )
    assert res_val["approved"] is True
    assert get_validation_metrics().snapshot()["four_eyes_proposer_unknown_total"] == 2


@pytest.mark.asyncio
async def test_apply_auto_approval_blocks_when_validator_identity_equals_proposer(monkeypatch):
    monkeypatch.setenv("AMC_VERIFIED_SERVING_MODE", "off")
    patch_layer = get_correction_patch_layer()
    p = patch_layer.add_correction(
        entity_id="INF846K01DP5",
        attribute="TER",
        canonical_value="0.79%",
        corrected_value="0.82%",
        confidence=0.99,
        provenance={
            "proposer_username": "bob_reviewer",
            "feedback_validated_by": "bob_reviewer",
            "feedback_validation_status": "VALIDATED",
        },
        approved=False,
    )
    outcome = await apply_auto_approval_to_patch(
        patch_layer,
        patch_layer.get_patch_by_id(p["patch_id"]),
        actor="hands_free_auto_repair",
        repair_service_url="",
    )
    assert outcome == {"approved": False, "activated": False, "reason": "four_eyes_policy_violation"}
    assert patch_layer.get_patch_by_id(p["patch_id"]).status == PatchStatus.PENDING


@pytest.mark.asyncio
async def test_apply_auto_approval_four_eyes_off_preserves_prior_behavior(monkeypatch):
    monkeypatch.setenv("AMC_VERIFIED_SERVING_MODE", "off")
    patch_layer = get_correction_patch_layer()
    p = patch_layer.add_correction(
        entity_id="INF846K01DP5",
        attribute="TER",
        canonical_value="0.79%",
        corrected_value="0.82%",
        confidence=0.99,
        provenance={"proposer_username": "alice_analyst"},
        approved=False,
    )
    off_settings = Settings(repair_auto_approve_enabled=False, repair_require_four_eyes=False)
    with patch("app.config.get_settings", return_value=off_settings):
        outcome = await apply_auto_approval_to_patch(
            patch_layer,
            patch_layer.get_patch_by_id(p["patch_id"]),
            actor="alice_analyst",
            repair_service_url="",
        )
    assert outcome["approved"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_prov", [None, "not_a_dict"])
async def test_apply_auto_approval_malformed_provenance_fails_closed(monkeypatch, bad_prov):
    monkeypatch.setenv("AMC_VERIFIED_SERVING_MODE", "off")
    patch_layer = get_correction_patch_layer()
    p = patch_layer.add_correction(
        entity_id="INF846K01DP5",
        attribute="TER",
        canonical_value="0.79%",
        corrected_value="0.82%",
        confidence=0.99,
        provenance={},
        approved=False,
    )
    stored = patch_layer.get_patch_by_id(p["patch_id"])
    stored.provenance = bad_prov
    outcome = await apply_auto_approval_to_patch(
        patch_layer,
        stored,
        actor="hands_free_auto_repair",
        repair_service_url="",
    )
    assert outcome == {"approved": False, "activated": False, "reason": "missing_independent_validation"}
    assert patch_layer.get_patch_by_id(p["patch_id"]).status == PatchStatus.PENDING


# ---------------------------------------------------------------------------
# Unit: caller handling in repair_integration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_repair_integration_handles_blocked_auto_approval_without_retry_or_error(monkeypatch, caplog):
    monkeypatch.setenv("AMC_VERIFIED_SERVING_MODE", "off")
    patch_layer = get_correction_patch_layer()
    integration = RepairEngineIntegration(repair_service_url="http://127.0.0.1:9")

    rec = _make_record(
        response_id="resp_p4_caller",
        adjudication_confidence=0.99,
        evidence={
            "feedback_validation_status": "VALIDATED",
            "correction_claims": [
                {
                    "entity_id": "INF846K01DP5",
                    "entity_name": "Axis Bluechip Fund",
                    "attribute": "TER",
                    "rejected_value": "0.79%",
                    "asserted_value": "0.82%",
                    "confidence": 0.99,
                    "confidence_method": "nli_model",
                    "source": "structured_claim",
                }
            ],
        },
    )

    consistent_cross_ref = AsyncMock(
        return_value={"is_consistent": True, "canonical_value": "0.79%", "alignment_score": 0.96, "discrepancy_details": None}
    )
    blocked_mock = AsyncMock(
        return_value={"approved": False, "activated": False, "reason": "four_eyes_policy_violation"}
    )
    with caplog.at_level(logging.INFO), patch.object(
        integration, "_create_patch_via_api", new=AsyncMock(return_value=None)
    ), patch(
        "app.validation.ground_truth_validator.cross_reference_canonical_graph", new=consistent_cross_ref
    ), patch(
        "app.api.routes.governance.apply_auto_approval_to_patch", new=blocked_mock
    ):
        res = await integration.trigger_repair_engine(rec, db=None)

    blocked_mock.assert_awaited_once()
    assert res["success"] is True
    assert res["errors"] == []
    assert not res.get("auto_approved")
    assert not res.get("auto_activated")
    assert res["auto_approval_blocked_reasons"][res["patches_created"][0]] == ["four_eyes_policy_violation"]
    stored = patch_layer.get_patch_by_id(res["patches_created"][0])
    assert stored.status == PatchStatus.PENDING
    assert "four_eyes_policy_violation" in caplog.text


# ---------------------------------------------------------------------------
# Unit: Config Validation (Task 4.2)
# ---------------------------------------------------------------------------


def test_config_validation_rules_and_defaults():
    # Default Settings() constructs cleanly with 0.98 threshold
    default_s = Settings()
    assert default_s.repair_confidence_threshold == 0.98

    # Human approval off while auto-approve on
    with pytest.raises(ValueError, match="repair_require_human_approval must be True when auto-approval is enabled"):
        Settings(repair_auto_approve_enabled=True, repair_require_human_approval=False)

    # Four-eyes off while auto-approve on
    with pytest.raises(ValueError, match="repair_require_four_eyes must be True when auto-approval is enabled"):
        Settings(repair_auto_approve_enabled=True, repair_require_four_eyes=False)

    # Threshold boundary 0.979 vs 0.98
    with pytest.raises(ValueError, match="repair_confidence_threshold must be >= 0.98 for auto-approval"):
        Settings(repair_auto_approve_enabled=True, repair_confidence_threshold=0.979)

    ok_s = Settings(repair_auto_approve_enabled=True, repair_confidence_threshold=0.98)
    assert ok_s.repair_confidence_threshold == 0.98

    # All three violations listed in a single ValueError
    with pytest.raises(ValueError) as exc_info:
        Settings(
            repair_auto_approve_enabled=True,
            repair_require_human_approval=False,
            repair_require_four_eyes=False,
            repair_confidence_threshold=0.90,
        )
    msg = str(exc_info.value)
    assert "repair_require_human_approval must be True" in msg
    assert "repair_require_four_eyes must be True" in msg
    assert "repair_confidence_threshold must be >= 0.98" in msg

    # Auto-approve off -> no errors regardless of other values
    off_s = Settings(
        repair_auto_approve_enabled=False,
        repair_require_human_approval=False,
        repair_require_four_eyes=False,
        repair_confidence_threshold=0.50,
    )
    assert off_s.repair_auto_approve_enabled is False


def test_effective_eligibility_threshold_is_098_under_defaults():
    prov = {
        "feedback_validation_status": "VALIDATED",
        "confidence_audit": {"confidence_reliable": True},
    }
    elig_at_98, _, reasons_at_98 = is_auto_approve_eligible(0.98, "1.20%", "1.22%", provenance=prov)
    assert elig_at_98 is False
    assert any("0.980" in r for r in reasons_at_98["rejection_reasons"])

    elig_above_98, _, _ = is_auto_approve_eligible(0.981, "1.20%", "1.22%", provenance=prov)
    assert elig_above_98 is True


# ---------------------------------------------------------------------------
# Regression & Integration Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_manual_approve_four_eyes_unchanged():
    patch_layer = get_correction_patch_layer()
    p = patch_layer.add_correction(
        entity_id="INF846K01DP5",
        attribute="TER",
        canonical_value="0.79%",
        corrected_value="0.82%",
        confidence=0.90,
        provenance={"proposer_username": "user_a", "proposer_id": "user_a"},
        approved=False,
    )

    same_user = SimpleNamespace(username="user_a", role="admin", user_id="user_a", tenant_id="default")
    with pytest.raises(HTTPException) as exc_info:
        await approve_correction(patch_id=p["patch_id"], current_user=same_user)
    assert exc_info.value.status_code == 403

    other_user = SimpleNamespace(username="user_b", role="compliance_officer", user_id="user_b", tenant_id="default")
    res = await approve_correction(patch_id=p["patch_id"], current_user=other_user)
    assert res["status"] == "approved"


@pytest.mark.asyncio
async def test_integration_user_feedback_blocked_in_review_queue_then_approved_when_validated(monkeypatch):
    monkeypatch.setenv("AMC_VERIFIED_SERVING_MODE", "off")
    patch_layer = get_correction_patch_layer()
    integration = RepairEngineIntegration(repair_service_url="http://127.0.0.1:9")

    # 1. Ambiguous/unvalidated feedback by user_a -> blocked, stays PENDING in review queue
    rec_unval = _make_record(
        response_id="resp_p4_int_1",
        adjudication_confidence=0.99,
        evidence={
            "feedback_text": "Axis Bluechip Fund TER seems to be around 0.82%",
            "correction_claims": [
                {
                    "entity_id": "INF846K01DP5",
                    "entity_name": "Axis Bluechip Fund",
                    "attribute": "TER",
                    "rejected_value": "0.79%",
                    "asserted_value": "0.82%",
                    "confidence": 0.99,
                    "confidence_method": "nli_model",
                }
            ],
        },
    )
    mock_neo4j = MagicMock()
    mock_neo4j.run = AsyncMock(
        return_value=[{"props": {"entity_id": "INF846K01DP5", "ter": "0.79%"}, "labels": ["Scheme"]}]
    )
    mock_vstore = MagicMock()
    mock_vstore.search = AsyncMock(return_value=[{"text": "Axis Bluechip Fund TER is 0.82%", "score": 0.95}])

    with patch("app.services.repair_integration.get_repair_integration", return_value=integration), patch.object(
        integration, "_create_patch_via_api", new=AsyncMock(return_value=None)
    ), patch("app.validation.ground_truth_validator.get_neo4j_client", return_value=mock_neo4j), patch(
        "app.vector.client.get_vector_store", return_value=mock_vstore
    ):
        res_unval = await trigger_repair_on_feedback(rec_unval, db=None)

    assert res_unval["auto_approval_blocked"] is True
    assert not res_unval.get("auto_approved")
    admin_user = SimpleNamespace(username="admin_q", role="admin", user_id="admin_q", tenant_id="default")
    pending = await get_pending_corrections(current_user=admin_user)
    assert any(x.patch_id == res_unval["patches_created"][0] and x.auto_approve_eligible is False for x in pending)

    # 2. Clean validated feedback -> VALIDATED + reliable audit + > 0.98 -> auto-approved
    patch_layer.clear_all()
    rec_val = _make_record(
        response_id="resp_p4_int_2",
        adjudication_confidence=0.99,
        evidence={
            "feedback_text": "Axis Bluechip Fund TER is 0.82%, not 0.79%.",
            "correction_claims": [
                {
                    "entity_id": "INF846K01DP5",
                    "entity_name": "Axis Bluechip Fund",
                    "attribute": "TER",
                    "rejected_value": "0.79%",
                    "asserted_value": "0.82%",
                    "confidence": 0.99,
                    "confidence_method": "nli_model",
                }
            ],
        },
    )
    with patch("app.services.repair_integration.get_repair_integration", return_value=integration), patch.object(
        integration, "_create_patch_via_api", new=AsyncMock(return_value=None)
    ), patch("app.validation.ground_truth_validator.get_neo4j_client", return_value=mock_neo4j), patch(
        "app.vector.client.get_vector_store", return_value=mock_vstore
    ):
        res_val = await trigger_repair_on_feedback(rec_val, db=None)

    assert res_val["auto_approved"] == res_val["patches_created"]
    stored_val = patch_layer.get_patch_by_id(res_val["patches_created"][0])
    assert stored_val.status == PatchStatus.ACTIVE
