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
Determines if repair should be triggered based on validation outcome severity,
and traces actual execution/validation stages to capture genuine failure reasons.

Decision Rules:
- CRITICAL failures (is_valid=False) → repair=False, feedback REJECTED
- Non-critical failures (dependency issues, low FAISS alignment) → repair=True
- VALIDATED → repair=False, no repair needed
- REQUIRES_HUMAN_REVIEW (no data issues) → repair=False, await human judgment
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.schemas.models import RepairTarget
from app.schemas.unified_evaluation_records_table import UnifiedEvaluationRecord
from app.validation.feedback_validator import (
    CANONICAL_ALIGNMENT_THRESHOLD,
    get_feedback_validator,
    validate_feedback_correctness,
)
from app.validation.remediation_planner import plan_passive_automatic_remediation

logger = logging.getLogger("app.validation.self_evaluator")

_STAGE_LABELS: Dict[str, str] = {
    "precheck": "Precheck",
    "syntactic": "Stage 1 (Syntactic)",
    "semantic": "Stage 2 (Semantic)",
    "factual": "Stage 3 (Factual)",
    "canonical": "Stage 4 (Canonical)",
}

_NEGATIVE_TELEMETRY_CATEGORIES = {"auto_compliance_issue", "auto_low_quality"}


def _enum_str(val: Any) -> str:
    """Normalize Enum or string values to lowercase stripped text."""
    if val is None:
        return ""
    return str(val.value if hasattr(val, "value") else val).strip().lower()


def _parse_json_field(val: Any) -> Any:
    """Safely parse JSON string payloads returned from ORM or test doubles."""
    if isinstance(val, str):
        stripped = val.strip()
        if not stripped or stripped == "null":
            return None
        try:
            return json.loads(stripped)
        except Exception:
            return None
    return val


def _format_rule_evidence(evidence: Any) -> str:
    """Format concise, actionable evidence details from a failed Tier 1A rule."""
    if not isinstance(evidence, dict) or not evidence:
        return ""

    mismatches = evidence.get("mismatches")
    if isinstance(mismatches, list) and mismatches:
        samples = []
        for m in mismatches[:2]:
            if not isinstance(m, dict):
                continue
            dev_pct = m.get("deviation_pct")
            dev_str = f" ({float(dev_pct) * 100:.1f}% dev)" if dev_pct is not None else ""
            samples.append(f"{m.get('response_value')} vs source {m.get('source_value')}{dev_str}")
        threshold = evidence.get("threshold_pct")
        thresh_str = f"; threshold {float(threshold) * 100:.1f}%" if threshold is not None else ""
        if samples:
            suffix = ", ..." if len(mismatches) > 2 else ""
            return f" (e.g., {', '.join(samples)}{suffix}{thresh_str})"

    if evidence.get("source_age_days") is not None:
        return f" (age={evidence['source_age_days']}d, limit={evidence.get('threshold_days')}d)"

    if evidence.get("broken_citations"):
        return f" (broken_citations={evidence['broken_citations']})"

    return ""


