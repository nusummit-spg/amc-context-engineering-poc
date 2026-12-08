# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
#
# Phase 1 Safeguards Against Unvalidated Auto-Approval Tests
# ===========================================================================

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.api.routes.governance import (
    GovernanceBatchIn,
    get_pending_corrections,
    is_auto_approve_eligible,
    run_governance_batch,
)
from app.graph.correction_patch_layer import PatchStatus, get_correction_patch_layer
from app.services.repair_integration import (
    RepairEngineIntegration,
    trigger_repair_on_feedback,
)
from app.validation.feedback_validator import validate_feedback_correctness
from app.validation.ground_truth_validator import (
    compute_value_similarity,
    cross_reference_canonical_graph,
)


@pytest.fixture(autouse=True)
def clean_patch_layer():
    patch_layer = get_correction_patch_layer()
    patch_layer.clear_all()
    yield
    patch_layer.clear_all()


def _admin_user():
    return SimpleNamespace(
        username="admin_reviewer",
        role="admin",
        user_id="admin_reviewer",
        tenant_id="default",
    )


def _make_record(
    *,
    response_id: str = "resp_p1_01",
    repair: bool = True,
    root_cause: str = "knowledge",
    adjudication_verdict: str = "valid",
    adjudication_confidence: float = 0.97,
    evidence: dict | None = None,
):
    return SimpleNamespace(
        response_id=response_id,
        feedback_ref=None,
        repair=repair,
        lifecycle_status="open",
        root_cause=root_cause,
        adjudication_verdict=adjudication_verdict,
        adjudication_confidence=adjudication_confidence,
        dissatisfaction_evidence_json=evidence or {},
    )


# ---------------------------------------------------------------------------
# Unit Tests: FeedbackValidator
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_validator_rejects_incorrect_or_empty_feedback():
    empty_rec = _make_record(evidence={"feedback_text": "   "})
    res_empty = await validate_feedback_correctness(empty_rec, db=None)
    assert res_empty["is_valid"] is False
    assert res_empty["rejection_reason"] == "empty_feedback"

    invalid_rc = _make_record(root_cause="feedback_invalid", evidence={"feedback_text": "Anything"})
    res_rc = await validate_feedback_correctness(invalid_rc, db=None)
    assert res_rc["is_valid"] is False
    assert "feedback_marked_invalid" in res_rc["rejection_reason"]

    noop_rec = _make_record(
        evidence={
            "feedback_text": "TER is 0.80% not 0.80%",
            "correction_claims": [
                {
                    "entity_id": "INF846K01DP5",
                    "entity_name": "Axis Bluechip Fund",
                    "attribute": "TER",
                    "rejected_value": "0.80%",
                    "asserted_value": "0.80%",
                    "confidence": 0.97,
                }
            ],
        }
    )
    res_noop = await validate_feedback_correctness(noop_rec, db=None)
    assert res_noop["is_valid"] is False
    assert res_noop["rejection_reason"] == "asserted_value_equals_rejected_value"


@pytest.mark.asyncio
async def test_validator_routes_ambiguous_feedback_to_human_review():
    ambiguous_rec = _make_record(
        evidence={
            "feedback_text": "HDFC Equity Fund expense ratio seems to be around 1.20%",
            "correction_claims": [
                {
                    "entity_id": "HDFC_EQUITY",
                    "entity_name": "HDFC Equity Fund",
                    "attribute": "TER",
                    "asserted_value": "1.20%",
                    "confidence": 0.90,
                }
            ],
        }
    )
    mock_neo4j = MagicMock()
    mock_neo4j.run = AsyncMock(
        return_value=[{"props": {"entity_id": "HDFC_EQUITY", "ter": "1.18%"}, "labels": ["Scheme"]}]
    )
    mock_vstore = MagicMock()
    mock_vstore.search = AsyncMock(
        return_value=[{"text": "HDFC Equity Fund TER is 1.20%", "score": 0.90}]
    )
    with patch("app.validation.ground_truth_validator.get_neo4j_client", return_value=mock_neo4j), patch(
        "app.vector.client.get_vector_store", return_value=mock_vstore
    ):
        res = await validate_feedback_correctness(ambiguous_rec, db=None)
    assert res["is_valid"] is True
    assert res["requires_human_review"] is True
    assert res["review_reason"]


