"""
Tiered evaluation routing engine.
"""
import re
from typing import Any, Dict, List, Optional
from .config import RepairConfig
from .schemas import EvaluationResult
from .logging import get_repair_logger, log_step_info, log_step_debug

logger = get_repair_logger("evaluator")

_NUMBER_RE = re.compile(r"[-+]?\d[\d,]*(?:\.\d+)?%?")
_NEGATION_RE = re.compile(r"\b(?:no|not|never|none|nil|zero|without|exempt)\b", re.IGNORECASE)
_STOPWORDS = frozenset({"the", "of", "and", "in", "for", "to", "a", "an", "is", "are", "was", "as", "by"})


class TieredEvaluator:
    def __init__(self, config: RepairConfig):
        """Initialize a new instance of TieredEvaluator.

        Args:
            config (RepairConfig): Configuration dictionary or settings object.
        """
        self.config = config

    @staticmethod
    def _extract_numbers(text: str) -> List[tuple[float, bool]]:
        """Extract numeric values paired with whether they carry a percent sign."""
        parsed: List[tuple[float, bool]] = []
        for tok in _NUMBER_RE.findall(text or ""):
            is_pct = tok.endswith("%")
            num_str = tok.rstrip("%").replace(",", "")
            try:
                parsed.append((float(num_str), is_pct))
            except ValueError:
                continue
        return parsed

    @classmethod
    def _claim_supported_in_text(cls, claimed_str: str, response_text: str) -> tuple[bool, str]:
        """Check whether claimed_value aligns with response_text using normalized matching."""
        claimed_norm = " ".join(claimed_str.lower().split())
        response_norm = " ".join(response_text.lower().split())
        if not claimed_norm:
            return True, "No claim to verify"

        # 1. Exact/substring match, guarded against immediate negation contradictions
        if claimed_norm in response_norm:
            if not _NEGATION_RE.search(claimed_norm):
                # Check if claimed value is immediately negated in the response (e.g., "not 1.25%")
                neg_pat = re.compile(
                    r"\b(?:not|never|no|without)\s+" + re.escape(claimed_norm),
                    re.IGNORECASE,
                )
                if neg_pat.search(response_norm):
                    return False, "Claimed value is negated in synthesis text"
            return True, "Synthesis conforms to factual constraints"

        # 2. Numeric normalization with tolerance (handles commas, trailing zeros, and % formatting)
        claim_nums = cls._extract_numbers(claimed_norm)
        resp_nums = cls._extract_numbers(response_norm)
        if claim_nums and resp_nums:
            for c_val, c_pct in claim_nums:
                matched = False
                for r_val, r_pct in resp_nums:
                    tol = max(1e-4, abs(c_val) * 1e-3)
                    if abs(c_val - r_val) <= tol and (c_pct == r_pct or not c_pct or not r_pct):
                        matched = True
                        break
                    # Handle ratio-to-percentage equivalence (e.g. 0.01 vs 1%)
                    if c_pct != r_pct:
                        scaled_c = c_val / 100.0 if c_pct else c_val * 100.0
                        if abs(scaled_c - r_val) <= max(1e-4, abs(scaled_c) * 1e-3):
                            matched = True
                            break
                if not matched:
                    return False, f"Numeric claimed value ({claimed_str}) contradicts synthesis numbers"
            return True, "Claimed numeric value verified within tolerance"

        # 3. Lexical content-token overlap for multi-word entity/category claims
        tokens = [t for t in re.findall(r"[a-z0-9]+", claimed_norm) if t not in _STOPWORDS]
        if len(tokens) >= 2:
            matched_tokens = sum(1 for tok in tokens if re.search(rf"\b{re.escape(tok)}\b", response_norm))
            ratio = matched_tokens / len(tokens)
            if ratio >= 0.8 and not (_NEGATION_RE.search(response_norm) and not _NEGATION_RE.search(claimed_norm)):
                return True, f"Multi-token claim aligned ({matched_tokens}/{len(tokens)} tokens)"

        return False, "Claimed value contradicts synthesis text"

    def evaluate(self, response_id: str, evidence_pack: Dict[str, Any]) -> EvaluationResult:
        """Evaluate query response quality, accuracy, and compliance.

        Args:
            response_id (str): Unique identifier of the response.
            evidence_pack (Dict[str, Any]): The evidence pack.

        Returns:
            EvaluationResult: Resulting EvaluationResult instance.
        """
        query = evidence_pack.get("query", "")
        response = evidence_pack.get("response_text", "")
        claimed = evidence_pack.get("claimed_value")
        expected = evidence_pack.get("expected_value")
        log_step_info(logger, "EVALUATION_START", "Evaluating response %s with claimed_value=%s", response_id, claimed)

        if claimed is not None and str(claimed).strip():
            supported, reason = self._claim_supported_in_text(str(claimed), response)
            if not supported:
                res = EvaluationResult(
                    response_id=response_id,
                    verdict="REVISE",
                    tier="TIER_1A",
                    confidence=0.95,
                    details={"reason": reason, "query": query[:120]},
                )
                log_step_info(logger, "EVALUATION_COMPLETE", "Response %s evaluated: verdict=REVISE tier=TIER_1A conf=0.95", response_id)
                return res

        if expected is not None and str(expected).strip():
            supported, reason = self._claim_supported_in_text(str(expected), response)
            if not supported:
                res = EvaluationResult(
                    response_id=response_id,
                    verdict="REVISE",
                    tier="TIER_1B",
                    confidence=0.92,
                    details={"reason": f"Expected canonical value missing: {reason}"},
                )
                log_step_info(logger, "EVALUATION_COMPLETE", "Response %s evaluated: verdict=REVISE tier=TIER_1B conf=0.92", response_id)
                return res

        res = EvaluationResult(
            response_id=response_id,
            verdict="PASS",
            tier="TIER_1A",
            confidence=0.90,
            details={"reason": "Synthesis conforms to factual constraints"},
        )
        log_step_info(logger, "EVALUATION_COMPLETE", "Response %s evaluated: verdict=PASS tier=TIER_1A conf=0.90", response_id)
        return res