def _append_detail_if_new(base: str, detail: Optional[str]) -> str:
    """Attach stage details only when non-empty and not already represented."""
    if not detail:
        return base
    clean_detail = str(detail).strip()
    if not clean_detail or clean_detail.lower() in base.lower():
        return base
    return f"{base} — {clean_detail}"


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

    def _lookup_feedback_telemetry(
        self,
        record: UnifiedEvaluationRecord,
        db: Optional[Session],
    ) -> Dict[str, Any]:
        """Fetch automated telemetry fields from ResponseFeedback if available."""
        if db is None:
            return {}
        try:
            from app.schemas.response_feedback_table import ResponseFeedback

            fb_ref = getattr(record, "feedback_ref", None)
            fb_row = None
            if fb_ref:
                fb_row = db.query(ResponseFeedback).filter(ResponseFeedback.feedback_id == fb_ref).first()
            if not fb_row:
                fb_row = db.query(ResponseFeedback).filter(ResponseFeedback.response_id == record.response_id).first()
            if fb_row:
                return {
                    "automated_category": getattr(fb_row, "automated_category", None),
                    "automated_confidence": getattr(fb_row, "automated_confidence", None),
                    "root_cause": getattr(fb_row, "root_cause", None),
                }
        except Exception as exc:
            logger.debug("Self-evaluator ResponseFeedback lookup notice: %s", exc)
        return {}

    def _extract_tiered_evaluation_findings(
        self,
        record: UnifiedEvaluationRecord,
        db: Optional[Session] = None,
    ) -> Dict[str, Any]:
        """Trace actual Step 1-7 pipeline outputs persisted on the record."""
        det_results = _parse_json_field(getattr(record, "deterministic_results", None))
        sem_results = _parse_json_field(getattr(record, "semantic_results", None))
        llm_eval = _parse_json_field(getattr(record, "llm_evaluation", None))
        adjudication_verdict = _enum_str(getattr(record, "adjudication_verdict", None))
        root_cause = _enum_str(getattr(record, "root_cause", None))
        severity = _enum_str(getattr(record, "severity", None))
        telemetry = self._lookup_feedback_telemetry(record, db)

        tier1a_failures: List[str] = []
        tier1a_errors: List[str] = []
        tier1a_staleness_failures: List[str] = []
        tier1a_runtime_failures: List[str] = []
        tier1a_counts: Dict[str, int] = {"pass": 0, "fail": 0, "inconclusive": 0}
        if isinstance(det_results, list):
            for rule in det_results:
                if not isinstance(rule, dict):
                    continue
                if rule.get("error"):
                    err_msg = f"Step 7 / Tier 1A Deterministic Rules error: {rule['error']}"
                    tier1a_failures.append(err_msg)
                    tier1a_errors.append(err_msg)
                    tier1a_counts["fail"] += 1
                    continue
                verdict = _enum_str(rule.get("verdict"))
                if verdict == "fail":
                    tier1a_counts["fail"] += 1
                    rule_id = rule.get("rule_id") or rule.get("rule_name") or "UNKNOWN_RULE"
                    expl = str(rule.get("explanation") or "Deterministic rule failed").strip()
                    ev_suffix = _format_rule_evidence(rule.get("evidence"))
                    fail_msg = f"Step 7 / Tier 1A Deterministic Rules ({rule_id}) failed: {expl}{ev_suffix}"
                    tier1a_failures.append(fail_msg)
                    if str(rule_id).upper() == "C02_SOURCE_CURRENCY":
                        tier1a_staleness_failures.append(fail_msg)
                    else:
                        tier1a_runtime_failures.append(fail_msg)
                elif verdict == "pass":
                    tier1a_counts["pass"] += 1
                elif verdict:
                    tier1a_counts["inconclusive"] += 1

        tier2_failures: List[str] = []
        if isinstance(sem_results, dict):
            label = _enum_str(sem_results.get("label"))
            sem_verdict = _enum_str(sem_results.get("verdict"))
            sem_conf = sem_results.get("confidence")
            if label == "contradiction" or sem_verdict == "fail":
                conf_str = f" (confidence={float(sem_conf):.2f})" if sem_conf is not None else ""
                tier2_failures.append(
                    f"Step 7 / Tier 2 NLI Semantic Alignment failed: semantic contradiction detected{conf_str}"
                )

        tier3_failures: List[str] = []
        tier3_warnings: List[str] = []
        if isinstance(llm_eval, dict):
            llm_sev = str(llm_eval.get("severity") or "").strip().upper()
            llm_verdict = _enum_str(llm_eval.get("verdict"))
            llm_expl = str(llm_eval.get("explanation") or "").strip()
            issues = llm_eval.get("issues")
            issue_str = f"; issues={issues}" if issues else ""
            if llm_sev in ("HIGH", "CRITICAL", "FAIL") or llm_verdict == "fail":
                detail = llm_expl or "LLM judge flagged critical/high severity failure"
                tier3_failures.append(
                    f"Step 7 / Tier 3 LLM Judge (severity={llm_sev or 'FAIL'}) failed: {detail}{issue_str}"
                )
            elif llm_sev in ("MEDIUM", "WARN", "WARNING") or llm_verdict == "warn":
                detail = llm_expl or "LLM judge flagged warning requiring review"
                tier3_warnings.append(
                    f"Step 7 / Tier 3 LLM Judge (severity={llm_sev or 'WARN'}) flagged review: {detail}{issue_str}"
                )

        return {
            "tier1a_failures": tier1a_failures,
            "tier1a_errors": tier1a_errors,
            "tier1a_staleness_failures": tier1a_staleness_failures,
            "tier1a_runtime_failures": tier1a_runtime_failures,
            "tier1a_counts": tier1a_counts,
            "has_deterministic": isinstance(det_results, list) and len(det_results) > 0,
            "tier2_failures": tier2_failures,
            "tier3_failures": tier3_failures,
            "tier3_warnings": tier3_warnings,
            "adjudication_verdict": adjudication_verdict,
            "root_cause": root_cause,
            "severity": severity,
            "automated_category": telemetry.get("automated_category"),
            "automated_confidence": telemetry.get("automated_confidence"),
        }

    def _evaluate_passive_automatic(
        self,
        record: UnifiedEvaluationRecord,
        db: Optional[Session],
    ) -> SelfEvaluationResult:
        """Evaluate passive automatic records without falsely failing on empty_feedback."""
        findings = self._extract_tiered_evaluation_findings(record, db)
        all_failures = (
            findings["tier1a_failures"]
            + findings["tier2_failures"]
            + findings["tier3_failures"]
        )
        root_cause = findings["root_cause"]
        severity = findings["severity"]
        adj_verdict = findings["adjudication_verdict"]
        auto_cat = findings["automated_category"]
        auto_conf = findings["automated_confidence"]

        upstream_ctx = []
        if root_cause:
            upstream_ctx.append(f"root_cause={root_cause}")
        if severity:
            upstream_ctx.append(f"severity={severity}")
        upstream_str = f"upstream diagnosis ({', '.join(upstream_ctx)})" if upstream_ctx else ""

        plan = plan_passive_automatic_remediation(
            response_id=record.response_id,
            findings=findings,
            db=db,
        )
        should_repair = plan.repair
        repair_target = plan.repair_target
        reasons: List[str] = []

        if all_failures or adj_verdict == "invalid":
            validation_status = "FAILED"
            is_valid = False
            requires_review = False
            reasons.extend(all_failures)
            if adj_verdict == "invalid" and not all_failures:
                reasons.append(
                    f"Step 7 / Adjudication failed: verdict=invalid"
                    + (f" ({', '.join(upstream_ctx)})" if upstream_ctx else "")
                )
            elif upstream_str:
                reasons.append(upstream_str)
            reasons.append(f"remediation={plan.action}")
            if plan.notes:
                reasons.append(plan.notes)
            reasons.append("no human correction claim in passive automatic evaluation")
            rejection_reason = all_failures[0] if all_failures else f"adjudication_{adj_verdict}"
            review_reason = None

        elif findings["tier3_warnings"] or adj_verdict in (
            "partially_valid",
            "insufficient_evidence",
            "subjective",
        ) or auto_cat in _NEGATIVE_TELEMETRY_CATEGORIES:
            validation_status = "REQUIRES_HUMAN_REVIEW"
            is_valid = True
            requires_review = True
            reasons.extend(findings["tier3_warnings"])
            if adj_verdict in ("partially_valid", "insufficient_evidence", "subjective"):
                reasons.append(
                    f"Step 7 / Adjudication flagged '{adj_verdict}'"
                    + (f" ({', '.join(upstream_ctx)})" if upstream_ctx else "")
                )
            if auto_cat in _NEGATIVE_TELEMETRY_CATEGORIES:
                conf_str = f" (confidence={float(auto_conf):.2f})" if auto_conf is not None else ""
                reasons.append(
                    f"Step 1 / Telemetry Enrichment flagged '{auto_cat}'{conf_str}"
                    + (f" ({', '.join(upstream_ctx)})" if upstream_ctx else "")
                )
            reasons.append("Requires human review - no automatic repair trigger")
            rejection_reason = None
            review_reason = reasons[0]

        else:
            validation_status = "VALIDATED"
            is_valid = True
            requires_review = False
            if findings["has_deterministic"]:
                c = findings["tier1a_counts"]
                reasons.append(
                    f"Passive automatic evaluation passed (Step 7 Tier 1A rules: "
                    f"{c['pass']} PASS, {c['inconclusive']} INCONCLUSIVE; no failures detected)"
                )
            else:
                reasons.append(
                    "Passive automatic evaluation completed: no Step 7 evaluation failures "
                    "and no human correction feedback submitted (idle response resolved; no repair needed)"
                )
            rejection_reason = None
            review_reason = None

        reason_str = "; ".join(reasons)
        failed_stage = None
        if not is_valid:
            if findings["tier1a_failures"]:
                failed_stage = "tier1a_rules"
            elif findings["tier2_failures"]:
                failed_stage = "tier2_nli"
            elif findings["tier3_failures"]:
                failed_stage = "tier3_llm_judge"
            else:
                failed_stage = "adjudication"

        validation_result: Dict[str, Any] = {
            "is_valid": is_valid,
            "requires_human_review": requires_review,
            "confidence_in_validation": 1.0 if is_valid and not requires_review else (0.5 if requires_review else 0.0),
            "rejection_reason": rejection_reason,
            "review_reason": review_reason,
            "failed_stage": failed_stage,
            "feedback_validation_status": validation_status,
            "remediation_plan": plan.to_dict(),
            "validation_details": {
                "execution_mode": "passive_automatic",
                "tiered_evaluation": {
                    "tier1a_counts": findings["tier1a_counts"],
                    "tier1a_failures": findings["tier1a_failures"],
                    "tier2_failures": findings["tier2_failures"],
                    "tier3_failures": findings["tier3_failures"],
                    "tier3_warnings": findings["tier3_warnings"],
                    "gnn_plausibility_score": getattr(record, "gnn_plausibility_score", None),
                    "adjudication_verdict": adj_verdict or None,
                    "root_cause": root_cause or None,
                    "severity": severity or None,
                    "automated_category": auto_cat,
                },
                "syntactic": None,
                "semantic": None,
                "factual": None,
                "canonical": None,
            },
        }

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

    def _infer_failed_stage(
        self,
        validation_result: Dict[str, Any],
        syntactic: Dict[str, Any],
        semantic: Dict[str, Any],
        factual: Dict[str, Any],
        canonical: Dict[str, Any],
    ) -> Optional[str]:
        """Determine which validation stage caused failure."""
        explicit = validation_result.get("failed_stage")
        if explicit:
            return str(explicit)
        if syntactic.get("passed") is False:
            return "syntactic"
        if semantic.get("rejected") is True:
            return "semantic"
        if factual.get("is_consistent") is False:
            return "factual"
        if canonical.get("dependency_unavailable") or (
            canonical.get("alignment_score") is not None
            and canonical.get("alignment_score") < CANONICAL_ALIGNMENT_THRESHOLD
        ) or canonical.get("reason"):
            return "canonical"
        rejection_reason = str(validation_result.get("rejection_reason") or "")
        if rejection_reason.startswith("feedback_marked_invalid"):
            return "precheck"
        return None

    def _build_failure_reasons(
        self,
        record: UnifiedEvaluationRecord,
        db: Optional[Session],
        validation_result: Dict[str, Any],
        syntactic: Dict[str, Any],
        semantic: Dict[str, Any],
        factual: Dict[str, Any],
        canonical: Dict[str, Any],
    ) -> List[str]:
        """Build genuine, stage-specific failure reasons for critical validation failures."""
        stage_map = {
            "syntactic": syntactic,
            "semantic": semantic,
            "factual": factual,
            "canonical": canonical,
        }
        failed_stage = self._infer_failed_stage(
            validation_result, syntactic, semantic, factual, canonical
        )
        stage_dict = stage_map.get(failed_stage or "", {})
        stage_label = _STAGE_LABELS.get(failed_stage or "")

        if failed_stage == "factual" and factual.get("severity") and stage_label:
            stage_label = f"{stage_label}, severity={factual['severity']}"

        raw_reason = (
            stage_dict.get("reason")
            or validation_result.get("rejection_reason")
            or syntactic.get("reason")
            or semantic.get("reason")
            or factual.get("reason")
            or canonical.get("reason")
            or validation_result.get("review_reason")
        )
        stage_detail = stage_dict.get("details")

        tiered = self._extract_tiered_evaluation_findings(record, db)
        tiered_failures = (
            tiered["tier1a_failures"] + tiered["tier2_failures"] + tiered["tier3_failures"]
        )

        reasons: List[str] = []
        stage_prefix = f"Validation FAILED at {stage_label}" if stage_label else "Validation FAILED"
        if raw_reason:
            msg = f"{stage_prefix}: {raw_reason}"
            msg = _append_detail_if_new(msg, stage_detail)
            reasons.append(msg)
        elif tiered_failures:
            reasons.append(f"Validation FAILED: {'; '.join(tiered_failures)}")
        else:
            ctx_parts = [
                f"{k}={v}"
                for k, v in (
                    ("root_cause", tiered["root_cause"]),
                    ("severity", tiered["severity"]),
                    ("adjudication_verdict", tiered["adjudication_verdict"]),
                )
                if v
            ]
            ctx_suffix = f" ({', '.join(ctx_parts)})" if ctx_parts else ""
            reasons.append(
                f"{stage_prefix}: no stage-specific reason recorded{ctx_suffix}"
            )

        if raw_reason and tiered_failures:
            reasons.extend(tiered_failures)

        if factual.get("dependency_unavailable"):
            reasons.append(
                _append_detail_if_new(
                    "Neo4j dependency unavailable during factual check",
                    factual.get("details"),
                )
            )
        if canonical.get("dependency_unavailable"):
            reasons.append(
                _append_detail_if_new(
                    "FAISS dependency unavailable during canonical check",
                    canonical.get("details"),
                )
            )
        return reasons

    def _evaluate_review_outcome(
        self,
        record: UnifiedEvaluationRecord,
        db: Optional[Session],
        validation_result: Dict[str, Any],
        semantic: Dict[str, Any],
        factual: Dict[str, Any],
        canonical: Dict[str, Any],
    ) -> tuple[bool, Optional[str], List[str]]:
        """Determine repair action and capture all stage-specific review reasons."""
        should_repair = False
        repair_target: Optional[str] = None
        reasons: List[str] = []

        alignment_score = canonical.get("alignment_score")
        if alignment_score is None:
            alignment_score = 1.0

        factual_dep = bool(factual.get("dependency_unavailable"))
        canonical_dep = bool(canonical.get("dependency_unavailable"))
        low_alignment = alignment_score < CANONICAL_ALIGNMENT_THRESHOLD
        generic_entity = factual.get("reason") == "missing_or_generic_entity"
        missing_entity = factual.get("entity_exists") is False
        stale_data = factual.get("temporal_valid") is False

        # Preserve exact repair target priority while collecting every stage finding
        if factual_dep:
            should_repair = True
            repair_target = RepairTarget.GRAPH.value
        elif canonical_dep:
            should_repair = True
            repair_target = RepairTarget.VECTOR.value
        elif low_alignment:
            should_repair = True
            repair_target = RepairTarget.VECTOR.value
        elif generic_entity or missing_entity or stale_data:
            should_repair = True
            repair_target = RepairTarget.GRAPH.value

        if factual_dep:
            reasons.append(
                _append_detail_if_new(
                    "Stage 3 (Factual): Neo4j dependency unavailable - graph repair needed",
                    factual.get("details"),
                )
            )
        if canonical_dep:
            reasons.append(
                _append_detail_if_new(
                    "Stage 4 (Canonical): FAISS dependency unavailable - vector repair needed",
                    canonical.get("details"),
                )
            )
        elif low_alignment:
            reasons.append(
                _append_detail_if_new(
                    f"Stage 4 (Canonical): Low FAISS alignment score ({alignment_score:.2f} < {CANONICAL_ALIGNMENT_THRESHOLD:.2f}) - vector update needed",
                    canonical.get("details"),
                )
            )

        if generic_entity:
            reasons.append(
                _append_detail_if_new(
                    "Stage 3 (Factual): Missing/generic entity - graph repair needed",
                    factual.get("details"),
                )
            )
        elif missing_entity:
            reasons.append(
                _append_detail_if_new(
                    "Stage 3 (Factual): Entity not found in graph - graph repair needed",
                    factual.get("details"),
                )
            )

        if stale_data:
            reasons.append(
                _append_detail_if_new(
                    "Stage 3 (Factual): Canonical data is stale - graph update needed",
                    factual.get("details"),
                )
            )

        if semantic.get("requires_review") or semantic.get("reason"):
            sem_reason = semantic.get("reason") or "semantic_review_required"
            sem_msg = f"Stage 2 (Semantic): {sem_reason}"
            if semantic.get("query_alignment_score") is not None and sem_reason == "low_query_context_alignment":
                sem_msg = f"{sem_msg} (query_alignment_score={float(semantic['query_alignment_score']):.2f})"
            reasons.append(_append_detail_if_new(sem_msg, semantic.get("details")))

        if (
            factual.get("is_consistent") is False
            and not any((factual_dep, generic_entity, missing_entity, stale_data))
            and factual.get("reason")
        ):
            reasons.append(
                _append_detail_if_new(
                    f"Stage 3 (Factual): {factual['reason']}",
                    factual.get("details"),
                )
            )

        if not reasons:
            review_reason = validation_result.get("review_reason")
            if review_reason:
                reasons.append(f"Validation flagged review: {review_reason}")
            else:
                tiered = self._extract_tiered_evaluation_findings(record, db)
                tiered_notes = (
                    tiered["tier1a_failures"]
                    + tiered["tier2_failures"]
                    + tiered["tier3_failures"]
                    + tiered["tier3_warnings"]
                )
                reasons.extend(tiered_notes)

        if not should_repair:
            reasons.append("Requires human review - no automatic repair trigger")

        return should_repair, repair_target, reasons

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
        # For passive automatic evaluations without human feedback, trace the actual
        # execution stages (Step 1-7) rather than failing on human empty_feedback.
        if validation_result is None:
            entry_route = _enum_str(getattr(record, "entry_route", None))
            if entry_route == "automatic":
                ctx = self._validator._gather_context(record, db)
                has_human_or_signal = bool(
                    ctx["feedback_text"] or ctx["selected_categories"] or ctx["valid_claims"]
                )
                if not has_human_or_signal:
                    return self._evaluate_passive_automatic(record, db)

            validation_result = await validate_feedback_correctness(record, db)

        details = validation_result.get("validation_details", {}) or {}
        syntactic = details.get("syntactic", {}) or {}
        semantic = details.get("semantic", {}) or {}
        factual = details.get("factual", {}) or {}
        canonical = details.get("canonical", {}) or {}

        is_valid = validation_result.get("is_valid", True)
        requires_review = validation_result.get("requires_human_review", False)
        validation_status = validation_result.get("feedback_validation_status", "UNKNOWN")

        should_repair = False
        repair_target = None
        decision_reason: List[str] = []

        if not is_valid:
            decision_reason = self._build_failure_reasons(
                record=record,
                db=db,
                validation_result=validation_result,
                syntactic=syntactic,
                semantic=semantic,
                factual=factual,
                canonical=canonical,
            )
        elif requires_review:
            should_repair, repair_target, decision_reason = self._evaluate_review_outcome(
                record=record,
                db=db,
                validation_result=validation_result,
                semantic=semantic,
                factual=factual,
                canonical=canonical,
            )
        else:
            decision_reason.append("Validation passed across all stages - no repair needed")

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
