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

    def test_validation_package_exports_validator_and_self_evaluator(self):
        """app.validation.__all__ keeps FeedbackValidator alongside self-evaluator exports."""
        import app.validation as validation_pkg

        assert "FeedbackValidator" in validation_pkg.__all__
        assert "FeedbackSelfEvaluator" in validation_pkg.__all__
        assert hasattr(validation_pkg, "FeedbackValidator")
        assert hasattr(validation_pkg, "FeedbackSelfEvaluator")


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