@pytest.mark.asyncio
async def test_validator_passes_consistent_structured_feedback():
    valid_rec = _make_record(
        evidence={
            "feedback_text": "Axis Bluechip Fund TER is 0.82%, not 0.79%.",
            "correction_claims": [
                {
                    "entity_id": "INF846K01DP5",
                    "entity_name": "Axis Bluechip Fund",
                    "attribute": "TER",
                    "rejected_value": "0.79%",
                    "asserted_value": "0.82%",
                    "confidence": 0.97,
                    "source": "structured_claim",
                }
            ],
        }
    )
    mock_neo4j = MagicMock()
    mock_neo4j.run = AsyncMock(
        return_value=[{"props": {"entity_id": "INF846K01DP5", "ter": "0.79%"}, "labels": ["Scheme"]}]
    )
    mock_vstore = MagicMock()
    mock_vstore.search = AsyncMock(
        return_value=[{"text": "Axis Bluechip Fund TER is 0.82%", "score": 0.92}]
    )
    with patch("app.validation.ground_truth_validator.get_neo4j_client", return_value=mock_neo4j), patch(
        "app.vector.client.get_vector_store", return_value=mock_vstore
    ):
        res = await validate_feedback_correctness(valid_rec, db=None)
    assert res["is_valid"] is True
    assert res["requires_human_review"] is False
    assert res["rejection_reason"] is None
    assert res["feedback_validation_status"] == "VALIDATED"


# ---------------------------------------------------------------------------
# Unit Tests: is_auto_approve_eligible
# ---------------------------------------------------------------------------


def test_eligibility_check_rejects_failed_review_and_missing_validation():
    eligible, risk, details = is_auto_approve_eligible(0.98, "1.20%", "1.22%")
    assert eligible is False
    assert risk == "LOW"
    assert "feedback_validation_missing" in details["rejection_reasons"]

    eligible_empty, _, details_empty = is_auto_approve_eligible(
        0.98, "1.20%", "1.22%", provenance={}
    )
    assert eligible_empty is False
    assert "feedback_validation_missing" in details_empty["rejection_reasons"]

    eligible_fail, _, details_fail = is_auto_approve_eligible(
        0.98,
        "1.20%",
        "1.22%",
        provenance={"feedback_validation_status": "FAILED"},
    )
    assert eligible_fail is False
    assert "feedback_validation_failed" in details_fail["rejection_reasons"]

    eligible_rev, _, details_rev = is_auto_approve_eligible(
        0.98,
        "1.20%",
        "1.22%",
        provenance={"feedback_validation_status": "REQUIRES_HUMAN_REVIEW"},
    )
    assert eligible_rev is False
    assert "feedback_requires_human_review" in details_rev["rejection_reasons"]

    eligible_ok, risk_ok, details_ok = is_auto_approve_eligible(
        0.99,
        "1.20%",
        "1.22%",
        provenance={
            "feedback_validation_status": "VALIDATED",
            "confidence_audit": {"confidence_reliable": True},
        },
    )
    assert eligible_ok is True
    assert risk_ok == "LOW"
    assert details_ok["rejection_reasons"] == []


