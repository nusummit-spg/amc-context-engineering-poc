# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
#
# Phase 2 Feedback Validation Framework Tests
# ===========================================================================

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.graph.correction_patch_layer import PatchStatus, get_correction_patch_layer
from app.services.repair_integration import (
    RepairEngineIntegration,
    trigger_repair_on_feedback,
)
from app.validation import (
    CANONICAL_ALIGNMENT_THRESHOLD,
    CanonicalCrossRefResult,
    FactualConsistencyResult,
    FeedbackValidator,
    SemanticValidationResult,
    SyntacticValidationResult,
    compute_value_similarity,
    cross_reference_canonical_graph,
    get_validation_metrics,
    is_attribute_valid_for_entity,
    is_safe_attribute_name,
    validate_feedback_correctness,
)


@pytest.fixture(autouse=True)
def reset_state():
    get_correction_patch_layer().clear_all()
    get_validation_metrics().reset()
    yield
    get_correction_patch_layer().clear_all()
    get_validation_metrics().reset()


def _make_record(
    *,
    response_id: str = "resp_p2_01",
    repair: bool = True,
    root_cause: str = "knowledge",
    adjudication_verdict: str = "valid",
    adjudication_confidence: float = 0.98,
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
# Stage 1 Unit Tests: Syntactic Validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stage1_syntactic_rejects_empty_unextractable_and_missing_fields():
    validator = FeedbackValidator()

    res_empty = await validator._validate_syntax(_make_record(evidence={"feedback_text": "   "}), None)
    assert isinstance(res_empty, SyntacticValidationResult)
    assert res_empty.passed is False
    assert res_empty.reason == "empty_feedback"

    res_no_claim = await validator._validate_syntax(
        _make_record(evidence={"feedback_text": "This response feels somewhat off today"}), None
    )
    assert res_no_claim.passed is False
    assert res_no_claim.reason == "no_extractable_claim"

    res_no_ent = await validator._validate_syntax(
        _make_record(evidence={"correction_claims": [{"attribute": "TER", "asserted_value": "0.82%"}]}),
        None,
    )
    assert res_no_ent.passed is False
    assert res_no_ent.reason == "missing_claim_entity"

    res_no_attr = await validator._validate_syntax(
        _make_record(evidence={"correction_claims": [{"entity_id": "INF846K01DP5", "asserted_value": "0.82%"}]}),
        None,
    )
    assert res_no_attr.passed is False
    assert res_no_attr.reason == "missing_claim_attribute"

    res_no_val = await validator._validate_syntax(
        _make_record(evidence={"correction_claims": [{"entity_id": "INF846K01DP5", "attribute": "TER"}]}),
        None,
    )
    assert res_no_val.passed is False
    assert res_no_val.reason == "missing_claim_value"


@pytest.mark.asyncio
async def test_stage1_failure_short_circuits_later_stages():
    validator = FeedbackValidator()
    validator._validate_semantics = AsyncMock()
    validator._check_factual_consistency = AsyncMock()
    validator._cross_reference_canonical = AsyncMock()

    res = await validator.validate_feedback_correctness(
        _make_record(evidence={"feedback_text": "The expense ratio seems wrong"}),
        db=None,
    )
    assert res["is_valid"] is False
    assert res["feedback_validation_status"] == "FAILED"
    validator._validate_semantics.assert_not_awaited()
    validator._check_factual_consistency.assert_not_awaited()
    validator._cross_reference_canonical.assert_not_awaited()


# ---------------------------------------------------------------------------
# Stage 2 Unit Tests: Semantic Validation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stage2_semantic_checks_ambiguity_contradiction_praise_and_query_alignment():
    validator = FeedbackValidator()

    res_ambig = await validator._validate_semantics(
        _make_record(
            evidence={
                "feedback_text": "Axis Bluechip Fund TER seems to be around 0.82%",
                "correction_claims": [
                    {"entity_id": "INF846K01DP5", "attribute": "TER", "asserted_value": "0.82%"}
                ],
            }
        ),
        None,
    )
    assert isinstance(res_ambig, SemanticValidationResult)
    assert res_ambig.requires_review is True
    assert res_ambig.has_ambiguity is True

    res_contra = await validator._validate_semantics(
        _make_record(
            evidence={
                "feedback_text": "Axis Bluechip Fund TER is 0.82% and also 0.95%",
                "correction_claims": [
                    {"entity_id": "INF846K01DP5", "attribute": "TER", "asserted_value": "0.82%"},
                    {"entity_id": "INF846K01DP5", "attribute": "TER", "asserted_value": "0.95%"},
                ],
            }
        ),
        None,
    )
    assert res_contra.requires_review is True
    assert res_contra.has_contradiction is True
    assert res_contra.reason == "contradictory_claims_detected"

    res_praise = await validator._validate_semantics(
        _make_record(
            evidence={
                "feedback_text": "Great answer, the fund performance is excellent",
                "correction_claims": [
                    {"entity_id": "fund", "attribute": "performance", "asserted_value": "excellent"}
                ],
            }
        ),
        None,
    )
    assert res_praise.rejected is True
    assert res_praise.is_positive_sentiment is True

    res_misaligned = await validator._validate_semantics(
        _make_record(
            evidence={
                "query_text": "What is the expense ratio of SBI Bluechip Fund?",
                "feedback_text": "Bitcoin mining hash rate is 500",
                "correction_claims": [
                    {"entity_id": "BTC", "attribute": "NAV", "asserted_value": "500"}
                ],
            }
        ),
        None,
    )
    assert res_misaligned.requires_review is True
    assert res_misaligned.query_alignment_score == 0.0
    assert res_misaligned.reason == "low_query_context_alignment"


# ---------------------------------------------------------------------------
# Stage 3 Unit Tests: Factual Consistency (Neo4j, Attributes, Bounds, Stale)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stage3_factual_unknown_entity_invalid_attr_bounds_and_stale_data():
    validator = FeedbackValidator()

    # Unknown entity -> MEDIUM -> requires_human_review
    mock_missing = MagicMock()
    mock_missing.run = AsyncMock(return_value=[])
    with patch("app.validation.ground_truth_validator.get_neo4j_client", return_value=mock_missing):
        res_unknown = await validator._check_factual_consistency(
            _make_record(
                evidence={
                    "correction_claims": [
                        {"entity_id": "NO_SUCH_FUND", "attribute": "TER", "asserted_value": "0.82%"}
                    ]
                }
            ),
            None,
        )
    assert isinstance(res_unknown, FactualConsistencyResult)
    assert res_unknown.is_consistent is False
    assert res_unknown.severity == "MEDIUM"
    assert res_unknown.entity_exists is False

    # Invalid attribute for entity type (e.g. TER on RegulatoryCircular) -> HIGH
    mock_circ = MagicMock()
    mock_circ.run = AsyncMock(
        return_value=[{"props": {"entity_id": "SEBI_01", "reference": "SEBI/2026"}, "labels": ["RegulatoryCircular"]}]
    )
    with patch("app.validation.ground_truth_validator.get_neo4j_client", return_value=mock_circ):
        res_bad_attr = await validator._check_factual_consistency(
            _make_record(
                evidence={
                    "correction_claims": [
                        {"entity_id": "SEBI_01", "attribute": "TER", "asserted_value": "0.82%"}
                    ]
                }
            ),
            None,
        )
    assert res_bad_attr.is_consistent is False
    assert res_bad_attr.severity == "HIGH"
    assert res_bad_attr.attribute_valid is False

    # Out-of-range / 1000x exaggerated NAV -> HIGH
    res_exag = await validator._check_factual_consistency(
        _make_record(
            evidence={
                "correction_claims": [
                    {"entity_id": "AXIS_MF", "attribute": "NAV", "asserted_value": "1000000"}
                ]
            }
        ),
        None,
    )
    assert res_exag.is_consistent is False
    assert res_exag.severity == "HIGH"

    # Stale canonical data -> MEDIUM -> requires_human_review
    stale_date = (datetime.now(timezone.utc) - timedelta(days=450)).isoformat()
    mock_stale = MagicMock()
    mock_stale.run = AsyncMock(
        return_value=[
            {
                "props": {"entity_id": "INF846K01DP5", "ter": "0.79%", "updated_at": stale_date},
                "labels": ["Scheme"],
            }
        ]
    )
    with patch("app.validation.ground_truth_validator.get_neo4j_client", return_value=mock_stale):
        res_stale = await validator._check_factual_consistency(
            _make_record(
                evidence={
                    "correction_claims": [
                        {"entity_id": "INF846K01DP5", "attribute": "TER", "asserted_value": "0.82%"}
                    ]
                }
            ),
            None,
        )
    assert res_stale.is_consistent is False
    assert res_stale.severity == "MEDIUM"
    assert res_stale.temporal_valid is False


# ---------------------------------------------------------------------------
# Stage 4 Unit Tests: FAISS Canonical Cross-Reference & 0.70 Boundary
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stage4_faiss_high_low_and_070_boundary():
    validator = FeedbackValidator()
    rec = _make_record(
        evidence={
            "feedback_text": "Axis Bluechip Fund TER is 0.82%",
            "correction_claims": [
                {
                    "entity_id": "INF846K01DP5",
                    "entity_name": "Axis Bluechip Fund",
                    "attribute": "TER",
                    "asserted_value": "0.82%",
                }
            ],
        }
    )

    mock_vstore = MagicMock()
    mock_vstore.search = AsyncMock(
        return_value=[{"text": "Axis Bluechip Fund TER is 0.82% per SID", "score": 0.91}]
    )
    with patch("app.vector.client.get_vector_store", return_value=mock_vstore):
        res_high = await validator._cross_reference_canonical(rec, None)
    assert isinstance(res_high, CanonicalCrossRefResult)
    assert res_high.alignment_score >= CANONICAL_ALIGNMENT_THRESHOLD
    assert res_high.reason is None

    mock_vstore.search = AsyncMock(
        return_value=[{"text": "Unrelated market summary document", "score": 0.69}]
    )
    with patch("app.vector.client.get_vector_store", return_value=mock_vstore):
        res_below = await validator._cross_reference_canonical(rec, None)
    assert res_below.alignment_score == pytest.approx(0.69)
    assert res_below.reason == "Low canonical alignment"

    mock_vstore.search = AsyncMock(
        return_value=[{"text": "Fund disclosure document", "score": 0.70}]
    )
    with patch("app.vector.client.get_vector_store", return_value=mock_vstore):
        res_exact = await validator._cross_reference_canonical(rec, None)
    assert res_exact.alignment_score == pytest.approx(0.70)
    assert res_exact.reason is None


# ---------------------------------------------------------------------------
# Ground Truth Validator Unit Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ground_truth_validator_unit_normalization_and_safety():
    # Unit and currency normalization
    assert compute_value_similarity("1 crore", "100 lakh") == 1.0
    assert compute_value_similarity("₹1,00,000", "₹1 lakh") == 1.0
    assert compute_value_similarity("1.00%", "100 bps") == 1.0
    assert compute_value_similarity("₹100", "$100") == 0.0

    # Cypher injection / unknown attribute blocked safely
    assert is_safe_attribute_name("TER") is True
    assert is_safe_attribute_name("nav; MATCH (n) DETACH DELETE n") is False
    assert is_attribute_valid_for_entity("TER", ["Scheme"]) is True
    assert is_attribute_valid_for_entity("TER", ["RegulatoryCircular"]) is False

    res_bad_attr = await cross_reference_canonical_graph(
        "INF846K01DP5",
        "nav; DETACH DELETE n",
        "100",
    )
    assert res_bad_attr["is_consistent"] is False
    assert res_bad_attr["alignment_score"] == 0.0
    assert "invalid" in res_bad_attr["discrepancy_details"].lower()

    # Entity found and consistent vs inconsistent vs missing
    mock_client = MagicMock()
    mock_client.run = AsyncMock(
        return_value=[{"props": {"entity_id": "INF846K01DP5", "aum": "₹25,000 crore"}, "labels": ["Scheme"]}]
    )
    with patch("app.validation.ground_truth_validator.get_neo4j_client", return_value=mock_client):
        res_ok = await cross_reference_canonical_graph("INF846K01DP5", "AUM", "2500000 lakh")
        res_diff = await cross_reference_canonical_graph("INF846K01DP5", "AUM", "₹50,000 crore")

    assert res_ok["is_consistent"] is True
    assert res_ok["discrepancy_details"] is None
    assert res_diff["is_consistent"] is False
    assert "50,000" in res_diff["discrepancy_details"]
    assert "25,000" in res_diff["discrepancy_details"]

    mock_client.run = AsyncMock(return_value=[])
    with patch("app.validation.ground_truth_validator.get_neo4j_client", return_value=mock_client):
        res_missing = await cross_reference_canonical_graph("UNKNOWN", "AUM", "100 crore")
    assert res_missing["is_consistent"] is False
    assert res_missing["canonical_value"] is None
    assert res_missing["alignment_score"] == 0.0
    assert res_missing["discrepancy_details"] == "Entity not found in canonical graph"


# ---------------------------------------------------------------------------
# Integration Tests: Dependency Outages, Provenance, and Monitoring
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dependency_outages_route_to_human_review_never_validated(monkeypatch):
    monkeypatch.setenv("AMC_VERIFIED_SERVING_MODE", "off")
    patch_layer = get_correction_patch_layer()
    integration = RepairEngineIntegration(repair_service_url="http://127.0.0.1:9")

    rec = _make_record(
        response_id="resp_outage_01",
        adjudication_confidence=0.98,
        evidence={
            "feedback_text": "Axis Bluechip Fund TER is 0.82%, not 0.79%.",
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

    # Neo4j outage + FAISS outage -> REQUIRES_HUMAN_REVIEW, never VALIDATED
    mock_neo4j_down = MagicMock()
    mock_neo4j_down.run = AsyncMock(side_effect=RuntimeError("Neo4j connection refused"))
    mock_vstore_down = MagicMock()
    mock_vstore_down.search = AsyncMock(side_effect=RuntimeError("FAISS index unavailable"))

    with patch("app.services.repair_integration.get_repair_integration", return_value=integration), patch.object(
        integration, "_create_patch_via_api", new=AsyncMock(return_value=None)
    ), patch("app.validation.ground_truth_validator.get_neo4j_client", return_value=mock_neo4j_down), patch(
        "app.vector.client.get_vector_store", return_value=mock_vstore_down
    ):
        res = await trigger_repair_on_feedback(rec, db=None)

    assert res["auto_approval_blocked"] is True
    assert not res.get("auto_approved")
    stored = patch_layer.get_patch_by_id(res["patches_created"][0])
    assert stored is not None
    assert stored.status == PatchStatus.PENDING
    assert stored.provenance["feedback_validation_status"] == "REQUIRES_HUMAN_REVIEW"

    snap = get_validation_metrics().snapshot()
    assert snap["dependency_errors"].get("neo4j", 0) >= 1
    assert snap["dependency_errors"].get("faiss", 0) >= 1
    assert snap["review_routed"] >= 1


@pytest.mark.asyncio
async def test_failed_validation_updates_pre_registered_provisional_patch_provenance():
    patch_layer = get_correction_patch_layer()
    pre = patch_layer.add_correction(
        entity_id="AXIS_MF",
        attribute="NAV",
        canonical_value="50.0",
        corrected_value="50000.0",
        confidence=0.99,
        provenance={"response_id": "resp_pre_fail"},
        approved=False,
    )

    integration = RepairEngineIntegration(repair_service_url="http://127.0.0.1:9")
    integration.trigger_repair_engine = AsyncMock()
    rec = _make_record(
        response_id="resp_pre_fail",
        evidence={
            "feedback_text": "Axis Mutual Fund NAV is ₹50,000",
            "correction_claims": [
                {
                    "entity_id": "AXIS_MF",
                    "entity_name": "Axis Mutual Fund",
                    "attribute": "NAV",
                    "rejected_value": "50.0",
                    "asserted_value": "50000.0",
                    "confidence": 0.99,
                }
            ],
        },
    )

    mock_neo4j = MagicMock()
    mock_neo4j.run = AsyncMock(
        return_value=[{"props": {"entity_id": "AXIS_MF", "nav": "50.0"}, "labels": ["Scheme"]}]
    )
    with patch("app.services.repair_integration.get_repair_integration", return_value=integration), patch(
        "app.validation.ground_truth_validator.get_neo4j_client", return_value=mock_neo4j
    ):
        res = await trigger_repair_on_feedback(rec, db=None)

    assert res["success"] is False
    assert res["reason"] == "feedback_validation_failed"
    integration.trigger_repair_engine.assert_not_awaited()
    stored = patch_layer.get_patch_by_id(pre["patch_id"])
    assert stored is not None
    assert stored.provenance["feedback_validation_status"] == "FAILED"
    assert stored.provenance["rejection_reason"]


@pytest.mark.asyncio
async def test_stage1_backfills_missing_entity_from_ner_and_query_context():
    validator = FeedbackValidator()

    # 1. Partial claim in correction_claims missing entity_id/entity_name should be backfilled via NER fallback
    rec_partial = _make_record(
        evidence={
            "query_text": "What were Tata Consultancy Services (TCS) FY2024 revenue, net profit, and operating margin?",
            "feedback_text": "The return should be 19.0% instead of 18.4%.",
            "correction_claims": [
                {"entity_id": None, "entity_name": None, "attribute": "RETURN", "asserted_value": "19.0"}
            ],
        }
    )
    with patch.object(validator._extractor, "_extract_entity", return_value=None):
        res_backfilled = await validator._validate_syntax(rec_partial, None)
    assert res_backfilled.passed is True
    assert res_backfilled.entity_present is True
    assert rec_partial.dissatisfaction_evidence_json["correction_claims"][0]["entity_id"] is None  # original dict untouched
    # Ensure context claims got resolved
    ctx = validator._gather_context(rec_partial, None)
    with patch.object(validator._extractor, "_extract_entity", return_value=None):
        claims = validator._try_extract_claims(ctx)
    assert len(claims) == 1
    assert claims[0]["entity_name"]

    # 2. Empty correction_claims: when CorrectionExtractor yields entity_name=None, falls back to FeedbackNERPipeline
    rec_fallback = _make_record(
        evidence={
            "query_text": "What is the NAV of Axis Bluechip Fund?",
            "feedback_text": "NAV should be 64.31 not 64.18",
        }
    )
    with patch.object(validator._extractor, "_extract_entity", return_value=None):
        res_fallback = await validator._validate_syntax(rec_fallback, None)
    assert res_fallback.passed is True
    assert res_fallback.entity_present is True


def test_amc_database_adapter_backfills_entity_from_query_evidence_and_ner():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.adapters.feedback_adapters import AMCDatabaseAdapter
    from app.core.database import Base
    from app.schemas.chat_sessions_table import ChatSession
    from app.schemas.query_evidence_table import QueryEvidence
    from app.schemas.response_feedback_table import ResponseFeedback

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    TestingSessionLocal = sessionmaker(bind=engine)

    with TestingSessionLocal() as session:
        session.add(ChatSession(session_id="sess_ent_1", user_id="reviewer_1"))
        session.add(
            QueryEvidence(
                response_id="resp_ent_1",
                session_id="sess_ent_1",
                user_id="reviewer_1",
                query_text="What is the 5-year profit CAGR of Nippon Life India Asset Management?",
                assembled_context_json=[],
                synthesis_output_json={"answer": "The 5-year return is 18.2%."},
                retrieval_mode="hybrid",
            )
        )
        session.add(
            ResponseFeedback(
                feedback_id="fb_ent_1",
                response_id="resp_ent_1",
                interaction_id="int_ent_1",
                session_id="sess_ent_1",
                turn_number=1,
                query_text=None,  # intentionally omitted on feedback row to test QueryEvidence lookup
                actor_id="reviewer_1",
                selected_categories=["F08"],
                feedback_text="The return should be 19.2% instead of 18.2%.",
                created_at="2026-12-09T08:00:00+00:00",
                updated_at="2026-12-09T08:00:00+00:00",
            )
        )
        session.commit()

    adapter = AMCDatabaseAdapter(session_factory=TestingSessionLocal)
    fb_record = adapter.fetch_feedback_record("fb_ent_1")
    assert fb_record.entity_name == "Nippon Life India Asset Management"
    assert isinstance(fb_record.corrections, dict)
    assert fb_record.corrections["entity_name"] == "Nippon Life India Asset Management"
    assert fb_record.corrections["attribute"] == "RETURN"
    assert fb_record.corrections["asserted_value"] == "19.2"
    assert fb_record.corrections["rejected_value"] == "18.2"
