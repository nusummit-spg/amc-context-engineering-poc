# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
#
# Phase 3 Confidence Score Transparency & Audit Tests
# ===========================================================================

import json
import logging
import math
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.api.routes.governance import approve_correction, is_auto_approve_eligible
from app.config import Settings
from app.graph.correction_patch_layer import PatchStatus, get_correction_patch_layer
from app.services.repair_integration import RepairEngineIntegration, trigger_repair_on_feedback
from app.validation import audit_confidence_score, get_validation_metrics


@pytest.fixture(autouse=True)
def reset_state():
    get_correction_patch_layer().clear_all()
    get_validation_metrics().reset()
    yield
    get_correction_patch_layer().clear_all()
    get_validation_metrics().reset()


def _make_record(
    *,
    response_id: str = "resp_p3_01",
    adjudication_confidence: float | None = 0.97,
    llm_evaluation: dict | None = None,
    semantic_results: dict | None = None,
    deterministic_results: dict | None = None,
    gnn_plausibility_score: float | None = None,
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
        llm_evaluation=llm_evaluation,
        semantic_results=semantic_results,
        deterministic_results=deterministic_results,
        gnn_plausibility_score=gnn_plausibility_score,
        dissatisfaction_evidence_json=evidence or {},
    )


# ---------------------------------------------------------------------------
# Unit: confidence_auditor
# ---------------------------------------------------------------------------


def test_auditor_reliable_when_all_signals_present():
    rec = _make_record(adjudication_confidence=0.96)
    claim = {
        "entity_id": "INF846K01DP5",
        "attribute": "TER",
        "asserted_value": "0.82%",
        "confidence": 0.97,
        "confidence_method": "nli_model",
        "alignment_score": 0.92,
    }
    audit = audit_confidence_score(0.97, claim, rec)

    assert audit["confidence"] == 0.97
    assert audit["confidence_source"] == "claim:nli_model"
    assert audit["confidence_reliable"] is True
    assert audit["requires_human_review"] is False
    assert audit["reasons"] == []
    assert isinstance(audit["audited_at"], str) and audit["audited_at"]

    # Real signals only, weight=None (no fabricated weights)
    assert len(audit["contributing_factors"]) >= 2
    assert all(f["weight"] is None for f in audit["contributing_factors"])
    serialized = json.dumps(audit, allow_nan=False)
    assert '"confidence_reliable": true' in serialized


def test_auditor_each_reason_code_triggers_independently():
    # 1. confidence_missing
    rec_missing = _make_record(adjudication_confidence=None)
    a1 = audit_confidence_score(
        0.0,
        {"asserted_value": "0.82%", "confidence_method": "heuristic", "alignment_score": 0.9},
        rec_missing,
    )
    assert a1["confidence_source"] == "missing"
    assert a1["confidence_reliable"] is False
    assert "confidence_missing" in a1["reasons"]

    # 2. out_of_range (negative, >1.0, NaN, Inf)
    rec_ok = _make_record(adjudication_confidence=0.9, llm_evaluation={"confidence": 0.9})
    base_claim = {"asserted_value": "0.82%", "confidence": 0.9, "confidence_method": "nli_model", "alignment_score": 0.9}
    for bad_val in (-0.1, 1.05, float("nan"), float("inf")):
        a_oor = audit_confidence_score(bad_val, base_claim, rec_ok)
        assert a_oor["confidence_reliable"] is False
        assert "out_of_range" in a_oor["reasons"]

    # 3. synthetic_claim
    a3 = audit_confidence_score(
        0.96,
        {
            "asserted_value": "0.82%",
            "confidence": 0.96,
            "confidence_method": "heuristic",
            "alignment_score": 0.9,
            "source": "unified_repair_synthesizer",
        },
        rec_ok,
    )
    assert a3["confidence_reliable"] is False
    assert "synthetic_claim" in a3["reasons"]

    # 4. inherited_confidence (adjudication origin without structured asserted_value)
    a4 = audit_confidence_score(
        0.96,
        {"confidence_method": "llm_judge", "alignment_score": 0.9},
        rec_ok,
    )
    assert a4["confidence_source"] == "adjudication:llm_judge"
    assert a4["confidence_reliable"] is False
    assert "inherited_confidence" in a4["reasons"]

    # 5. unknown_method
    a5 = audit_confidence_score(
        0.96,
        {"asserted_value": "0.82%", "confidence": 0.96, "alignment_score": 0.9},
        rec_ok,
    )
    assert a5["confidence_source"] == "claim:unknown"
    assert a5["confidence_reliable"] is False
    assert "unknown_method" in a5["reasons"]

    # 6. no_factual_signal
    a6 = audit_confidence_score(
        0.96,
        {"asserted_value": "0.82%", "confidence": 0.96, "confidence_method": "nli_model"},
        rec_ok,
    )
    assert a6["confidence_reliable"] is False
    assert "no_factual_signal" in a6["reasons"]

    # 7. factual_alignment_low
    a7 = audit_confidence_score(
        0.96,
        {"asserted_value": "0.82%", "confidence": 0.96, "confidence_method": "nli_model", "alignment_score": 0.50},
        rec_ok,
    )
    assert a7["confidence_reliable"] is False
    assert "factual_alignment_low" in a7["reasons"]