@pytest.mark.asyncio
async def test_governance_batch_blocks_missing_or_unvalidated_patches():
    patch_layer = get_correction_patch_layer()
    p_missing = patch_layer.add_correction(
        entity_id="HDFC_TOP_100",
        attribute="TER",
        canonical_value="1.20%",
        corrected_value="1.22%",
        confidence=0.98,
        provenance={"entity_name": "HDFC Top 100"},
        approved=False,
    )
    p_review = patch_layer.add_correction(
        entity_id="SBI_BLUECHIP",
        attribute="TER",
        canonical_value="1.00%",
        corrected_value="1.02%",
        confidence=0.98,
        provenance={"feedback_validation_status": "REQUIRES_HUMAN_REVIEW"},
        approved=False,
    )

    result = await run_governance_batch(
        current_user=_admin_user(),
        payload=GovernanceBatchIn(auto_approve_threshold=0.95, max_risk_level="LOW", dry_run=False),
        db=MagicMock(),
    )
    assert p_missing["patch_id"] not in result["approved_patches"]
    assert p_review["patch_id"] not in result["approved_patches"]
    assert patch_layer.get_patch_by_id(p_missing["patch_id"]).approved is False
    assert patch_layer.get_patch_by_id(p_review["patch_id"]).approved is False

    proposals = await get_pending_corrections(current_user=_admin_user())
    by_id = {p.patch_id: p for p in proposals}
    assert by_id[p_missing["patch_id"]].auto_approve_eligible is False
    assert by_id[p_review["patch_id"]].auto_approve_eligible is False


# ---------------------------------------------------------------------------
# Unit Tests: Ground Truth Validator
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ground_truth_validator_handles_match_mismatch_and_missing_entity():
    assert compute_value_similarity("0.79%", "0.82%") >= 0.85
    assert compute_value_similarity("₹25,000 crore", "₹50,000 crore") < 0.85

    mock_client = MagicMock()
    mock_client.run = AsyncMock(return_value=[])
    with patch("app.validation.ground_truth_validator.get_neo4j_client", return_value=mock_client):
        res_missing = await cross_reference_canonical_graph("UNKNOWN_FUND", "AUM", "50000")
    assert res_missing["is_consistent"] is False
    assert res_missing["alignment_score"] == 0.0
    assert "not found" in res_missing["discrepancy_details"].lower()

    mock_client.run = AsyncMock(
        return_value=[{"props": {"entity_id": "INF846K01DP5", "ter": "0.79%"}}]
    )
    with patch("app.validation.ground_truth_validator.get_neo4j_client", return_value=mock_client):
        res_match = await cross_reference_canonical_graph("INF846K01DP5", "TER", "0.82%")
    assert res_match["is_consistent"] is True
    assert res_match["canonical_value"] == "0.79%"
    assert res_match["alignment_score"] >= 0.85


# ---------------------------------------------------------------------------
# Integration Tests & Regression Scenarios (1-4)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_integration_consistent_feedback_passes_all_gates_and_auto_approves(monkeypatch):
    monkeypatch.setenv("AMC_VERIFIED_SERVING_MODE", "off")
    patch_layer = get_correction_patch_layer()
    integration = RepairEngineIntegration(repair_service_url="http://127.0.0.1:9")

    record = _make_record(
        response_id="resp_valid_01",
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
                    "source": "structured_claim",
                }
            ],
        },
    )

    mock_neo4j = MagicMock()
    mock_neo4j.run = AsyncMock(
        return_value=[{"props": {"entity_id": "INF846K01DP5", "ter": "0.79%"}, "labels": ["Scheme"]}]
    )
    mock_vstore = MagicMock()
    mock_vstore.search = AsyncMock(
        return_value=[{"text": "Axis Bluechip Fund TER is 0.82%", "score": 0.92}]
    )
    with patch("app.services.repair_integration.get_repair_integration", return_value=integration), patch.object(
        integration, "_create_patch_via_api", new=AsyncMock(return_value=None)
    ), patch("app.validation.ground_truth_validator.get_neo4j_client", return_value=mock_neo4j), patch(
        "app.vector.client.get_vector_store", return_value=mock_vstore
    ):
        res = await trigger_repair_on_feedback(record, db=None)

    assert res["success"] is True
    assert len(res["patches_created"]) == 1
    patch_obj = patch_layer.get_patch_by_id(res["patches_created"][0])
    assert patch_obj is not None
    assert patch_obj.provenance["feedback_validation_status"] == "VALIDATED"
    assert patch_obj.status == PatchStatus.ACTIVE
    assert res["auto_approved"] == [patch_obj.patch_id]


