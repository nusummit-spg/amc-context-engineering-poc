# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
#
# Author: NuSummit Developers
#
# ===========================================================================
"""
test_self_evaluator.py
======================
Unit tests for FeedbackSelfEvaluator decision rules.
Tests critical vs non-critical failure handling.
"""

import pytest
from unittest.mock import MagicMock

from app.schemas.models import LifecycleStatus, RepairTarget, RootCause
from app.schemas.unified_evaluation_records_table import UnifiedEvaluationRecord
from app.validation.self_evaluator import (
    FeedbackSelfEvaluator,
    SelfEvaluationResult,
    CANONICAL_ALIGNMENT_THRESHOLD,
)


class TestFeedbackSelfEvaluator:
    """Test suite for self-evaluation decision logic."""

    def _create_mock_record(self, response_id="resp_123", root_cause=RootCause.KNOWLEDGE):
        """Helper to create a mock UnifiedEvaluationRecord."""
        mock_record = MagicMock(spec=UnifiedEvaluationRecord)
        mock_record.response_id = response_id
        mock_record.root_cause = root_cause
        mock_record.adjudication_verdict = None
        mock_record.dissatisfaction_evidence_json = {}
        mock_record.entry_route = "hitl"
        return mock_record

    @pytest.mark.asyncio
    async def test_validated_feedback_repair_false(self):
        """When validation passes, repair should be False."""
        evaluator = FeedbackSelfEvaluator()
        
        mock_record = self._create_mock_record()
        mock_db = MagicMock()
        
        # Mock validation result - VALIDATED status
        mock_validation_result = {
            "is_valid": True,
            "requires_human_review": False,
            "confidence_in_validation": 1.0,
            "rejection_reason": None,
            "review_reason": None,
            "feedback_validation_status": "VALIDATED",
            "validation_details": {
                "syntactic": {"passed": True},
                "semantic": {"requires_review": False, "rejected": False},
                "factual": {"is_consistent": True, "severity": None},
                "canonical": {"alignment_score": 0.95, "dependency_unavailable": False},
            },
        }
        
        result = await evaluator.evaluate_and_update_repair(
            mock_record, mock_db, validation_result=mock_validation_result
        )
        
        assert result.repair is False
        assert result.repair_target is None
        assert result.feedback_validation_status == "VALIDATED"
        assert "Validation passed" in result.decision_reason

    @pytest.mark.asyncio
    async def test_critical_failure_syntactic_rejected_repair_false(self):
        """When Stage 1 (Syntactic) fails, feedback should be REJECTED."""
        evaluator = FeedbackSelfEvaluator()
        
        mock_record = self._create_mock_record()
        mock_db = MagicMock()
        
        # Mock validation result - FAILED due to syntactic issues
        mock_validation_result = {
            "is_valid": False,
            "requires_human_review": False,
            "confidence_in_validation": 0.0,
            "rejection_reason": "empty_feedback",
            "review_reason": None,
            "feedback_validation_status": "FAILED",
            "validation_details": {
                "syntactic": {"passed": False, "reason": "empty_feedback"},
                "semantic": None,
                "factual": None,
                "canonical": None,
            },
        }
        
        result = await evaluator.evaluate_and_update_repair(
            mock_record, mock_db, validation_result=mock_validation_result
        )
        
        assert result.repair is False
        assert result.repair_target is None
        assert result.feedback_validation_status == "FAILED"
        assert "Validation FAILED" in result.decision_reason

    @pytest.mark.asyncio
    async def test_critical_failure_semantic_rejected_repair_false(self):
        """When Stage 2 (Semantic) rejects feedback, repair should be False."""
        evaluator = FeedbackSelfEvaluator()
        
        mock_record = self._create_mock_record()
        mock_db = MagicMock()
        
        # Mock validation result - rejected (positive feedback)
        mock_validation_result = {
            "is_valid": False,
            "requires_human_review": False,
            "confidence_in_validation": 0.0,
            "rejection_reason": "positive_feedback_not_a_correction",
            "review_reason": None,
            "feedback_validation_status": "FAILED",
            "validation_details": {
                "syntactic": {"passed": True},
                "semantic": {"requires_review": False, "rejected": True, "reason": "positive_feedback_not_a_correction"},
                "factual": None,
                "canonical": None,
            },
        }
        
        result = await evaluator.evaluate_and_update_repair(
            mock_record, mock_db, validation_result=mock_validation_result
        )
        
        assert result.repair is False
        assert result.repair_target is None
        assert result.feedback_validation_status == "FAILED"
        assert "Validation FAILED" in result.decision_reason

    @pytest.mark.asyncio
    async def test_critical_failure_factual_high_severity_repair_false(self):
        """When Stage 3 (Factual) fails with HIGH severity, repair should be False."""
        evaluator = FeedbackSelfEvaluator()
        
        mock_record = self._create_mock_record()
        mock_db = MagicMock()
        
        # Mock validation result - FAILED due to factual HIGH severity
        mock_validation_result = {
            "is_valid": False,
            "requires_human_review": False,
            "confidence_in_validation": 0.0,
            "rejection_reason": "implausible_nav_value (500000)",
            "review_reason": None,
            "feedback_validation_status": "FAILED",
            "validation_details": {
                "syntactic": {"passed": True},
                "semantic": {"requires_review": False, "rejected": False},
                "factual": {
                    "is_consistent": False,
                    "severity": "HIGH",
                    "reason": "implausible_nav_value (500000)",
                    "dependency_unavailable": False,
                },
                "canonical": None,
            },
        }
        
        result = await evaluator.evaluate_and_update_repair(
            mock_record, mock_db, validation_result=mock_validation_result
        )
        
        assert result.repair is False
        assert result.repair_target is None
        assert result.feedback_validation_status == "FAILED"
        assert "Validation FAILED" in result.decision_reason

    @pytest.mark.asyncio
    async def test_graph_dependency_unavailable_repair_true(self):
        """When Neo4j dependency unavailable, repair should be True with graph target."""
        evaluator = FeedbackSelfEvaluator()
        
        mock_record = self._create_mock_record()
        mock_db = MagicMock()
        
        # Mock validation result - REQUIRES_HUMAN_REVIEW with graph dependency issue
        mock_validation_result = {
            "is_valid": True,
            "requires_human_review": True,
            "confidence_in_validation": 0.8,
            "rejection_reason": None,
            "review_reason": "Neo4j dependency unavailable",
            "feedback_validation_status": "REQUIRES_HUMAN_REVIEW",
            "validation_details": {
                "syntactic": {"passed": True},
                "semantic": {"requires_review": True, "rejected": False},
                "factual": {
                    "is_consistent": True,
                    "severity": None,
                    "dependency_unavailable": True,
                },
                "canonical": None,
            },
        }
        
        result = await evaluator.evaluate_and_update_repair(
            mock_record, mock_db, validation_result=mock_validation_result
        )
        
        assert result.repair is True
        assert result.repair_target == RepairTarget.GRAPH.value
        assert result.feedback_validation_status == "REQUIRES_HUMAN_REVIEW"
        assert "Neo4j dependency unavailable" in result.decision_reason

    @pytest.mark.asyncio
    async def test_factual_stale_data_repair_true(self):
        """When canonical data is stale, repair should be True with graph target."""
        evaluator = FeedbackSelfEvaluator()
        
        mock_record = self._create_mock_record()
        mock_db = MagicMock()
        
        # Mock validation result - REQUIRES_HUMAN_REVIEW with stale data
        mock_validation_result = {
            "is_valid": True,
            "requires_human_review": True,
            "confidence_in_validation": 0.8,
            "rejection_reason": None,
            "review_reason": "Stale canonical data",
            "feedback_validation_status": "REQUIRES_HUMAN_REVIEW",
            "validation_details": {
                "syntactic": {"passed": True},
                "semantic": {"requires_review": True, "rejected": False},
                "factual": {
                    "is_consistent": True,
                    "severity": None,
                    "entity_exists": True,
                    "temporal_valid": False,
                },
                "canonical": None,
            },
        }
        
        result = await evaluator.evaluate_and_update_repair(
            mock_record, mock_db, validation_result=mock_validation_result
        )
        
        assert result.repair is True
        assert result.repair_target == RepairTarget.GRAPH.value
        assert "stale" in result.decision_reason.lower()

    @pytest.mark.asyncio
    async def test_canonical_faiss_dependency_unavailable_repair_true(self):
        """When FAISS dependency unavailable, repair should be True with vector target."""
        evaluator = FeedbackSelfEvaluator()
        
        mock_record = self._create_mock_record()
        mock_db = MagicMock()
        
        # Mock validation result - REQUIRES_HUMAN_REVIEW with FAISS dependency issue
        mock_validation_result = {
            "is_valid": True,
            "requires_human_review": True,
            "confidence_in_validation": 0.8,
            "rejection_reason": None,
            "review_reason": "FAISS dependency unavailable",
            "feedback_validation_status": "REQUIRES_HUMAN_REVIEW",
            "validation_details": {
                "syntactic": {"passed": True},
                "semantic": {"requires_review": True, "rejected": False},
                "factual": {
                    "is_consistent": True,
                    "severity": None,
                    "dependency_unavailable": False,
                },
                "canonical": {
                    "alignment_score": 0.0,
                    "dependency_unavailable": True,
                },
            },
        }
        
        result = await evaluator.evaluate_and_update_repair(
            mock_record, mock_db, validation_result=mock_validation_result
        )
        
        assert result.repair is True
        assert result.repair_target == RepairTarget.VECTOR.value
        assert "FAISS dependency unavailable" in result.decision_reason

    @pytest.mark.asyncio
    async def test_canonical_low_alignment_repair_true(self):
        """When FAISS alignment below threshold, repair should be True with vector target."""
        evaluator = FeedbackSelfEvaluator()
        
        mock_record = self._create_mock_record(root_cause=RootCause.RETRIEVAL)
        mock_db = MagicMock()
        
        # Mock validation result - REQUIRES_HUMAN_REVIEW with low FAISS alignment
        mock_validation_result = {
            "is_valid": True,
            "requires_human_review": True,
            "confidence_in_validation": 0.8,
            "rejection_reason": None,
            "review_reason": "Low canonical alignment",
            "feedback_validation_status": "REQUIRES_HUMAN_REVIEW",
            "validation_details": {
                "syntactic": {"passed": True},
                "semantic": {"requires_review": True, "rejected": False},
                "factual": {
                    "is_consistent": True,
                    "severity": None,
                    "dependency_unavailable": False,
                },
                "canonical": {
                    "alignment_score": 0.55,  # Below threshold 0.70
                    "dependency_unavailable": False,
                    "reason": "Low canonical alignment",
                },
            },
        }
        
        result = await evaluator.evaluate_and_update_repair(
            mock_record, mock_db, validation_result=mock_validation_result
        )
        
        assert result.repair is True
        assert result.repair_target == RepairTarget.VECTOR.value
        assert "Low FAISS alignment" in result.decision_reason

    @pytest.mark.asyncio
    async def test_entity_not_found_in_graph_repair_true(self):
        """When entity not found in Neo4j, repair should be True with graph target."""
        evaluator = FeedbackSelfEvaluator()
        
        mock_record = self._create_mock_record(root_cause=RootCause.GRAPH)
        mock_db = MagicMock()
        
        # Mock validation result - REQUIRES_HUMAN_REVIEW with entity not found
        mock_validation_result = {
            "is_valid": True,
            "requires_human_review": True,
            "confidence_in_validation": 0.8,
            "rejection_reason": None,
            "review_reason": "Entity not found in graph",
            "feedback_validation_status": "REQUIRES_HUMAN_REVIEW",
            "validation_details": {
                "syntactic": {"passed": True},
                "semantic": {"requires_review": True, "rejected": False},
                "factual": {
                    "is_consistent": True,
                    "severity": None,
                    "entity_exists": False,  # Entity not found
                },
                "canonical": None,
            },
        }
        
        result = await evaluator.evaluate_and_update_repair(
            mock_record, mock_db, validation_result=mock_validation_result
        )
        
        assert result.repair is True
        assert result.repair_target == RepairTarget.GRAPH.value
        assert "Entity not found" in result.decision_reason

    @pytest.mark.asyncio
    async def test_no_data_issues_repair_false_await_human_review(self):
        """When REQUIRES_HUMAN_REVIEW but no data issues, repair should be False."""
        evaluator = FeedbackSelfEvaluator()
        
        mock_record = self._create_mock_record(root_cause=RootCause.MODEL)
        mock_db = MagicMock()
        
        # Mock validation result - REQUIRES_HUMAN_REVIEW with subjective verdict
        # No data source issues
        mock_validation_result = {
            "is_valid": True,
            "requires_human_review": True,
            "confidence_in_validation": 0.8,
            "rejection_reason": None,
            "review_reason": "adjudication_subjective",
            "feedback_validation_status": "REQUIRES_HUMAN_REVIEW",
            "validation_details": {
                "syntactic": {"passed": True},
                "semantic": {
                    "requires_review": True,
                    "rejected": False,
                    "reason": "adjudication_subjective",
                },
                "factual": {
                    "is_consistent": True,
                    "severity": None,
                    "dependency_unavailable": False,
                },
                "canonical": {
                    "alignment_score": 0.85,  # Above threshold
                    "dependency_unavailable": False,
                },
            },
        }
        
        result = await evaluator.evaluate_and_update_repair(
            mock_record, mock_db, validation_result=mock_validation_result
        )
        
        assert result.repair is False
        assert result.repair_target is None
        assert "human review" in result.decision_reason.lower()

    @pytest.mark.asyncio
    async def test_generic_entity_repair_true(self):
        """When generic entity (fund, scheme, etc.) detected, repair should be True."""
        evaluator = FeedbackSelfEvaluator()
        
        mock_record = self._create_mock_record(root_cause=RootCause.GRAPH)
        mock_db = MagicMock()
        
        # Mock validation result - REQUIRES_HUMAN_REVIEW with generic entity
        mock_validation_result = {
            "is_valid": True,
            "requires_human_review": True,
            "confidence_in_validation": 0.8,
            "rejection_reason": None,
            "review_reason": "Generic entity",
            "feedback_validation_status": "REQUIRES_HUMAN_REVIEW",
            "validation_details": {
                "syntactic": {"passed": True},
                "semantic": {"requires_review": True, "rejected": False},
                "factual": {
                    "is_consistent": True,
                    "severity": None,
                    "entity_exists": False,  # Generic/unknown entity
                },
                "canonical": None,
            },
        }
        
        result = await evaluator.evaluate_and_update_repair(
            mock_record, mock_db, validation_result=mock_validation_result
        )
        
        assert result.repair is True
        assert result.repair_target == RepairTarget.GRAPH.value
        assert "Generic" in result.decision_reason or "Entity not found" in result.decision_reason

    @pytest.mark.asyncio
    async def test_missing_or_generic_entity_reason_and_null_alignment_safe(self):
        """Explicit missing_or_generic_entity reason and null alignment_score are handled safely."""
        evaluator = FeedbackSelfEvaluator()
        mock_record = self._create_mock_record(root_cause=RootCause.GRAPH)
        mock_db = MagicMock()

        mock_validation_result = {
            "is_valid": True,
            "requires_human_review": True,
            "confidence_in_validation": 0.8,
            "rejection_reason": None,
            "review_reason": "missing_or_generic_entity",
            "feedback_validation_status": "REQUIRES_HUMAN_REVIEW",
            "validation_details": {
                "syntactic": {"passed": True},
                "semantic": {"requires_review": True, "rejected": False},
                "factual": {
                    "is_consistent": False,
                    "severity": "MEDIUM",
                    "reason": "missing_or_generic_entity",
                    "entity_exists": False,
                },
                "canonical": {"alignment_score": None, "dependency_unavailable": False},
            },
        }

        result = await evaluator.evaluate_and_update_repair(
            mock_record, mock_db, validation_result=mock_validation_result
        )

        assert result.repair is True
        assert result.repair_target == RepairTarget.GRAPH.value
        assert "Missing/generic entity" in result.decision_reason

    @pytest.mark.asyncio
    async def test_passive_automatic_tier1a_numeric_failure_captures_rule_and_skips_empty_feedback(self):
        """Passive automatic evaluation traces Step 7 Tier 1A numeric failure instead of failing on empty_feedback."""
        evaluator = FeedbackSelfEvaluator()
        mock_record = self._create_mock_record(response_id="resp_1fd7aaa7-41a", root_cause="data_staleness")
        mock_record.entry_route = "automatic"
        mock_record.severity = "high"
        mock_record.feedback_ref = None
        mock_record.semantic_results = None
        mock_record.llm_evaluation = None
        mock_record.deterministic_results = [
            {
                "rule_id": "C03_NUMERIC_ACCURACY",
                "rule_name": "Numeric Accuracy",
                "verdict": "FAIL",
                "explanation": "Numeric mismatch detected: 5 values deviate from source",
                "evidence": {
                    "mismatches": [
                        {"response_value": 12.5, "source_value": 10.0, "deviation_pct": 0.25}
                    ],
                    "threshold_pct": 0.05,
                },
            },
            {
                "rule_id": "C02_SOURCE_CURRENCY",
                "verdict": "PASS",
                "explanation": "Source data is current",
            },
        ]

        result = await evaluator.evaluate_and_update_repair(mock_record, db=None)

        assert result.repair is False
        assert result.repair_target is None
        assert result.feedback_validation_status == "FAILED"
        assert result.validation_result["failed_stage"] == "tier1a_rules"
        assert "Step 7 / Tier 1A Deterministic Rules (C03_NUMERIC_ACCURACY)" in result.decision_reason
        assert "Numeric mismatch detected: 5 values deviate from source" in result.decision_reason
        assert "empty_feedback" not in result.decision_reason

    @pytest.mark.asyncio
    async def test_passive_automatic_tier2_and_tier3_failures_and_warnings(self):
        """Passive automatic evaluation surfaces Tier 2 NLI contradictions and Tier 3 LLM findings."""
        evaluator = FeedbackSelfEvaluator()

        # Tier 2 NLI contradiction failure
        tier2_record = self._create_mock_record(response_id="resp_tier2", root_cause="hallucination")
        tier2_record.entry_route = "automatic"
        tier2_record.severity = "medium"
        tier2_record.feedback_ref = None
        tier2_record.deterministic_results = None
        tier2_record.semantic_results = {"label": "contradiction", "verdict": "fail", "confidence": 0.91}
        tier2_record.llm_evaluation = None

        tier2_res = await evaluator.evaluate_and_update_repair(tier2_record, db=None)
        assert tier2_res.feedback_validation_status == "FAILED"
        assert tier2_res.repair is False
        assert tier2_res.validation_result["failed_stage"] == "tier2_nli"
        assert "Step 7 / Tier 2 NLI Semantic Alignment failed" in tier2_res.decision_reason
        assert "0.91" in tier2_res.decision_reason

        # Tier 3 LLM Judge HIGH failure
        tier3_fail_record = self._create_mock_record(response_id="resp_tier3_fail", root_cause="compliance")
        tier3_fail_record.entry_route = "automatic"
        tier3_fail_record.severity = "high"
        tier3_fail_record.feedback_ref = None
        tier3_fail_record.deterministic_results = None
        tier3_fail_record.semantic_results = None
        tier3_fail_record.llm_evaluation = {
            "severity": "HIGH",
            "verdict": "fail",
            "explanation": "Response omits mandatory SEBI disclaimer",
            "issues": ["missing_disclaimer"],
        }

        tier3_fail_res = await evaluator.evaluate_and_update_repair(tier3_fail_record, db=None)
        assert tier3_fail_res.feedback_validation_status == "FAILED"
        assert tier3_fail_res.repair is False
        assert tier3_fail_res.validation_result["failed_stage"] == "tier3_llm_judge"
        assert "Step 7 / Tier 3 LLM Judge (severity=HIGH) failed" in tier3_fail_res.decision_reason
        assert "Response omits mandatory SEBI disclaimer" in tier3_fail_res.decision_reason

        # Tier 3 LLM Judge MEDIUM warning -> human review
        tier3_warn_record = self._create_mock_record(response_id="resp_tier3_warn", root_cause="ambiguity")
        tier3_warn_record.entry_route = "automatic"
        tier3_warn_record.severity = "medium"
        tier3_warn_record.feedback_ref = None
        tier3_warn_record.deterministic_results = None
        tier3_warn_record.semantic_results = None
        tier3_warn_record.llm_evaluation = {
            "severity": "MEDIUM",
            "verdict": "warn",
            "explanation": "Ambiguous exit load phrasing",
        }

        tier3_warn_res = await evaluator.evaluate_and_update_repair(tier3_warn_record, db=None)
        assert tier3_warn_res.feedback_validation_status == "REQUIRES_HUMAN_REVIEW"
        assert tier3_warn_res.repair is False
        assert tier3_warn_res.validation_result["requires_human_review"] is True
        assert "Step 7 / Tier 3 LLM Judge (severity=MEDIUM) flagged review" in tier3_warn_res.decision_reason
        assert "Ambiguous exit load phrasing" in tier3_warn_res.decision_reason

    @pytest.mark.asyncio
    async def test_passive_automatic_idle_and_passing_rules_validated(self):
        """Clean passive automatic evaluations pass without emitting false empty_feedback errors."""
        evaluator = FeedbackSelfEvaluator()

        clean_record = self._create_mock_record(response_id="resp_clean", root_cause=None)
        clean_record.entry_route = "automatic"
        clean_record.severity = None
        clean_record.feedback_ref = None
        clean_record.semantic_results = None
        clean_record.llm_evaluation = None
        clean_record.deterministic_results = [{"rule_id": "C03_NUMERIC_ACCURACY", "verdict": "PASS"}]

        clean_res = await evaluator.evaluate_and_update_repair(clean_record, db=None)
        assert clean_res.feedback_validation_status == "VALIDATED"
        assert clean_res.repair is False
        assert "Passive automatic evaluation passed" in clean_res.decision_reason
        assert "empty_feedback" not in clean_res.decision_reason

        idle_record = self._create_mock_record(response_id="resp_idle", root_cause=None)
        idle_record.entry_route = "automatic"
        idle_record.severity = None
        idle_record.feedback_ref = None
        idle_record.deterministic_results = None
        idle_record.semantic_results = None
        idle_record.llm_evaluation = None

        idle_res = await evaluator.evaluate_and_update_repair(idle_record, db=None)
        assert idle_res.feedback_validation_status == "VALIDATED"
        assert idle_res.repair is False
        assert "no Step 7 evaluation failures" in idle_res.decision_reason
        assert "empty_feedback" not in idle_res.decision_reason

    @pytest.mark.asyncio
    async def test_critical_failure_missing_rejection_reason_infers_stage_and_avoids_unknown(self):
        """Missing rejection_reason never falls back to 'Unknown reason'; infers stage or Tier 1A context."""
        evaluator = FeedbackSelfEvaluator()

        # Stage 1 inferred from validation_details
        rec1 = self._create_mock_record(response_id="resp_stage1", root_cause="knowledge")
        rec1.severity = None
        rec1.deterministic_results = None
        rec1.semantic_results = None
        rec1.llm_evaluation = None
        val1 = {
            "is_valid": False,
            "requires_human_review": False,
            "rejection_reason": None,
            "feedback_validation_status": "FAILED",
            "validation_details": {
                "syntactic": {
                    "passed": False,
                    "reason": "no_correction_claim_extracted",
                    "details": "No correction intent detected",
                },
                "semantic": {},
                "factual": {},
                "canonical": {},
            },
        }
        res1 = await evaluator.evaluate_and_update_repair(rec1, MagicMock(), validation_result=val1)
        assert res1.repair is False
        assert "Validation FAILED at Stage 1 (Syntactic): no_correction_claim_extracted" in res1.decision_reason
        assert "No correction intent detected" in res1.decision_reason
        assert "Unknown reason" not in res1.decision_reason

        # Stage 2 rejected without reason + Tier 1A fallback
        rec2 = self._create_mock_record(response_id="resp_stage2_fallback", root_cause="hallucination")
        rec2.severity = "high"
        rec2.semantic_results = None
        rec2.llm_evaluation = None
        rec2.deterministic_results = [
            {
                "rule_id": "F06_CITATION_INTEGRITY",
                "verdict": "FAIL",
                "explanation": "Broken citation reference",
            }
        ]
        val2 = {
            "is_valid": False,
            "requires_human_review": False,
            "rejection_reason": None,
            "feedback_validation_status": "FAILED",
            "validation_details": {
                "syntactic": {"passed": True},
                "semantic": {"rejected": True, "reason": None},
                "factual": {},
                "canonical": {},
            },
        }
        res2 = await evaluator.evaluate_and_update_repair(rec2, None, validation_result=val2)
        assert res2.repair is False
        assert "F06_CITATION_INTEGRITY" in res2.decision_reason
        assert "Broken citation reference" in res2.decision_reason
        assert "Unknown reason" not in res2.decision_reason

        # Stage 2 rejected with no Tier 1A findings still reports stage + upstream context
        rec3 = self._create_mock_record(response_id="resp_stage2_empty", root_cause="hallucination")
        rec3.severity = "high"
        rec3.deterministic_results = None
        rec3.semantic_results = None
        rec3.llm_evaluation = None
        res3 = await evaluator.evaluate_and_update_repair(rec3, None, validation_result=val2)
        assert "Validation FAILED at Stage 2 (Semantic)" in res3.decision_reason
        assert "root_cause=hallucination" in res3.decision_reason
        assert "Unknown reason" not in res3.decision_reason

    @pytest.mark.asyncio
    async def test_requires_review_preserves_semantic_stage2_and_multi_stage_reasons(self):
        """REQUIRES_HUMAN_REVIEW surfaces Stage 2 semantic reasons and multiple stage dependency issues."""
        evaluator = FeedbackSelfEvaluator()
        mock_db = MagicMock()

        # Stage 2 review reason preserved even when repair=False
        rec_sem = self._create_mock_record(response_id="resp_sem_rev")
        rec_sem.severity = None
        rec_sem.deterministic_results = None
        rec_sem.semantic_results = None
        rec_sem.llm_evaluation = None
        val_sem = {
            "is_valid": True,
            "requires_human_review": True,
            "review_reason": "low_query_context_alignment",
            "feedback_validation_status": "REQUIRES_HUMAN_REVIEW",
            "validation_details": {
                "syntactic": {"passed": True},
                "semantic": {
                    "requires_review": True,
                    "rejected": False,
                    "reason": "low_query_context_alignment",
                    "query_alignment_score": 0.12,
                    "details": "Feedback references unrelated scheme",
                },
                "factual": {"entity_exists": True, "temporal_valid": True, "dependency_unavailable": False},
                "canonical": {"alignment_score": 0.90, "dependency_unavailable": False},
            },
        }
        res_sem = await evaluator.evaluate_and_update_repair(rec_sem, mock_db, validation_result=val_sem)
        assert res_sem.repair is False
        assert "Stage 2 (Semantic): low_query_context_alignment (query_alignment_score=0.12)" in res_sem.decision_reason
        assert "Feedback references unrelated scheme" in res_sem.decision_reason
        assert "Requires human review - no automatic repair trigger" in res_sem.decision_reason

        # Multi-stage Neo4j + FAISS dependency unavailable both reported
        rec_multi = self._create_mock_record(response_id="resp_multi_dep")
        rec_multi.severity = None
        rec_multi.deterministic_results = None
        rec_multi.semantic_results = None
        rec_multi.llm_evaluation = None
        val_multi = {
            "is_valid": True,
            "requires_human_review": True,
            "feedback_validation_status": "REQUIRES_HUMAN_REVIEW",
            "validation_details": {
                "syntactic": {"passed": True},
                "semantic": {"requires_review": False, "rejected": False},
                "factual": {"dependency_unavailable": True, "details": "Neo4j timeout"},
                "canonical": {"dependency_unavailable": True, "alignment_score": None, "details": "FAISS index missing"},
            },
        }
        res_multi = await evaluator.evaluate_and_update_repair(rec_multi, mock_db, validation_result=val_multi)
        assert res_multi.repair is True
        assert res_multi.repair_target == RepairTarget.GRAPH.value
        assert "Stage 3 (Factual): Neo4j dependency unavailable" in res_multi.decision_reason
        assert "Stage 4 (Canonical): FAISS dependency unavailable" in res_multi.decision_reason

    @pytest.mark.asyncio
    async def test_dissatisfaction_converted_source_text_extracted_instead_of_empty_feedback(self):
        """Converted dissatisfaction records read source_text instead of failing at Stage 1 with empty_feedback."""
        evaluator = FeedbackSelfEvaluator()
        mock_record = self._create_mock_record(response_id="resp_converted", root_cause="knowledge")
        mock_record.entry_route = "automatic"
        mock_record.feedback_ref = None
        mock_record.dissatisfaction_evidence_json = {
            "trigger": "negative_followup",
            "source_text": "Your expense ratio for HDFC Top 100 is wrong, it should be 1.05% not 1.85%",
            "query_text": "What is the expense ratio of HDFC Top 100?",
            "response_text": "The expense ratio is 1.85%.",
        }

        ctx = evaluator._validator._gather_context(mock_record, db=None)
        assert ctx["feedback_text"] == "Your expense ratio for HDFC Top 100 is wrong, it should be 1.05% not 1.85%"

        syntax_res = await evaluator._validator._validate_syntax(mock_record, db=None, ctx=ctx)
        assert syntax_res.reason != "empty_feedback"

    def test_validation_package_exports_validator_and_self_evaluator(self):
        """app.validation.__all__ keeps FeedbackValidator alongside self-evaluator exports."""
        import app.validation as validation_pkg

        assert "FeedbackValidator" in validation_pkg.__all__
        assert "FeedbackSelfEvaluator" in validation_pkg.__all__
        assert hasattr(validation_pkg, "FeedbackValidator")
        assert hasattr(validation_pkg, "FeedbackSelfEvaluator")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