def test_auditor_factual_alignment_boundary_070():
    rec = _make_record(adjudication_confidence=0.95)
    claim_70 = {
        "asserted_value": "0.82%",
        "confidence": 0.96,
        "confidence_method": "nli_model",
        "alignment_score": 0.70,
    }
    res_70 = audit_confidence_score(0.96, claim_70, rec)
    assert res_70["confidence_reliable"] is True
    assert res_70["reasons"] == []

    claim_699 = {**claim_70, "alignment_score": 0.699}
    res_699 = audit_confidence_score(0.96, claim_699, rec)
    assert res_699["confidence_reliable"] is False
    assert "factual_alignment_low" in res_699["reasons"]


def test_auditor_no_fabricated_contributing_factors_when_no_signals():
    rec = _make_record(adjudication_confidence=None)
    audit = audit_confidence_score(0.0, {}, rec)
    assert audit["contributing_factors"] == []
    assert audit["confidence_reliable"] is False
    assert json.dumps(audit, allow_nan=False)


# ---------------------------------------------------------------------------
# Unit: integration in repair_integration
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_repair_integration_unreliable_audit_caps_and_flags_without_raising(monkeypatch, caplog):
    monkeypatch.setenv("AMC_VERIFIED_SERVING_MODE", "off")
    patch_layer = get_correction_patch_layer()
    integration = RepairEngineIntegration(repair_service_url="http://127.0.0.1:9")

    # Claim has no confidence_method -> unknown_method -> unreliable -> capped at 0.85
    rec = _make_record(
        response_id="resp_p3_cap",
        adjudication_confidence=0.98,
        evidence={
            "feedback_validation_status": "VALIDATED",
            "correction_claims": [
                {
                    "entity_id": "INF846K01DP5",
                    "entity_name": "Axis Bluechip Fund",
                    "attribute": "TER",
                    "rejected_value": "0.79%",
                    "asserted_value": "0.82%",
                    "confidence": 0.98,
                    "source": "structured_claim",
                }
            ],
        },
    )

    consistent_cross_ref = AsyncMock(
        return_value={"is_consistent": True, "canonical_value": "0.79%", "alignment_score": 0.96, "discrepancy_details": None}
    )
    with caplog.at_level(logging.INFO), patch.object(
        integration, "_create_patch_via_api", new=AsyncMock(return_value=None)
    ), patch(
        "app.validation.ground_truth_validator.cross_reference_canonical_graph", new=consistent_cross_ref
    ):
        res = await integration.trigger_repair_engine(rec, db=None)

    assert not res.get("auto_approved")
    stored = patch_layer.get_patch_by_id(res["patches_created"][0])
    assert stored is not None
    assert stored.confidence == pytest.approx(0.85)
    assert stored.status == PatchStatus.PENDING
    assert stored.provenance["requires_human_review"] is True
    assert stored.provenance["confidence_audit"]["confidence_reliable"] is False
    assert "unknown_method" in stored.provenance["confidence_audit"]["reasons"]
    assert "CONFIDENCE_AUDIT:" in caplog.text