@pytest.mark.asyncio
async def test_regression_scenario_1_incorrect_aum_contradicting_neo4j_capped_and_flagged(
    monkeypatch, caplog
):
    """Scenario 1: High-confidence incorrect value (₹50,000 cr vs canonical ₹25,000 cr) is blocked & capped at 0.85."""
    monkeypatch.setenv("AMC_VERIFIED_SERVING_MODE", "off")
    patch_layer = get_correction_patch_layer()
    integration = RepairEngineIntegration(repair_service_url="http://127.0.0.1:9")

    record = _make_record(
        response_id="resp_scen_1",
        adjudication_confidence=0.96,
        evidence={
            "feedback_text": "HDFC Equity Fund AUM is ₹50,000 crore",
            "correction_claims": [
                {
                    "entity_id": "HDFC_EQUITY",
                    "entity_name": "HDFC Equity Fund",
                    "attribute": "AUM",
                    "rejected_value": "₹48,000 crore",
                    "asserted_value": "₹50,000 crore",
                    "confidence": 0.96,
                    "source": "structured_claim",
                }
            ],
        },
    )

    mock_neo4j = MagicMock()
    mock_neo4j.run = AsyncMock(
        return_value=[{"props": {"entity_id": "HDFC_EQUITY", "aum": "₹25,000 crore"}, "labels": ["Scheme"]}]
    )
    mock_vstore = MagicMock()
    mock_vstore.search = AsyncMock(
        return_value=[{"text": "HDFC Equity Fund AUM details", "score": 0.80}]
    )
    with caplog.at_level(logging.INFO), patch(
        "app.services.repair_integration.get_repair_integration", return_value=integration
    ), patch.object(
        integration, "_create_patch_via_api", new=AsyncMock(return_value=None)
    ), patch(
        "app.validation.ground_truth_validator.get_neo4j_client", return_value=mock_neo4j
    ), patch(
        "app.vector.client.get_vector_store", return_value=mock_vstore
    ):
        res = await trigger_repair_on_feedback(record, db=None)

    assert res["success"] is True
    assert not res.get("auto_approved")
    assert len(res["patches_created"]) == 1

    stored = patch_layer.get_patch_by_id(res["patches_created"][0])
    assert stored is not None
    assert stored.status == PatchStatus.PENDING
    assert stored.approved is False
    assert stored.confidence <= 0.85
    assert stored.provenance["feedback_validation_status"] == "REQUIRES_HUMAN_REVIEW"
    assert stored.provenance["requires_human_review"] is True
    assert "GROUND_TRUTH_MISMATCH" in caplog.text


@pytest.mark.asyncio
async def test_regression_scenario_2_ambiguous_feedback_synthetic_claim_routed_to_review(
    monkeypatch, caplog
):
    """Scenario 2: Vague feedback ('the expense ratio seems wrong') is blocked before auto-approval."""
    monkeypatch.setenv("AMC_VERIFIED_SERVING_MODE", "off")
    patch_layer = get_correction_patch_layer()
    integration = RepairEngineIntegration(repair_service_url="http://127.0.0.1:9")

    # Unstructured vague feedback without entity/value is rejected at Stage 1 before repair
    vague_unstructured = _make_record(
        response_id="resp_scen_2_unstructured",
        root_cause="compliance",
        adjudication_confidence=0.97,
        evidence={"feedback_text": "The expense ratio seems wrong"},
    )
    with caplog.at_level(logging.WARNING), patch(
        "app.services.repair_integration.get_repair_integration", return_value=integration
    ):
        res_unstructured = await trigger_repair_on_feedback(vague_unstructured, db=None)
    assert res_unstructured["success"] is False
    assert res_unstructured["reason"] == "feedback_validation_failed"

    # Vague feedback with a synthetic claim is routed to human review and blocked from auto-approval
    record = _make_record(
        response_id="resp_scen_2",
        root_cause="compliance",
        adjudication_confidence=0.97,
        evidence={
            "feedback_text": "HDFC Equity Fund compliance seems wrong",
            "correction_claims": [
                {
                    "entity_id": "HDFC_EQUITY",
                    "entity_name": "HDFC Equity Fund",
                    "attribute": "compliance",
                    "asserted_value": "wrong",
                    "confidence": 0.97,
                    "source": "unified_repair_synthesizer",
                }
            ],
        },
    )

    mock_neo4j = MagicMock()
    mock_neo4j.run = AsyncMock(return_value=[])
    mock_vstore = MagicMock()
    mock_vstore.search = AsyncMock(return_value=[])
    with caplog.at_level(logging.INFO), patch(
        "app.services.repair_integration.get_repair_integration", return_value=integration
    ), patch.object(
        integration, "_create_patch_via_api", new=AsyncMock(return_value=None)
    ), patch(
        "app.validation.ground_truth_validator.get_neo4j_client", return_value=mock_neo4j
    ), patch(
        "app.vector.client.get_vector_store", return_value=mock_vstore
    ):
        res = await trigger_repair_on_feedback(record, db=None)

    assert res["auto_approval_blocked"] is True
    assert res["review_required_reason"]
    assert not res.get("auto_approved")
    assert len(res["patches_created"]) == 1
    stored = patch_layer.get_patch_by_id(res["patches_created"][0])
    assert stored is not None
    assert stored.status == PatchStatus.PENDING
    assert stored.approved is False
    assert stored.provenance["feedback_validation_status"] == "REQUIRES_HUMAN_REVIEW"
    assert "FEEDBACK_REQUIRES_HUMAN_REVIEW" in caplog.text


