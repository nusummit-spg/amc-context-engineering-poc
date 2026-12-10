# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
#
# Author: NuSummit Developers
#
# ===========================================================================
"""Validation package for feedback correctness, ground-truth checks, and telemetry."""

from app.validation.confidence_auditor import audit_confidence_score
from app.validation.feedback_validator import (
    CANONICAL_ALIGNMENT_THRESHOLD,
    CanonicalCrossRefResult,
    FactualConsistencyResult,
    FeedbackValidator,
    SemanticValidationResult,
    SyntacticValidationResult,
    get_feedback_validator,
    validate_feedback_correctness,
)
from app.validation.ground_truth_validator import (
    ALIGNMENT_THRESHOLD,
    ALLOWED_ATTRIBUTES_BY_ENTITY_TYPE,
    ALL_ALLOWED_ATTRIBUTES,
    compute_value_similarity,
    cross_reference_canonical_graph,
    fetch_canonical_entity,
    is_attribute_valid_for_entity,
    is_safe_attribute_name,
)
from app.validation.metrics import ValidationMetricsCollector, get_validation_metrics
from app.validation.self_evaluator import (
    FeedbackSelfEvaluator,
    SelfEvaluationResult,
    evaluate_feedback_and_update_repair,
    get_self_evaluator,
)

__all__ = [
    "ALIGNMENT_THRESHOLD",
    "ALL_ALLOWED_ATTRIBUTES",
    "ALLOWED_ATTRIBUTES_BY_ENTITY_TYPE",
    "CANONICAL_ALIGNMENT_THRESHOLD",
    "CanonicalCrossRefResult",
    "FeedbackSelfEvaluator",
    "FeedbackValidator",
    "FactualConsistencyResult",
    "SelfEvaluationResult",
    "SemanticValidationResult",
    "SyntacticValidationResult",
    "ValidationMetricsCollector",
    "audit_confidence_score",
    "compute_value_similarity",
    "cross_reference_canonical_graph",
    "evaluate_feedback_and_update_repair",
    "fetch_canonical_entity",
    "get_feedback_validator",
    "get_self_evaluator",
    "get_validation_metrics",
    "is_attribute_valid_for_entity",
    "is_safe_attribute_name",
    "validate_feedback_correctness",
]