@pytest.mark.asyncio
async def test_repair_integration_cap_never_raises_lower_confidence(monkeypatch):
    monkeypatch.setenv("AMC_VERIFIED_SERVING_MODE", "off")
    patch_layer = get_correction_patch_layer()
    integration = RepairEngineIntegration(repair_service_url="http://127.0.0.1:9")

    rec = _make_record(
        response_id="resp_p3_low",
        adjudication_confidence=0.50,
        evidence={
            "feedback_validation_status": "VALIDATED",
            "correction_claims": [
                {
                    "entity_id": "INF846K01DP5",
                    "entity_name": "Axis Bluechip Fund",
                    "attribute": "TER",
                    "rejected_value": "0.79%",
                    "asserted_value": "0.82%",
                    "confidence": 0.50,
                }
            ],
        },
    )

    consistent_cross_ref = AsyncMock(
        return_value={"is_consistent": True, "canonical_value": "0.79%", "alignment_score": 0.96, "discrepancy_details": None}
    )
    with patch.object(integration, "_create_patch_via_api", new=AsyncMock(return_value=None)), patch(
        "app.validation.ground_truth_validator.cross_reference_canonical_graph", new=consistent_cross_ref
    ):
        res = await integration.trigger_repair_engine(rec, db=None)

    stored = patch_layer.get_patch_by_id(res["patches_created"][0])
    assert stored is not None
    assert stored.confidence == pytest.approx(0.50)


@pytest.mark.asyncio
async def test_repair_integration_auditor_exception_fails_closed(monkeypatch, caplog):
    monkeypatch.setenv("AMC_VERIFIED_SERVING_MODE", "off")
    patch_layer = get_correction_patch_layer()
    integration = RepairEngineIntegration(repair_service_url="http://127.0.0.1:9")

    rec = _make_record(
        response_id="resp_p3_err",
        adjudication_confidence=0.98,
        evidence={
            "feedback_validation_status": "VALIDATED",
            "correction_claims": [
                {
                    "entity_id": "INF846K01DP5",
                    "entity_name": "Axis Bluechip Fund",
                    "attribute": "TER",
                    "rejected_value": "0.79%",
                    "asserted_value": "0.82%",
                    "confidence": 0.98,
                    "confidence_method": "nli_model",
                }
            ],
        },
    )

    consistent_cross_ref = AsyncMock(
        return_value={"is_consistent": True, "canonical_value": "0.79%", "alignment_score": 0.96, "discrepancy_details": None}
    )
    with caplog.at_level(logging.ERROR), patch.object(
        integration, "_create_patch_via_api", new=AsyncMock(return_value=None)
    ), patch(
        "app.validation.ground_truth_validator.cross_reference_canonical_graph", new=consistent_cross_ref
    ), patch(
        "app.validation.confidence_auditor.audit_confidence_score", side_effect=RuntimeError("boom")
    ):
        res = await integration.trigger_repair_engine(rec, db=None)

    assert res["success"] is True
    assert not res.get("auto_approved")
    stored = patch_layer.get_patch_by_id(res["patches_created"][0])
    assert stored is not None
    assert stored.confidence == pytest.approx(0.85)
    assert stored.provenance["confidence_audit"]["confidence_reliable"] is False
    assert stored.provenance["confidence_audit"]["reasons"] == ["audit_error"]
    assert "CONFIDENCE_AUDIT_ERROR" in caplog.text


@pytest.mark.asyncio
async def test_repair_integration_audit_disabled_skips_audit_and_preserves_behavior(monkeypatch):
    monkeypatch.setenv("AMC_VERIFIED_SERVING_MODE", "off")
    patch_layer = get_correction_patch_layer()
    integration = RepairEngineIntegration(repair_service_url="http://127.0.0.1:9")

    disabled_settings = Settings(confidence_audit_enabled=False, repair_auto_approve_enabled=True)
    rec = _make_record(
        response_id="resp_p3_off",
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
                }
            ],
        },
    )

    consistent_cross_ref = AsyncMock(
        return_value={"is_consistent": True, "canonical_value": "0.79%", "alignment_score": 0.96, "discrepancy_details": None}
    )
    with patch("app.services.repair_integration.get_settings", return_value=disabled_settings), patch(
        "app.api.routes.governance.is_auto_approve_eligible",
        wraps=is_auto_approve_eligible,
    ), patch("app.config.get_settings", return_value=disabled_settings), patch.object(
        integration, "_create_patch_via_api", new=AsyncMock(return_value=None)
    ), patch(
        "app.validation.ground_truth_validator.cross_reference_canonical_graph", new=consistent_cross_ref
    ), patch(
        "app.validation.confidence_auditor.audit_confidence_score"
    ) as mock_audit:
        res = await integration.trigger_repair_engine(rec, db=None)

    mock_audit.assert_not_called()
    stored = patch_layer.get_patch_by_id(res["patches_created"][0])
    assert stored is not None
    assert "confidence_audit" not in stored.provenance
    assert res["auto_approved"] == [stored.patch_id]