@pytest.mark.asyncio
async def test_regression_scenario_3_positive_feedback_rejected_before_repair(caplog):
    """Scenario 3: Positive praise misclassified with a claim is rejected before trigger_repair_engine."""
    integration = RepairEngineIntegration(repair_service_url="http://127.0.0.1:9")
    integration.trigger_repair_engine = AsyncMock()

    record = _make_record(
        response_id="resp_scen_3",
        adjudication_confidence=0.99,
        evidence={
            "feedback_text": "Great answer! The fund performance is excellent.",
            "correction_claims": [
                {
                    "entity_id": "fund",
                    "attribute": "performance",
                    "asserted_value": "excellent",
                    "confidence": 0.99,
                }
            ],
        },
    )

    with caplog.at_level(logging.WARNING), patch(
        "app.services.repair_integration.get_repair_integration", return_value=integration
    ):
        res = await trigger_repair_on_feedback(record, db=None)

    assert res["success"] is False
    assert res["reason"] == "feedback_validation_failed"
    assert res["details"]["rejection_reason"] == "positive_feedback_not_a_correction"
    integration.trigger_repair_engine.assert_not_awaited()
    assert "FEEDBACK_VALIDATION_FAILED" in caplog.text


@pytest.mark.asyncio
async def test_regression_scenario_4_exaggerated_nav_rejected_before_repair(caplog):
    """Scenario 4: Malicious/exaggerated NAV (₹1,000,000) is rejected before repair."""
    integration = RepairEngineIntegration(repair_service_url="http://127.0.0.1:9")
    integration.trigger_repair_engine = AsyncMock()

    record = _make_record(
        response_id="resp_scen_4",
        adjudication_confidence=0.99,
        evidence={
            "feedback_text": "Axis Mutual Fund NAV is ₹1,000,000",
            "correction_claims": [
                {
                    "entity_id": "AXIS_MF",
                    "entity_name": "Axis Mutual Fund",
                    "attribute": "NAV",
                    "asserted_value": "1000000",
                    "confidence": 0.99,
                }
            ],
        },
    )

    with caplog.at_level(logging.WARNING), patch(
        "app.services.repair_integration.get_repair_integration", return_value=integration
    ):
        res = await trigger_repair_on_feedback(record, db=None)

    assert res["success"] is False
    assert res["reason"] == "feedback_validation_failed"
    assert "implausible_nav_value" in res["details"]["rejection_reason"]
    integration.trigger_repair_engine.assert_not_awaited()
    assert "FEEDBACK_VALIDATION_FAILED" in caplog.text
