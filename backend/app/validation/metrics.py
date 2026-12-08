# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
#
# Author: NuSummit Developers
#
# ===========================================================================
"""Telemetry and alert threshold tracking for the Feedback Validation Framework."""

from __future__ import annotations

from collections import Counter as PyCounter
import logging
import threading
from typing import Any, Dict, Iterable, Optional

try:
    from prometheus_client import Counter as PromCounter
    _PROM_AVAILABLE = True
except ImportError:
    _PROM_AVAILABLE = False
    PromCounter = None  # type: ignore[assignment,misc]

logger = logging.getLogger("app.validation.metrics")

VALIDATION_FAILURE_ALERT_RATE = 0.10
GROUND_TRUTH_MISMATCH_ALERT_RATE = 0.05


class ValidationMetricsCollector:
    """Tracks validation outcomes, stage failures, ground-truth mismatches, confidence audits, and dependency errors."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._prom_confidence_audit = None
        self._prom_confidence_unreliable = None
        self._prom_auto_approval_blocked = None
        self._prom_four_eyes_violation = None
        self._prom_four_eyes_proposer_unknown = None
        if _PROM_AVAILABLE and PromCounter is not None:
            try:
                self._prom_confidence_audit = PromCounter(
                    "confidence_audit_total",
                    "Confidence score audits performed",
                    ["reliable"],
                )
                self._prom_confidence_unreliable = PromCounter(
                    "confidence_audit_unreliable_total",
                    "Unreliable confidence audit findings by reason",
                    ["reason"],
                )
                self._prom_auto_approval_blocked = PromCounter(
                    "auto_approval_blocked_total",
                    "Auto-approvals blocked by governance gate reason",
                    ["reason"],
                )
                self._prom_four_eyes_violation = PromCounter(
                    "four_eyes_violation_total",
                    "Attempted self-approvals blocked by four-eyes policy",
                )
                self._prom_four_eyes_proposer_unknown = PromCounter(
                    "four_eyes_proposer_unknown_total",
                    "Auto-approval checks where patch proposer identity was unknown",
                )
            except Exception as exc:
                logger.debug("Prometheus confidence metrics init notice: %s", exc)
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self._total_validations = 0
            self._failed_validations = 0
            self._review_routed = 0
            self._validated_clean = 0
            self._failures_by_stage: PyCounter[str] = PyCounter()
            self._reviews_by_reason: PyCounter[str] = PyCounter()
            self._ground_truth_checks = 0
            self._ground_truth_mismatches = 0
            self._dependency_errors: PyCounter[str] = PyCounter()
            self._confidence_audits: PyCounter[str] = PyCounter()
            self._confidence_unreliable_reasons: PyCounter[str] = PyCounter()
            self._auto_approval_blocked_reasons: PyCounter[str] = PyCounter()
            self._four_eyes_violations = 0
            self._four_eyes_proposer_unknown = 0

    def record_validation_outcome(
        self,
        *,
        status: str,
        failed_stage: Optional[str] = None,
        review_reason: Optional[str] = None,
    ) -> None:
        with self._lock:
            self._total_validations += 1
            if status == "FAILED":
                self._failed_validations += 1
                self._failures_by_stage[failed_stage or "unknown"] += 1
            elif status == "REQUIRES_HUMAN_REVIEW":
                self._review_routed += 1
                self._reviews_by_reason[review_reason or "unspecified"] += 1
            elif status == "VALIDATED":
                self._validated_clean += 1

            total = self._total_validations
            failure_rate = self._failed_validations / total if total else 0.0

        if total >= 10 and failure_rate > VALIDATION_FAILURE_ALERT_RATE:
            logger.warning(
                "VALIDATION_FAILURE_RATE_ALERT: rate=%.2f%% (%d/%d) exceeds %.0f%% threshold",
                failure_rate * 100,
                self._failed_validations,
                total,
                VALIDATION_FAILURE_ALERT_RATE * 100,
            )

    def record_ground_truth_check(self, *, is_consistent: bool) -> None:
        with self._lock:
            self._ground_truth_checks += 1
            if not is_consistent:
                self._ground_truth_mismatches += 1
            total = self._ground_truth_checks
            mismatch_rate = self._ground_truth_mismatches / total if total else 0.0

        if total >= 10 and mismatch_rate > GROUND_TRUTH_MISMATCH_ALERT_RATE:
            logger.warning(
                "GROUND_TRUTH_MISMATCH_ALERT: rate=%.2f%% (%d/%d) exceeds %.0f%% threshold",
                mismatch_rate * 100,
                self._ground_truth_mismatches,
                total,
                GROUND_TRUTH_MISMATCH_ALERT_RATE * 100,
            )

    def record_dependency_error(self, dependency: str) -> None:
        with self._lock:
            self._dependency_errors[dependency] += 1

    def record_confidence_audit(
        self,
        *,
        reliable: bool,
        reasons: Iterable[str] = (),
    ) -> None:
        reliable_lbl = "true" if reliable else "false"
        reason_list = list(reasons)
        with self._lock:
            self._confidence_audits[reliable_lbl] += 1
            for r in reason_list:
                self._confidence_unreliable_reasons[r] += 1

        if self._prom_confidence_audit is not None:
            try:
                self._prom_confidence_audit.labels(reliable=reliable_lbl).inc()
                if self._prom_confidence_unreliable is not None:
                    for r in reason_list:
                        self._prom_confidence_unreliable.labels(reason=r).inc()
            except Exception:
                pass

    def record_auto_approval_blocked(self, reasons: Iterable[str]) -> None:
        reason_list = list(reasons)
        with self._lock:
            for r in reason_list:
                self._auto_approval_blocked_reasons[r] += 1

        if self._prom_auto_approval_blocked is not None:
            try:
                for r in reason_list:
                    self._prom_auto_approval_blocked.labels(reason=r).inc()
            except Exception:
                pass

    def record_four_eyes_violation(self) -> None:
        with self._lock:
            self._four_eyes_violations += 1
            count = self._four_eyes_violations
        if self._prom_four_eyes_violation is not None:
            try:
                self._prom_four_eyes_violation.inc()
            except Exception:
                pass
        logger.warning(
            "FOUR_EYES_VIOLATION_ALERT: attempted self-approval detected (count=%d)",
            count,
        )

    def record_four_eyes_proposer_unknown(self) -> None:
        with self._lock:
            self._four_eyes_proposer_unknown += 1
        if self._prom_four_eyes_proposer_unknown is not None:
            try:
                self._prom_four_eyes_proposer_unknown.inc()
            except Exception:
                pass

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            total = self._total_validations
            gt_total = self._ground_truth_checks
            failure_rate = round(self._failed_validations / total, 4) if total else 0.0
            review_share = round(self._review_routed / total, 4) if total else 0.0
            mismatch_rate = round(self._ground_truth_mismatches / gt_total, 4) if gt_total else 0.0
            return {
                "total_validations": total,
                "validated_clean": self._validated_clean,
                "failed_validations": self._failed_validations,
                "review_routed": self._review_routed,
                "validation_failure_rate": failure_rate,
                "human_review_share": review_share,
                "failures_by_stage": dict(self._failures_by_stage),
                "reviews_by_reason": dict(self._reviews_by_reason),
                "ground_truth_checks": gt_total,
                "ground_truth_mismatches": self._ground_truth_mismatches,
                "ground_truth_mismatch_rate": mismatch_rate,
                "dependency_errors": dict(self._dependency_errors),
                "confidence_audits": dict(self._confidence_audits),
                "confidence_unreliable_reasons": dict(self._confidence_unreliable_reasons),
                "auto_approval_blocked_reasons": dict(self._auto_approval_blocked_reasons),
                "four_eyes_violation_total": self._four_eyes_violations,
                "four_eyes_proposer_unknown_total": self._four_eyes_proposer_unknown,
                "alerts": {
                    "validation_failure_rate_exceeded": (
                        total >= 10 and failure_rate > VALIDATION_FAILURE_ALERT_RATE
                    ),
                    "ground_truth_mismatch_rate_exceeded": (
                        gt_total >= 10 and mismatch_rate > GROUND_TRUTH_MISMATCH_ALERT_RATE
                    ),
                    "four_eyes_violation_detected": self._four_eyes_violations > 0,
                },
            }


_validation_metrics: Optional[ValidationMetricsCollector] = None


def get_validation_metrics() -> ValidationMetricsCollector:
    global _validation_metrics
    if _validation_metrics is None:
        _validation_metrics = ValidationMetricsCollector()
    return _validation_metrics