# ---------------------------------------------------------------------------
# Unit: gate (is_auto_approve_eligible) & manual approval
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_gate_blocks_unreliable_missing_audit_and_leaves_manual_approve_unchanged(monkeypatch):
    monkeypatch.setenv("AMC_VERIFIED_SERVING_MODE", "off")

    # Confidence 0.99, LOW risk, unreliable audit -> blocked
    elig_unrel, risk_unrel, det_unrel = is_auto_approve_eligible(
        0.99,
        "1.20%",
        "1.22%",
        provenance={
            "feedback_validation_status": "VALIDATED",
            "confidence_audit": {"confidence_reliable": False, "reasons": ["unknown_method"]},
        },
    )
    assert elig_unrel is False
    assert risk_unrel == "LOW"
    assert "confidence_unreliable" in det_unrel["rejection_reasons"]

    # requires_human_review flag blocks auto-approval
    elig_rev, _, det_rev = is_auto_approve_eligible(
        0.99,
        "1.20%",
        "1.22%",
        provenance={
            "feedback_validation_status": "VALIDATED",
            "requires_human_review": True,
            "confidence_audit": {"confidence_reliable": True, "reasons": []},
        },
    )
    assert elig_rev is False
    assert "requires_human_review" in det_rev["rejection_reasons"]

    # Missing audit while auditing enabled -> blocked
    elig_miss, _, det_miss = is_auto_approve_eligible(
        0.99,
        "1.20%",
        "1.22%",
        provenance={"feedback_validation_status": "VALIDATED"},
    )
    assert elig_miss is False
    assert "confidence_audit_missing" in det_miss["rejection_reasons"]

    # Reliable audit + VALIDATED -> eligible
    elig_ok, _, det_ok = is_auto_approve_eligible(
        0.99,
        "1.20%",
        "1.22%",
        provenance={
            "feedback_validation_status": "VALIDATED",
            "confidence_audit": {"confidence_reliable": True, "reasons": []},
        },
    )
    assert elig_ok is True
    assert det_ok["rejection_reasons"] == []

    # Manual approval path remains unaffected even on unaudited/unreliable patches
    patch_layer = get_correction_patch_layer()
    p = patch_layer.add_correction(
        entity_id="INF846K01DP5",
        attribute="TER",
        canonical_value="0.79%",
        corrected_value="0.82%",
        confidence=0.85,
        provenance={
            "proposer_username": "analyst_1",
            "requires_human_review": True,
            "confidence_audit": {"confidence_reliable": False, "reasons": ["unknown_method"]},
        },
        approved=False,
    )
    reviewer = SimpleNamespace(
        username="compliance_lead",
        role="compliance_officer",
        user_id="compliance_lead",
        tenant_id="default",
    )
    manual_res = await approve_correction(
        patch_id=p["patch_id"],
        current_user=reviewer,
        payload=None,
    )
    assert manual_res["status"] in ("approved", "active", "APPROVED", "ACTIVE")


# ---------------------------------------------------------------------------
# Integration: synthetic claim with inherited confidence 0.97
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_integration_synthetic_inherited_confidence_blocked_and_audited(monkeypatch):
    monkeypatch.setenv("AMC_VERIFIED_SERVING_MODE", "off")
    patch_layer = get_correction_patch_layer()
    integration = RepairEngineIntegration(repair_service_url="http://127.0.0.1:9")

    rec = _make_record(
        response_id="resp_p3_synth",
        adjudication_confidence=0.97,
        evidence={"feedback_text": "The expense ratio seems wrong"},
    )
    rec.root_cause = "compliance"

    mock_neo4j = MagicMock()
    mock_neo4j.run = AsyncMock(return_value=[])
    with patch.object(integration, "_create_patch_via_api", new=AsyncMock(return_value=None)), patch(
        "app.validation.ground_truth_validator.get_neo4j_client", return_value=mock_neo4j
    ):
        res = await integration.trigger_repair_engine(rec, db=None)

    assert len(res["patches_created"]) == 1
    assert not res.get("auto_approved")
    stored = patch_layer.get_patch_by_id(res["patches_created"][0])
    assert stored is not None
    assert stored.status == PatchStatus.PENDING
    assert stored.approved is False
    assert stored.confidence <= 0.85
    audit = stored.provenance["confidence_audit"]
    assert audit["confidence_reliable"] is False
    assert "synthetic_claim" in audit["reasons"]
    assert "inherited_confidence" in audit["reasons"]
