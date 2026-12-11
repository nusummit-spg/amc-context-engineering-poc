# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
#
# Author: NuSummit Developers
#
# ===========================================================================
"""Multi-stage feedback correctness validator (Phase 2 validation framework)."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import logging
import re
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.feedback.correction_extractor import (
    CorrectionExtractor,
    extract_claim_with_fallback,
    resolve_entity_fallback,
)
from app.schemas.unified_evaluation_records_table import UnifiedEvaluationRecord
from app.validation.ground_truth_validator import (
    _extract_attribute_from_props,
    compute_value_similarity,
    fetch_canonical_entity,
    is_attribute_valid_for_entity,
    is_safe_attribute_name,
)
from app.validation.metrics import get_validation_metrics

logger = logging.getLogger("app.validation.feedback_validator")

# Stage 4 compares feedback claims against unstructured FAISS document chunks; 0.70
# accommodates prose phrasing variance, whereas ground_truth_validator uses 0.85 for
# exact structured property values in Neo4j.
CANONICAL_ALIGNMENT_THRESHOLD = 0.70
MAX_CANONICAL_AGE_DAYS = 365

_POSITIVE_PRAISE_RE = re.compile(
    r"\b(?:accurate|helpful|good|great|thanks|thank\s+you|awesome|excellent|clear|nice|well\s+done|spot\s+on|useful|satisfied|works\s+well)\b",
    re.IGNORECASE,
)
_NEGATIVE_OR_CORRECTION_RE = re.compile(
    r"\b(?:wrong|incorrect|inaccurate|error|mistake|outdated|stale|false|missing|bad|poor|hallucinat\w*|fabricat\w*|mislead\w*|not\s+(?:right|accurate|correct|true)|actually|should\s+be|instead\s+of|fix|broken|issue|problem|disagree|mismatch)\b",
    re.IGNORECASE,
)
_HEDGING_VAGUE_RE = re.compile(
    r"\b(?:seems?|maybe|perhaps|probably|might\s+be|could\s+be|looks?\s+(?:wrong|off|weird|incorrect)|around|approximately|approx\.?|not\s+sure|unclear|possibly|appears?\s+(?:wrong|off|incorrect)|doesn'?t\s+(?:look|seem)\s+right|something\s+is\s+(?:off|wrong))\b",
    re.IGNORECASE,
)
_MEANINGLESS_TEXT_RE = re.compile(
    r"^(?:ok|okay|test|testing|asdf+|n/?a|none|null|nil|\.+|-+|\?+|!+)$",
    re.IGNORECASE,
)
_PLACEHOLDER_VALUES = {
    "",
    "repair_flagged",
    "wrong",
    "incorrect",
    "bad",
    "invalid",
    "error",
    "unknown",
    "canonical",
}
_GENERIC_ENTITIES = {
    "",
    "fund",
    "scheme",
    "compliance entity",
    "amc scheme",
    "thematic fund",
    "unknown_entity",
    "general",
}
_QUERY_STOP_WORDS = {
    "what", "is", "the", "of", "for", "and", "in", "to", "a", "an", "was", "were",
    "are", "be", "this", "that", "it", "not", "actually", "should", "instead", "on",
    "with", "from", "by", "as", "at", "about", "tell", "me", "please", "give",
}
_NUMERIC_ONLY_ATTRS = {
    "TER",
    "EXPENSE_RATIO",
    "TOTAL_EXPENSE_RATIO",
    "EXIT_LOAD",
    "NAV",
    "NET_ASSET_VALUE",
    "AUM",
    "AUM_CR",
    "RETURN",
    "RETURNS",
    "CAGR",
    "1YR_RETURN",
    "3YR_RETURN",
    "5YR_RETURN",
    "SHARPE_RATIO",
    "ALPHA",
    "BETA",
}
_NUM_PARSE_RE = re.compile(
    r"^\s*(?:₹|rs\.?|inr|\$|usd)?\s*([-+]?\d+(?:,\d+)*(?:\.\d+)?)\s*(%|bps|crores?|cr\.?|lakhs?|lacs?\.?|k|thousand|million|mn|billion|bn)?\s*$",
    re.IGNORECASE,
)


class _StageResultMixin:
    """Provides typed dict-compatible serialization and key lookup for stage results."""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)  # type: ignore[arg-type]

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)


@dataclass
class SyntacticValidationResult(_StageResultMixin):
    passed: bool
    reason: Optional[str] = None
    has_structured_claims: bool = False
    claim_count: int = 0
    entity_present: bool = False
    attribute_present: bool = False
    value_present: bool = False
    details: Optional[str] = None


@dataclass
class SemanticValidationResult(_StageResultMixin):
    requires_review: bool
    reason: Optional[str] = None
    rejected: bool = False
    query_alignment_score: float = 1.0
    is_positive_sentiment: bool = False
    has_ambiguity: bool = False
    has_contradiction: bool = False
    details: Optional[str] = None


@dataclass
class FactualConsistencyResult(_StageResultMixin):
    is_consistent: bool
    severity: Optional[str] = None
    reason: Optional[str] = None
    entity_exists: Optional[bool] = None
    attribute_valid: Optional[bool] = None
    temporal_valid: Optional[bool] = None
    dependency_unavailable: bool = False
    details: Optional[str] = None


@dataclass
class CanonicalCrossRefResult(_StageResultMixin):
    alignment_score: float
    reason: Optional[str] = None
    matched_documents: int = 0
    dependency_unavailable: bool = False
    source: str = "faiss"
    details: Optional[str] = None


def _is_positive_feedback(text: str) -> bool:
    """Return True when feedback expresses praise without a correction or failure signal."""
    try:
        from app.api.routes.feedback import _is_positive_feedback_text
        return _is_positive_feedback_text(text)
    except Exception:
        clean = (text or "").strip()
        if not clean or _NEGATIVE_OR_CORRECTION_RE.search(clean):
            return False
        return bool(_POSITIVE_PRAISE_RE.search(clean))


def _enum_str(val: Any) -> str:
    if val is None:
        return ""
    return str(val.value if hasattr(val, "value") else val).strip().lower()


def _parse_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val)
    match = _NUM_PARSE_RE.match(str(val).strip())
    if not match:
        return None
    num = float(match.group(1).replace(",", ""))
    unit = (match.group(2) or "").rstrip(".").lower()
    if unit in ("crore", "crores", "cr"):
        # Keep crore unit normalized in crore scale only for AUM? No: raw numeric for NAV/TER,
        # while AUM checks > 0 so scale preserves sign.
        return num
    return num


def _is_placeholder_value(val: Any) -> bool:
    s = "" if val is None else str(val).strip()
    low = s.lower()
    return low in _PLACEHOLDER_VALUES or s.startswith(("Flagged ", "Pending repair"))


def _normalize_claim_value(val: Any) -> str:
    parsed = _parse_float(val)
    if parsed is not None:
        return f"num:{parsed:.6f}"
    return " ".join(str(val or "").strip().lower().split())


def _tokenize_content(text: str) -> set[str]:
    tokens = re.findall(r"[a-z0-9]+", (text or "").lower())
    return {t for t in tokens if len(t) >= 2 and t not in _QUERY_STOP_WORDS}


def _parse_iso_datetime(ts: Any) -> Optional[datetime]:
    if not ts or not isinstance(ts, str):
        return None
    clean = ts.strip()
    if clean.endswith("Z"):
        clean = clean[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


class FeedbackValidator:
    """Validates feedback correctness across 4 stages before triggering repair workflows."""

    def __init__(self) -> None:
        self._extractor = CorrectionExtractor()

    def _gather_context(
        self,
        record: UnifiedEvaluationRecord,
        db: Optional[Session],
    ) -> Dict[str, Any]:
        evidence = getattr(record, "dissatisfaction_evidence_json", None)
        evidence_dict = evidence if isinstance(evidence, dict) else {}
        raw_claims = evidence_dict.get("correction_claims", [])
        valid_claims = [
            dict(c) for c in raw_claims
            if isinstance(c, dict)
            and (c.get("attribute") or c.get("asserted_value") or c.get("entity_id") or c.get("entity_name"))
        ]

        feedback_text = (
            evidence_dict.get("feedback_text")
            or evidence_dict.get("source_text")
            or evidence_dict.get("text")
            or evidence_dict.get("user_feedback")
            or ""
        )
        selected_categories = evidence_dict.get("selected_categories") or []
        query_text = evidence_dict.get("query_text") or ""
        response_text = evidence_dict.get("response_text") or ""
        assembled_context = None

        if db is not None:
            try:
                from app.schemas.response_feedback_table import ResponseFeedback
                fb_ref = getattr(record, "feedback_ref", None)
                fb_row = None
                if fb_ref:
                    fb_row = db.query(ResponseFeedback).filter(ResponseFeedback.feedback_id == fb_ref).first()
                if not fb_row:
                    fb_row = db.query(ResponseFeedback).filter(ResponseFeedback.response_id == record.response_id).first()
                if fb_row:
                    feedback_text = feedback_text or getattr(fb_row, "feedback_text", None) or ""
                    selected_categories = selected_categories or getattr(fb_row, "selected_categories", None) or []
                    query_text = query_text or getattr(fb_row, "query_text", None) or ""
                    response_text = response_text or getattr(fb_row, "response_text", None) or ""
            except Exception as exc:
                logger.debug("FeedbackValidator ResponseFeedback lookup notice: %s", exc)

            try:
                from app.schemas.query_evidence_table import QueryEvidence
                qe_row = db.query(QueryEvidence).filter(QueryEvidence.response_id == record.response_id).first()
                if qe_row:
                    query_text = query_text or getattr(qe_row, "query_text", None) or ""
                    assembled_context = getattr(qe_row, "assembled_context_json", None)
                    if not response_text:
                        synth = getattr(qe_row, "synthesis_output_json", None)
                        if isinstance(synth, dict):
                            response_text = str(synth.get("answer") or synth.get("text") or "")
                        elif isinstance(synth, str):
                            response_text = synth
            except Exception as exc:
                logger.debug("FeedbackValidator QueryEvidence lookup notice: %s", exc)

        return {
            "feedback_text": str(feedback_text or "").strip(),
            "selected_categories": list(selected_categories) if isinstance(selected_categories, list) else [],
            "query_text": str(query_text or "").strip(),
            "response_text": str(response_text or "").strip(),
            "valid_claims": valid_claims,
            "assembled_context": assembled_context,
            "evidence_dict": evidence_dict,
        }

    def _try_extract_claims(self, ctx: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Attempt structured claim extraction from feedback text when claims are not provided."""
        if ctx["valid_claims"]:
            has_entity = any(
                bool(str(c.get("entity_id") or c.get("entity_name") or "").strip())
                for c in ctx["valid_claims"]
            )
            if not has_entity and (ctx["feedback_text"] or ctx["query_text"] or ctx["response_text"]):
                ent_name = (
                    self._extractor._extract_entity(ctx["query_text"])
                    or self._extractor._extract_entity(ctx["feedback_text"])
                    or self._extractor._extract_entity(ctx["response_text"])
                )
                ent_id = None
                if not ent_name:
                    ent_id, ent_name = resolve_entity_fallback(
                        feedback_text=ctx["feedback_text"],
                        original_query=ctx["query_text"],
                        original_response=ctx["response_text"],
                    )
                if ent_id or ent_name:
                    for claim in ctx["valid_claims"]:
                        if not str(claim.get("entity_id") or claim.get("entity_name") or "").strip():
                            claim["entity_id"] = ent_id or ent_name
                            claim["entity_name"] = ent_name or ent_id
            return ctx["valid_claims"]

        if not ctx["feedback_text"]:
            return []

        claim = extract_claim_with_fallback(
            feedback_text=ctx["feedback_text"],
            original_response=ctx["response_text"],
            original_query=ctx["query_text"],
            extractor=self._extractor,
        )
        if claim:
            ctx["valid_claims"] = [claim]
            return [claim]

        return []

    async def validate_feedback_correctness(
        self,
        record: UnifiedEvaluationRecord,
        db: Optional[Session] = None,
    ) -> Dict[str, Any]:
        """Run four-stage correctness validation on feedback before triggering repair."""
        metrics = get_validation_metrics()
        result: Dict[str, Any] = {
            "is_valid": True,
            "requires_human_review": False,
            "confidence_in_validation": 1.0,
            "rejection_reason": None,
            "review_reason": None,
            "failed_stage": None,
            "feedback_validation_status": "VALIDATED",
            "validation_details": {},
        }

        root_cause = _enum_str(getattr(record, "root_cause", None))
        verdict = _enum_str(getattr(record, "adjudication_verdict", None))
        if root_cause == "feedback_invalid" or verdict == "invalid":
            result["is_valid"] = False
            result["rejection_reason"] = f"feedback_marked_invalid (root_cause={root_cause}, verdict={verdict})"
            result["failed_stage"] = "precheck"
            result["confidence_in_validation"] = 0.0
            result["feedback_validation_status"] = "FAILED"
            metrics.record_validation_outcome(status="FAILED", failed_stage="precheck")
            return result

        ctx = self._gather_context(record, db)

        # Stage 1: Syntactic validation (stop immediately on failure)
        syntactic_result = await self._validate_syntax(record, db, ctx=ctx)
        if not syntactic_result.passed:
            result["is_valid"] = False
            result["rejection_reason"] = syntactic_result.reason
            result["failed_stage"] = "syntactic"
            result["confidence_in_validation"] = 0.0
            result["feedback_validation_status"] = "FAILED"
            result["validation_details"] = {"syntactic": syntactic_result.to_dict()}
            metrics.record_validation_outcome(status="FAILED", failed_stage="syntactic")
            return result

        # Stage 2: Semantic validation
        semantic_result = await self._validate_semantics(record, db, ctx=ctx)
        if semantic_result.rejected:
            result["is_valid"] = False
            result["rejection_reason"] = semantic_result.reason
            result["failed_stage"] = "semantic"
            result["confidence_in_validation"] = 0.0
            result["feedback_validation_status"] = "FAILED"
            result["validation_details"] = {
                "syntactic": syntactic_result.to_dict(),
                "semantic": semantic_result.to_dict(),
            }
            metrics.record_validation_outcome(status="FAILED", failed_stage="semantic")
            return result
        if semantic_result.requires_review:
            result["requires_human_review"] = True
            result["review_reason"] = semantic_result.reason

        # Stage 3: Factual consistency & Neo4j / bounds / temporal check
        factual_result = await self._check_factual_consistency(record, db, ctx=ctx)
        if not factual_result.is_consistent:
            if factual_result.severity == "HIGH":
                result["is_valid"] = False
                result["rejection_reason"] = factual_result.reason
                result["failed_stage"] = "factual"
                result["confidence_in_validation"] = 0.0
                result["feedback_validation_status"] = "FAILED"
                result["validation_details"] = {
                    "syntactic": syntactic_result.to_dict(),
                    "semantic": semantic_result.to_dict(),
                    "factual": factual_result.to_dict(),
                }
                metrics.record_validation_outcome(status="FAILED", failed_stage="factual")
                return result
            result["requires_human_review"] = True
            if not result["review_reason"]:
                result["review_reason"] = factual_result.reason

        # Stage 4: Canonical cross-reference (FAISS)
        canonical_result = await self._cross_reference_canonical(record, db, ctx=ctx)
        if canonical_result.alignment_score < CANONICAL_ALIGNMENT_THRESHOLD:
            result["requires_human_review"] = True
            if not result["review_reason"]:
                result["review_reason"] = canonical_result.reason or "Low canonical alignment"

        status = "REQUIRES_HUMAN_REVIEW" if result["requires_human_review"] else "VALIDATED"
        result["feedback_validation_status"] = status
        result["validation_details"] = {
            "syntactic": syntactic_result.to_dict(),
            "semantic": semantic_result.to_dict(),
            "factual": factual_result.to_dict(),
            "canonical": canonical_result.to_dict(),
        }
        metrics.record_validation_outcome(status=status, review_reason=result["review_reason"])
        return result

    async def _validate_syntax(
        self,
        record: UnifiedEvaluationRecord,
        db: Optional[Session],
        *,
        ctx: Optional[Dict[str, Any]] = None,
    ) -> SyntacticValidationResult:
        """Stage 1: Verify non-empty feedback and extractable claim with entity, attribute, and value."""
        ctx = ctx or self._gather_context(record, db)
        text = ctx["feedback_text"]
        cats = ctx["selected_categories"]
        claims = ctx["valid_claims"]

        if not claims and not text and not cats:
            return SyntacticValidationResult(
                passed=False,
                reason="empty_feedback",
                details="No feedback text, failure categories, or structured correction claims found",
            )

        if not claims and text:
            has_alnum = bool(re.search(r"[A-Za-z0-9]", text))
            if not has_alnum or len(text) < 3 or _MEANINGLESS_TEXT_RE.match(text):
                if not cats:
                    return SyntacticValidationResult(
                        passed=False,
                        reason="meaningless_feedback_text",
                        details=f"Feedback text {text[:80]!r} lacks meaningful alphanumeric correction content",
                    )

        claims = self._try_extract_claims(ctx)
        if not claims:
            return SyntacticValidationResult(
                passed=False,
                reason="no_extractable_claim",
                has_structured_claims=False,
                claim_count=0,
                details=f"Could not extract a structured claim (entity, attribute, value) from feedback {text[:120]!r}",
            )

        any_entity = any(bool(str(c.get("entity_id") or c.get("entity_name") or "").strip()) for c in claims)
        any_attr = any(bool(str(c.get("attribute") or "").strip()) for c in claims)
        any_val = any(
            c.get("asserted_value") is not None and str(c.get("asserted_value")).strip() != ""
            for c in claims
        )

        if not any_entity:
            return SyntacticValidationResult(
                passed=False,
                reason="missing_claim_entity",
                has_structured_claims=True,
                claim_count=len(claims),
                entity_present=False,
                attribute_present=any_attr,
                value_present=any_val,
                details=f"Structured claim is missing target entity name/ID (attribute_present={any_attr}, value_present={any_val})",
            )
        if not any_attr:
            return SyntacticValidationResult(
                passed=False,
                reason="missing_claim_attribute",
                has_structured_claims=True,
                claim_count=len(claims),
                entity_present=True,
                attribute_present=False,
                value_present=any_val,
                details=f"Structured claim is missing target attribute (entity_present=True, value_present={any_val})",
            )
        if not any_val:
            return SyntacticValidationResult(
                passed=False,
                reason="missing_claim_value",
                has_structured_claims=True,
                claim_count=len(claims),
                entity_present=True,
                attribute_present=True,
                value_present=False,
                details="Structured claim is missing asserted correction value (entity_present=True, attribute_present=True)",
            )

        return SyntacticValidationResult(
            passed=True,
            reason=None,
            has_structured_claims=True,
            claim_count=len(claims),
            entity_present=True,
            attribute_present=True,
            value_present=True,
        )

    async def _validate_semantics(
        self,
        record: UnifiedEvaluationRecord,
        db: Optional[Session],
        *,
        ctx: Optional[Dict[str, Any]] = None,
    ) -> SemanticValidationResult:
        """Stage 2: Check query alignment, ambiguity/contradiction, and separate praise from corrections."""
        ctx = ctx or self._gather_context(record, db)
        text = ctx["feedback_text"]
        claims = ctx["valid_claims"]
        cats = ctx["selected_categories"]
        query_text = ctx["query_text"]
        verdict = _enum_str(getattr(record, "adjudication_verdict", None))

        if text and not cats and _is_positive_feedback(text):
            return SemanticValidationResult(
                requires_review=False,
                rejected=True,
                reason="positive_feedback_not_a_correction",
                is_positive_sentiment=True,
                details=f"Feedback text expresses positive praise ({text[:100]!r}) rather than a correction",
            )

        query_alignment_score = 1.0
        if query_text:
            q_tokens = _tokenize_content(query_text)
            fb_parts = [text] + [
                f"{c.get('entity_id') or ''} {c.get('entity_name') or ''} {c.get('attribute') or ''}"
                for c in claims
            ]
            f_tokens = _tokenize_content(" ".join(fb_parts))
            if q_tokens and f_tokens:
                overlap = len(q_tokens & f_tokens)
                query_alignment_score = round(overlap / max(1, min(len(q_tokens), 4)), 4)
                query_alignment_score = min(1.0, query_alignment_score)
                if overlap == 0:
                    return SemanticValidationResult(
                        requires_review=True,
                        reason="low_query_context_alignment",
                        query_alignment_score=0.0,
                        details=f"No token overlap between feedback/claims and original query {query_text[:100]!r}",
                    )

        # Contradictory claims targeting the same entity/attribute with differing values
        seen_targets: Dict[tuple[str, str], str] = {}
        for claim in claims:
            ent_key = str(claim.get("entity_id") or claim.get("entity_name") or "").strip().lower()
            attr_key = str(claim.get("attribute") or "").strip().lower()
            asserted = claim.get("asserted_value")
            if ent_key and attr_key and asserted is not None:
                norm_val = _normalize_claim_value(asserted)
                prev = seen_targets.get((ent_key, attr_key))
                if prev is not None and prev != norm_val:
                    return SemanticValidationResult(
                        requires_review=True,
                        reason="contradictory_claims_detected",
                        query_alignment_score=query_alignment_score,
                        has_contradiction=True,
                        details=f"Conflicting asserted values for {ent_key}.{attr_key}: {prev!r} vs {norm_val!r}",
                    )
                seen_targets[(ent_key, attr_key)] = norm_val

        if verdict in ("subjective", "insufficient_evidence", "partially_valid"):
            return SemanticValidationResult(
                requires_review=True,
                reason=f"adjudication_{verdict}",
                query_alignment_score=query_alignment_score,
                has_ambiguity=True,
                details=f"Upstream adjudication verdict is '{verdict}', requiring human review",
            )

        for claim in claims:
            if claim.get("source") == "unified_repair_synthesizer":
                return SemanticValidationResult(
                    requires_review=True,
                    reason="synthetic_claim_requires_review",
                    query_alignment_score=query_alignment_score,
                    has_ambiguity=True,
                    details="Synthetic fallback claim generated without explicit structured claim requires human review",
                )
            asserted = claim.get("asserted_value")
            if _is_placeholder_value(asserted) or not claim.get("attribute"):
                return SemanticValidationResult(
                    requires_review=True,
                    reason="ambiguous_or_incomplete_claim",
                    query_alignment_score=query_alignment_score,
                    has_ambiguity=True,
                    details=f"Claim has placeholder asserted value ({asserted!r}) or missing attribute",
                )

        if text and _HEDGING_VAGUE_RE.search(text):
            return SemanticValidationResult(
                requires_review=True,
                reason="ambiguous_hedging_feedback",
                query_alignment_score=query_alignment_score,
                has_ambiguity=True,
                details=f"Feedback contains uncertain/hedging language ({text[:100]!r})",
            )

        return SemanticValidationResult(
            requires_review=False,
            reason=None,
            query_alignment_score=query_alignment_score,
        )

    def _validate_value_bounds(self, claim: Dict[str, Any]) -> Optional[FactualConsistencyResult]:
        """Validate value format, no-op equality, and domain-plausible numeric bounds."""
        asserted = claim.get("asserted_value")
        rejected = claim.get("rejected_value")
        attr = str(claim.get("attribute") or "").strip().upper()

        if asserted is not None and rejected is not None and str(rejected).strip().lower() != "canonical":
            if _normalize_claim_value(asserted) == _normalize_claim_value(rejected):
                return FactualConsistencyResult(
                    is_consistent=False,
                    severity="HIGH",
                    reason="asserted_value_equals_rejected_value",
                    details=f"Asserted value {asserted!r} equals rejected value {rejected!r} for attribute '{attr}'",
                )

        num_val = _parse_float(asserted)
        if attr in _NUMERIC_ONLY_ATTRS and num_val is None:
            return FactualConsistencyResult(
                is_consistent=False,
                severity="HIGH",
                reason=f"invalid_numeric_format_for_{attr.lower()}",
                details=f"Expected numeric value for attribute '{attr}', got {asserted!r}",
            )

        if num_val is not None:
            if attr in ("TER", "EXPENSE_RATIO", "TOTAL_EXPENSE_RATIO", "EXIT_LOAD"):
                if num_val < 0 or num_val > 10:
                    return FactualConsistencyResult(
                        is_consistent=False,
                        severity="HIGH",
                        reason=f"implausible_{attr.lower()}_value ({num_val})",
                        details=f"Proposed {attr} value {num_val} falls outside plausible range [0, 10]",
                    )
            elif attr in ("NAV", "NET_ASSET_VALUE"):
                if num_val <= 0 or num_val > 50000:
                    return FactualConsistencyResult(
                        is_consistent=False,
                        severity="HIGH",
                        reason=f"implausible_nav_value ({num_val})",
                        details=f"Proposed {attr} value {num_val} falls outside plausible range (0, 50000]",
                    )
            elif attr in ("AUM", "AUM_CR"):
                if num_val <= 0:
                    return FactualConsistencyResult(
                        is_consistent=False,
                        severity="HIGH",
                        reason=f"implausible_aum_value ({num_val})",
                        details=f"Proposed {attr} value {num_val} must be positive (> 0)",
                    )
            elif attr in ("RETURN", "RETURNS", "CAGR", "1YR_RETURN", "3YR_RETURN", "5YR_RETURN"):
                if num_val < -100 or num_val > 500:
                    return FactualConsistencyResult(
                        is_consistent=False,
                        severity="HIGH",
                        reason=f"implausible_return_value ({num_val})",
                        details=f"Proposed {attr} value {num_val} falls outside plausible range [-100, 500]",
                    )
        return None

    async def _check_factual_consistency(
        self,
        record: UnifiedEvaluationRecord,
        db: Optional[Session],
        *,
        ctx: Optional[Dict[str, Any]] = None,
    ) -> FactualConsistencyResult:
        """Stage 3: Confirm Neo4j entity existence, attribute validity, value bounds, and freshness."""
        ctx = ctx or self._gather_context(record, db)
        claims = ctx["valid_claims"] or self._try_extract_claims(ctx)
        if not claims:
            return FactualConsistencyResult(
                is_consistent=False,
                severity="HIGH",
                reason="no_claims_to_verify",
                details="No structured correction claims available for factual verification",
            )

        first_review_issue: Optional[FactualConsistencyResult] = None
        now = datetime.now(timezone.utc)

        for claim in claims:
            attr = str(claim.get("attribute") or "").strip()
            if not is_safe_attribute_name(attr):
                return FactualConsistencyResult(
                    is_consistent=False,
                    severity="HIGH",
                    reason=f"invalid_attribute ({attr})",
                    attribute_valid=False,
                    details=f"Attribute '{attr}' failed domain whitelist / identifier safety check",
                )

            bounds_issue = self._validate_value_bounds(claim)
            if bounds_issue is not None:
                return bounds_issue

            entity_str = str(claim.get("entity_id") or claim.get("entity_name") or "").strip()
            if entity_str.lower() in _GENERIC_ENTITIES:
                if first_review_issue is None:
                    first_review_issue = FactualConsistencyResult(
                        is_consistent=False,
                        severity="MEDIUM",
                        reason="missing_or_generic_entity",
                        entity_exists=False,
                        attribute_valid=True,
                        details=f"Entity {entity_str!r} is missing or too generic to verify attribute '{attr}'",
                    )
                continue

            entity_data = await fetch_canonical_entity(entity_str)
            if entity_data["dependency_error"] is not None:
                if first_review_issue is None:
                    first_review_issue = FactualConsistencyResult(
                        is_consistent=False,
                        severity="MEDIUM",
                        reason="neo4j_dependency_unavailable",
                        entity_exists=None,
                        dependency_unavailable=True,
                        details=f"Neo4j lookup failed for entity {entity_str!r}: {entity_data['dependency_error']}",
                    )
                continue

            if not entity_data["found"]:
                if first_review_issue is None:
                    first_review_issue = FactualConsistencyResult(
                        is_consistent=False,
                        severity="MEDIUM",
                        reason="entity_not_found_in_canonical_graph",
                        entity_exists=False,
                        attribute_valid=True,
                        details=f"Entity {entity_str!r} not found in canonical Neo4j graph",
                    )
                continue

            labels = entity_data["labels"]
            if not is_attribute_valid_for_entity(attr, labels):
                return FactualConsistencyResult(
                    is_consistent=False,
                    severity="HIGH",
                    reason=f"invalid_attribute_for_entity_type ({attr} on {labels})",
                    entity_exists=True,
                    attribute_valid=False,
                    details=f"Attribute '{attr}' is not valid for Neo4j entity {entity_str!r} with labels {labels}",
                )

            props = entity_data["properties"]
            found_attr, canonical_val = _extract_attribute_from_props(props, attr)
            if found_attr and canonical_val is not None:
                c_num = _parse_float(canonical_val)
                p_num = _parse_float(claim.get("asserted_value"))
                if c_num and p_num and c_num > 0 and (p_num / c_num >= 10.0 or c_num / p_num >= 10.0):
                    return FactualConsistencyResult(
                        is_consistent=False,
                        severity="HIGH",
                        reason=f"value_exaggerated_vs_canonical (proposed={p_num}, canonical={c_num})",
                        entity_exists=True,
                        attribute_valid=True,
                        details=f"Proposed value {p_num} for {entity_str!r}.{attr} deviates >=10x from canonical {c_num}",
                    )

            # Temporal validity (data freshness) check
            is_explicit_stale = bool(props.get("is_stale")) if isinstance(props, dict) else False
            updated_dt = _parse_iso_datetime(entity_data.get("updated_at"))
            age_days = (now - updated_dt).days if updated_dt is not None else None
            if is_explicit_stale or (age_days is not None and age_days > MAX_CANONICAL_AGE_DAYS):
                if first_review_issue is None:
                    stale_detail = (
                        f"Canonical node {entity_str!r} is marked stale"
                        if is_explicit_stale
                        else f"Canonical node {entity_str!r} is {age_days} days old (> {MAX_CANONICAL_AGE_DAYS} day limit)"
                    )
                    first_review_issue = FactualConsistencyResult(
                        is_consistent=False,
                        severity="MEDIUM",
                        reason="stale_canonical_data",
                        entity_exists=True,
                        attribute_valid=True,
                        temporal_valid=False,
                        details=stale_detail,
                    )

        if first_review_issue is not None:
            return first_review_issue

        return FactualConsistencyResult(
            is_consistent=True,
            severity=None,
            reason=None,
            entity_exists=True,
            attribute_valid=True,
            temporal_valid=True,
        )

    async def _cross_reference_canonical(
        self,
        record: UnifiedEvaluationRecord,
        db: Optional[Session],
        *,
        ctx: Optional[Dict[str, Any]] = None,
    ) -> CanonicalCrossRefResult:
        """Stage 4: Query FAISS vector store for semantically similar documents and score alignment."""
        ctx = ctx or self._gather_context(record, db)
        claims = ctx["valid_claims"]
        primary = claims[0] if claims else {}
        entity = str(primary.get("entity_name") or primary.get("entity_id") or "").strip()
        attr = str(primary.get("attribute") or "").strip()
        asserted = str(primary.get("asserted_value") or "").strip()

        query_parts = [p for p in (entity, attr, asserted, ctx["feedback_text"]) if p]
        query_str = " ".join(query_parts).strip()
        if not query_str:
            return CanonicalCrossRefResult(
                alignment_score=0.0,
                reason="Low canonical alignment",
                matched_documents=0,
                details="No entity, attribute, asserted value, or feedback text available for FAISS lookup",
            )

        try:
            from app.vector.client import get_vector_store
            vstore = get_vector_store()
            docs = await vstore.search(query_str, top_k=5)
        except Exception as exc:
            logger.warning("FAISS canonical cross-reference failed: %s", exc)
            get_validation_metrics().record_dependency_error("faiss")
            return CanonicalCrossRefResult(
                alignment_score=0.0,
                reason="faiss_dependency_unavailable",
                matched_documents=0,
                dependency_unavailable=True,
                details=f"FAISS vector search failed for {query_str[:100]!r}: {exc}",
            )

        if not docs:
            return CanonicalCrossRefResult(
                alignment_score=0.0,
                reason="Low canonical alignment",
                matched_documents=0,
                details=f"No matching documents found in FAISS vector store for {query_str[:100]!r}",
            )

        best_score = 0.0
        entity_tokens = _tokenize_content(entity)
        asserted_num = _parse_float(asserted)
        asserted_low = asserted.lower()

        for doc in docs:
            raw_score = float(doc.get("score") or 0.0)
            doc_score = max(0.0, min(1.0, raw_score))
            doc_text = str(doc.get("text") or doc.get("verbatim_text") or doc.get("snippet") or "")
            doc_low = doc_text.lower()

            entity_matched = bool(entity_tokens) and any(tok in doc_low for tok in entity_tokens)
            value_matched = bool(asserted_low) and asserted_low in doc_low

            if entity_matched and not value_matched and asserted_num is not None:
                # Check nearby numbers in matching document for corroboration vs contradiction
                doc_nums = [
                    float(m.replace(",", ""))
                    for m in re.findall(r"\b\d+(?:,\d+)*(?:\.\d+)?\b", doc_text)
                ]
                if doc_nums:
                    best_num_sim = max(compute_value_similarity(dn, asserted_num) for dn in doc_nums)
                    if best_num_sim >= 0.85:
                        value_matched = True
                    else:
                        doc_score = min(doc_score, best_num_sim)

            if entity_matched and value_matched:
                doc_score = max(doc_score, 0.85)

            best_score = max(best_score, doc_score)

        best_score = round(best_score, 4)
        reason = "Low canonical alignment" if best_score < CANONICAL_ALIGNMENT_THRESHOLD else None
        details = (
            f"Best FAISS alignment score {best_score:.2f} across {len(docs)} doc(s) is below {CANONICAL_ALIGNMENT_THRESHOLD:.2f} threshold"
            if reason
            else None
        )
        return CanonicalCrossRefResult(
            alignment_score=best_score,
            reason=reason,
            matched_documents=len(docs),
            details=details,
        )


_feedback_validator: Optional[FeedbackValidator] = None


def get_feedback_validator() -> FeedbackValidator:
    """Get or create the FeedbackValidator singleton."""
    global _feedback_validator
    if _feedback_validator is None:
        _feedback_validator = FeedbackValidator()
    return _feedback_validator


async def validate_feedback_correctness(
    record: UnifiedEvaluationRecord,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Public helper to validate feedback correctness before triggering repair."""
    validator = get_feedback_validator()
    return await validator.validate_feedback_correctness(record=record, db=db)
