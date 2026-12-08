# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
#
# Author: NuSummit Developers
#
# ===========================================================================
"""Deterministic audit trail for repair pipeline confidence scores (Phase 3)."""

from __future__ import annotations

from datetime import datetime, timezone
import math
from typing import TYPE_CHECKING, Any, Dict, List, Optional

if TYPE_CHECKING:
    from app.schemas.unified_evaluation_records_table import UnifiedEvaluationRecord

DEFAULT_MIN_FACTUAL_ALIGNMENT = 0.70

_METHOD_ALIASES = {
    "nli": "nli_model",
    "nli_model": "nli_model",
    "tier2_nli": "nli_model",
    "llm": "llm_judge",
    "llm_judge": "llm_judge",
    "tier3_llm_judge": "llm_judge",
    "heuristic": "heuristic",
    "deterministic": "deterministic",
    "tier1_deterministic": "deterministic",
    "gnn": "gnn",
    "hybrid": "hybrid",
}


def _to_finite_float(val: Any) -> Optional[float]:
    """Return float if val is a finite numeric value (excluding bool), else None."""
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _normalize_method(raw: Any) -> str:
    if not raw or not isinstance(raw, str):
        return "unknown"
    clean = raw.strip().lower()
    if not clean or clean == "unknown":
        return "unknown"
    return _METHOD_ALIASES.get(clean, clean)


def _resolve_origin_and_method(
    claim: Dict[str, Any],
    record: Optional["UnifiedEvaluationRecord"],
) -> tuple[str, str]:
    """Determine confidence origin ('claim'|'adjudication'|'missing') and upstream method."""
    has_claim_conf = isinstance(claim, dict) and claim.get("confidence") is not None
    has_adj_conf = record is not None and getattr(record, "adjudication_confidence", None) is not None

    if has_claim_conf:
        origin = "claim"
    elif has_adj_conf:
        origin = "adjudication"
    else:
        origin = "missing"

    method = "unknown"
    if isinstance(claim, dict):
        for key in ("confidence_method", "method", "confidence_source"):
            cand = _normalize_method(claim.get(key))
            if cand != "unknown":
                method = cand
                break

    if method == "unknown" and origin == "adjudication" and record is not None:
        for attr in ("adjudication_method", "confidence_method", "method"):
            cand = _normalize_method(getattr(record, attr, None))
            if cand != "unknown":
                method = cand
                break
        if method == "unknown":
            if isinstance(getattr(record, "llm_evaluation", None), dict) and record.llm_evaluation:
                method = "llm_judge"
            elif isinstance(getattr(record, "semantic_results", None), dict) and record.semantic_results:
                method = "nli_model"
            elif isinstance(getattr(record, "deterministic_results", None), dict) and record.deterministic_results:
                method = "deterministic"

    return origin, method


def _extract_factual_alignment(claim: Dict[str, Any]) -> Optional[float]:
    """Return real factual alignment score from claim if present; never fabricate."""
    if not isinstance(claim, dict):
        return None
    for key in ("alignment_score", "factual_alignment"):
        val = _to_finite_float(claim.get(key))
        if val is not None:
            return val
    cross_ref = claim.get("ground_truth_cross_ref")
    if isinstance(cross_ref, dict):
        val = _to_finite_float(cross_ref.get("alignment_score"))
        if val is not None:
            return val
    return None


def _collect_contributing_factors(
    claim: Dict[str, Any],
    record: Optional["UnifiedEvaluationRecord"],
    factual_alignment: Optional[float],
) -> List[Dict[str, Any]]:
    """Collect only real signals present on claim or record; never invent weights or scores."""
    factors: List[Dict[str, Any]] = []

    if factual_alignment is not None:
        factors.append({"factor": "factual_alignment", "score": factual_alignment, "weight": None})

    if isinstance(claim, dict):
        claim_conf = _to_finite_float(claim.get("confidence"))
        if claim_conf is not None:
            factors.append({"factor": "claim_confidence", "score": claim_conf, "weight": None})

    if record is not None:
        adj_conf = _to_finite_float(getattr(record, "adjudication_confidence", None))
        if adj_conf is not None:
            factors.append({"factor": "adjudication_confidence", "score": adj_conf, "weight": None})

        gnn_score = _to_finite_float(getattr(record, "gnn_plausibility_score", None))
        if gnn_score is not None:
            factors.append({"factor": "gnn_plausibility", "score": gnn_score, "weight": None})

        sem = getattr(record, "semantic_results", None)
        if isinstance(sem, dict):
            sem_score = _to_finite_float(sem.get("confidence") if sem.get("confidence") is not None else sem.get("score"))
            if sem_score is not None:
                factors.append({"factor": "nli_semantic", "score": sem_score, "weight": None})

        llm_eval = getattr(record, "llm_evaluation", None)
        if isinstance(llm_eval, dict):
            llm_score = _to_finite_float(
                llm_eval.get("confidence") if llm_eval.get("confidence") is not None else llm_eval.get("score")
            )
            if llm_score is not None:
                factors.append({"factor": "llm_judge", "score": llm_score, "weight": None})

    return factors


def _min_factual_alignment_threshold() -> float:
    try:
        from app.config import get_settings
        return float(getattr(get_settings(), "confidence_min_factual_alignment", DEFAULT_MIN_FACTUAL_ALIGNMENT))
    except Exception:
        return DEFAULT_MIN_FACTUAL_ALIGNMENT


def audit_confidence_score(
    confidence: float,
    claim: Dict[str, Any],
    record: "UnifiedEvaluationRecord",
) -> Dict[str, Any]:
    """Audit provenance and reliability of a repair confidence score deterministically.

    Pure, synchronous, and free of network/LLM calls. Fails closed: any missing
    method, missing factual alignment, synthetic claim, inherited confidence without
    a structured asserted value, or out-of-range score marks the confidence unreliable.
    """
    claim_dict = claim if isinstance(claim, dict) else {}
    origin, method = _resolve_origin_and_method(claim_dict, record)
    confidence_source = "missing" if origin == "missing" else f"{origin}:{method}"

    reasons: List[str] = []

    if origin == "missing":
        reasons.append("confidence_missing")

    finite_conf = _to_finite_float(confidence)
    if finite_conf is None or not (0.0 <= finite_conf <= 1.0):
        reasons.append("out_of_range")

    is_synthetic = claim_dict.get("source") == "unified_repair_synthesizer"
    if is_synthetic:
        reasons.append("synthetic_claim")

    asserted_val = claim_dict.get("asserted_value")
    has_structured_value = (
        not is_synthetic
        and asserted_val is not None
        and str(asserted_val).strip() != ""
    )
    if origin == "adjudication" and not has_structured_value:
        reasons.append("inherited_confidence")

    if method == "unknown":
        reasons.append("unknown_method")

    factual_alignment = _extract_factual_alignment(claim_dict)
    min_alignment = _min_factual_alignment_threshold()
    if factual_alignment is None:
        reasons.append("no_factual_signal")
    elif factual_alignment < min_alignment:
        reasons.append("factual_alignment_low")

    contributing_factors = _collect_contributing_factors(claim_dict, record, factual_alignment)
    confidence_reliable = len(reasons) == 0

    return {
        "confidence": confidence,
        "confidence_source": confidence_source,
        "contributing_factors": contributing_factors,
        "confidence_reliable": confidence_reliable,
        "requires_human_review": not confidence_reliable,
        "reasons": reasons,
        "audited_at": datetime.now(timezone.utc).isoformat(),
    }
