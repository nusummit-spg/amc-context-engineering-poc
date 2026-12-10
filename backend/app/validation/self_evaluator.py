# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
#
# Author: NuSummit Developers
#
# ===========================================================================
"""
self_evaluator.py
=================
Self-evaluation service for passive feedback validation.
Determines if repair should be triggered based on validation outcome severity.

Decision Rules:
- CRITICAL failures (is_valid=False) → repair=False, feedback REJECTED
- Non-critical failures (dependency issues, low FAISS alignment) → repair=True
- VALIDATED → repair=False, no repair needed
- REQUIRES_HUMAN_REVIEW (no data issues) → repair=False, await human judgment
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional

from sqlalchemy.orm import Session

from app.schemas.models import LifecycleStatus, RepairTarget
from app.schemas.unified_evaluation_records_table import UnifiedEvaluationRecord
from app.validation.feedback_validator import (
    CANONICAL_ALIGNMENT_THRESHOLD,
    get_feedback_validator,
    validate_feedback_correctness,
)

logger = __import__("logging").getLogger("app.validation.self_evaluator")


@dataclass
class SelfEvaluationResult:
    """Result of self-evaluation decision."""
    repair: bool
    repair_target: Optional[str]
    validation_result: Dict[str, Any]
    decision_reason: str
    feedback_validation_status: str


class FeedbackSelfEvaluator:
    """
    Self-evaluation service that determines repair action based on validation outcomes.
    
    Critical failures (is_valid=False) → REJECTED, repair=False
    Non-critical failures (data issues) → OPEN/REPAIR, repair=True
    Validated feedback → RESOLVED, repair=False
    Requires review (no data issues) → REVIEW, repair=False
    """

    def __init__(self) -> None:
        self._validator = get_feedback_validator()

    async def evaluate_and_update_repair(
        self,
        record: UnifiedEvaluationRecord,
        db: Optional[Session] = None,
        validation_result: Optional[Dict[str, Any]] = None,
    ) -> SelfEvaluationResult:
        """Run validation and determine repair flag based on failure severity.

        Args:
            record: UnifiedEvaluationRecord with feedback data
            db: Database session (optional)
            validation_result: Optional pre-computed validation result for testing

        Returns:
            SelfEvaluationResult with repair decision and validation details
        """
        # Run full validation if not provided (for production use)
        if validation_result is None:
            validation_result = await validate_feedback_correctness(record, db)
        
        # Extract all stage results with safe defaults
        details = validation_result.get("validation_details", {})
        syntactic = details.get("syntactic", {}) or {}
        semantic = details.get("semantic", {}) or {}
        factual = details.get("factual", {}) or {}
        canonical = details.get("canonical", {}) or {}
        
        # Extract values with defaults
        is_valid = validation_result.get("is_valid", True)
        requires_review = validation_result.get("requires_human_review", False)
        validation_status = validation_result.get("feedback_validation_status", "UNKNOWN")
        rejection_reason = validation_result.get("rejection_reason")
        
        # Default result
        should_repair = False
        repair_target = None
        decision_reason = []
        
        # CRITICAL: Any failed stage = REJECTED (repair=False)
        if not is_valid:
            decision_reason.append(f"Validation FAILED: {rejection_reason or 'Unknown reason'}")
            # Check if failure was due to data source dependency issues
            factual_dep = factual.get("dependency_unavailable", False)
            canonical_dep = canonical.get("dependency_unavailable", False)
            
            if factual_dep:
                decision_reason.append("Neo4j dependency unavailable during factual check")
            if canonical_dep:
                decision_reason.append("FAISS dependency unavailable during canonical check")
        
        # NON-CRITICAL: Requires review - check for data issues that repair can fix
        elif requires_review:
            # Check factual stage for Neo4j issues
            if factual.get("dependency_unavailable"):
                should_repair = True
                repair_target = RepairTarget.GRAPH.value
                decision_reason.append("Neo4j dependency unavailable - graph repair needed")
            
            # Check canonical stage for FAISS issues
            elif canonical.get("dependency_unavailable"):
                should_repair = True
                repair_target = RepairTarget.VECTOR.value
                decision_reason.append("FAISS dependency unavailable - vector repair needed")
            
            # Check canonical alignment score (below threshold means data mismatch)
            elif canonical.get("alignment_score", 1.0) < CANONICAL_ALIGNMENT_THRESHOLD:
                should_repair = True
                repair_target = RepairTarget.VECTOR.value
                alignment_score = canonical.get("alignment_score", 0.0)
                decision_reason.append(
                    f"Low FAISS alignment score ({alignment_score:.2f}) - vector update needed"
                )
            
            # Check factual stage for entity issues (not found, stale, generic)
            elif factual.get("entity_exists") == False:
                should_repair = True
                repair_target = RepairTarget.GRAPH.value
                decision_reason.append("Entity not found in graph - graph repair needed")
            
            elif factual.get("temporal_valid") == False:
                should_repair = True
                repair_target = RepairTarget.GRAPH.value
                decision_reason.append("Canonical data is stale - graph update needed")
            
            # Generic entity issue - requires graph repair to add specific entity
            elif factual.get("entity_exists") == False:
                should_repair = True
                repair_target = RepairTarget.GRAPH.value
                decision_reason.append("Missing/generic entity - graph repair needed")
            
            else:
                decision_reason.append("Requires human review - no automatic repair trigger")
        
        else:
            # VALIDATED - no repair needed
            decision_reason.append("Validation passed - no repair needed")
        
        # Build reason string
        reason_str = "; ".join(decision_reason) if decision_reason else "No issues detected"
        
        logger.info(
            "[SELF_EVALUATION] response_id=%s repair=%s target=%s status=%s reason=%s",
            record.response_id,
            should_repair,
            repair_target,
            validation_status,
            reason_str,
        )
        
        return SelfEvaluationResult(
            repair=should_repair,
            repair_target=repair_target,
            validation_result=validation_result,
            decision_reason=reason_str,
            feedback_validation_status=validation_status,
        )


# Singleton instance
_self_evaluator: Optional[FeedbackSelfEvaluator] = None


def get_self_evaluator() -> FeedbackSelfEvaluator:
    """Get or create the FeedbackSelfEvaluator singleton."""
    global _self_evaluator
    if _self_evaluator is None:
        _self_evaluator = FeedbackSelfEvaluator()
    return _self_evaluator


async def evaluate_feedback_and_update_repair(
    record: UnifiedEvaluationRecord,
    db: Optional[Session] = None,
) -> SelfEvaluationResult:
    """Public helper to run self-evaluation and update repair flag.

    Args:
        record: UnifiedEvaluationRecord with feedback data
        db: Database session (optional)

    Returns:
        SelfEvaluationResult with repair decision
    """
    evaluator = get_self_evaluator()
    return await evaluator.evaluate_and_update_repair(record, db)
