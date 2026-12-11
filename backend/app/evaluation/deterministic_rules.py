# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
# 
# Author: NuSummit Developers
#
# ===========================================================================

"""
deterministic_rules.py
======================
Tier 1A deterministic evaluation rules and STOP-1 gating.
Executes non-LLM, rule-based verification:
  - C02: Source Currency (freshness of data)
  - C03: Numeric Accuracy (extracts numbers, checks deviation against retrieved chunks)
  - F06: Citation Integrity (verifies cited chunk identifiers exist in retrieved evidence)
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import logging
import re
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger("app.evaluation.deterministic_rules")

_MONTH_NAMES = (
    r"Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
    r"Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?"
)


def _strip_non_metric_numbers(text: str) -> str:
    """Remove citation tags, dates, years, FY/quarter codes, and list ordinals before number extraction."""
    if not text:
        return ""
    cleaned = re.sub(r"\[(?:source|chunk_id|chunk|src|p)?\s*:?\s*[A-Za-z0-9_.\-]+\]", " ", text)
    cleaned = re.sub(r"\bC_\d+\b|\bchunk_\d+\b|\bsrc\.\d+\b", " ", cleaned)
    # List bullets / numbered steps at line starts (e.g. "1. Overview", "Step 2:")
    cleaned = re.sub(r"(?m)^\s*\d{1,2}[\.\)]\s+", " ", cleaned)
    cleaned = re.sub(r"(?i)\b(?:step|clause|section|rule|regulation|article|table|figure|page|p\.)\s*\d+(?:\.\d+)*\b", " ", cleaned)
    # Fiscal/quarter codes and numeric dates
    cleaned = re.sub(r"(?i)\b(?:FY|CY)\s*['\-]?\d{2,4}(?:-\d{2,4})?\b|\bQ[1-4]\b", " ", cleaned)
    cleaned = re.sub(r"\b\d{1,4}[/-]\d{1,2}[/-]\d{1,4}\b", " ", cleaned)
    cleaned = re.sub(rf"(?i)\b\d{{1,2}}(?:st|nd|rd|th)?\s+(?:{_MONTH_NAMES})(?:\s+\d{{2,4}})?\b", " ", cleaned)
    cleaned = re.sub(rf"(?i)\b(?:{_MONTH_NAMES})\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,?\s+\d{{4}})?\b", " ", cleaned)
    # Calendar year spans (e.g. 2024-25) and contextual years (e.g. "in 2025", "circular 2024")
    cleaned = re.sub(r"\b(?:19|20)\d{2}-\d{2,4}\b", " ", cleaned)
    cleaned = re.sub(r"(?i)\b(?:in|since|from|before|after|until|till|year|dated|circa|sebi|amfi|circular)\s+(?:19|20)\d{2}\b", " ", cleaned)
    # Ordinals (1st, 2nd, 3rd, 10th)
    cleaned = re.sub(r"\b\d+(?:st|nd|rd|th)\b", " ", cleaned, flags=re.IGNORECASE)
    return cleaned


def _parse_iso_age_days(ts: Any, now: Optional[datetime] = None) -> Optional[int]:
    """Compute non-negative age in days from an ISO date/datetime value."""
    if not ts or not isinstance(ts, str):
        return None
    val = ts.strip()
    if not val:
        return None
    try:
        dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ref = now or datetime.now(timezone.utc)
        return max(0, (ref - dt).days)
    except Exception:
        return None


class RuleVerdict(str, Enum):
    """Evaluation verdict for a rule."""
    PASS = "PASS"
    FAIL = "FAIL"
    INCONCLUSIVE = "INCONCLUSIVE"


@dataclass
class RuleResult:
    """Result of a single deterministic rule evaluation."""
    rule_id: str
    rule_name: str
    verdict: RuleVerdict
    confidence: float
    evidence: Dict[str, Any]
    explanation: str


class DeterministicRuleEngine:
    """
    Tier 1A deterministic evaluation rules.
    Catches common failures with 0 LLM tokens.
    """

    DEFAULT_SOURCE_MAX_AGE_DAYS = 7
    DEFAULT_NUMERIC_DEVIATION_PCT = 0.05  # 5%

    def __init__(
        self,
        source_max_age_days: int = DEFAULT_SOURCE_MAX_AGE_DAYS,
        numeric_deviation_threshold: float = DEFAULT_NUMERIC_DEVIATION_PCT
    ):
        """Initialize a new instance of DeterministicRuleEngine.

        Args:
            source_max_age_days (int): Collection or list of source max age days.
            numeric_deviation_threshold (float): The numeric deviation threshold.
        """
        self.source_max_age_days = source_max_age_days
        self.numeric_deviation_threshold = numeric_deviation_threshold

    def evaluate_source_currency(self, evidence_pack: Dict[str, Any]) -> RuleResult:
        """Rule C02: Source Currency
        Checks if source age in days exceeds threshold.

        Args:
            evidence_pack (Dict[str, Any]): The evidence pack.

        Returns:
            RuleResult: Resulting RuleResult instance.
        """
        source_age_days = evidence_pack.get("source_age_days")
        if source_age_days is None:
            # Check metadata or D2 source versions
            source_versions = evidence_pack.get("source_versions", {})
            if isinstance(source_versions, dict) and "age_days" in source_versions:
                source_age_days = source_versions["age_days"]

        if source_age_days is None:
            candidate_ages: List[int] = []
            top_age = _parse_iso_age_days(evidence_pack.get("source_updated_at"))
            if top_age is not None:
                candidate_ages.append(top_age)
            for ch in evidence_pack.get("chunks") or []:
                if not isinstance(ch, dict):
                    continue
                if ch.get("source_age_days") is not None:
                    try:
                        candidate_ages.append(max(0, int(ch["source_age_days"])))
                    except (TypeError, ValueError):
                        pass
                    continue
                meta = ch.get("metadata") if isinstance(ch.get("metadata"), dict) else {}
                for ts_key in ("source_updated_at", "updated_at", "indexed_at"):
                    age = _parse_iso_age_days(ch.get(ts_key) or meta.get(ts_key))
                    if age is not None:
                        candidate_ages.append(age)
                        break
            if candidate_ages:
                source_age_days = max(candidate_ages)

        if source_age_days is None:
            return RuleResult(
                rule_id="C02_SOURCE_CURRENCY",
                rule_name="Source Currency",
                verdict=RuleVerdict.INCONCLUSIVE,
                confidence=0.0,
                evidence={},
                explanation="source_age_days not provided in evidence pack"
            )

        if source_age_days <= self.source_max_age_days:
            return RuleResult(
                rule_id="C02_SOURCE_CURRENCY",
                rule_name="Source Currency",
                verdict=RuleVerdict.PASS,
                confidence=1.0,
                evidence={
                    "source_age_days": source_age_days,
                    "threshold_days": self.source_max_age_days
                },
                explanation=f"Source is {source_age_days} days old (within {self.source_max_age_days} day limit)"
            )
        else:
            return RuleResult(
                rule_id="C02_SOURCE_CURRENCY",
                rule_name="Source Currency",
                verdict=RuleVerdict.FAIL,
                confidence=1.0,
                evidence={
                    "source_age_days": source_age_days,
                    "threshold_days": self.source_max_age_days
                },
                explanation=f"Source is {source_age_days} days old (exceeds {self.source_max_age_days} day threshold)"
            )

    def evaluate_numeric_accuracy(
        self,
        response_text: str,
        evidence_pack: Dict[str, Any],
        chunk_store: Any = None
    ) -> RuleResult:
        """Rule C03: Numeric Accuracy
        Extracts metric numbers from response and verifies against retrieved chunks/facts
        using dimension-aware unit normalization (%, bps, Cr, Lakh) and same-unit derived sums.

        Args:
            response_text (str): The response text.
            evidence_pack (Dict[str, Any]): The evidence pack.
            chunk_store (Any): The chunk store.

        Returns:
            RuleResult: Resulting RuleResult instance.
        """
        response_items = self._extract_normalized_metrics(response_text)
        response_numbers = [raw for raw, _, _ in response_items]
        if not response_numbers:
            return RuleResult(
                rule_id="C03_NUMERIC_ACCURACY",
                rule_name="Numeric Accuracy",
                verdict=RuleVerdict.INCONCLUSIVE,
                confidence=0.0,
                evidence={},
                explanation="No numerical values found in response text"
            )

        # Gather dimension-aware source values from evidence_pack
        source_by_dim: Dict[str, List[float]] = {"percent": [], "lakh": [], "plain": []}
        all_raw_sources: List[float] = []
        source_texts: List[str] = []

        if "source_numbers" in evidence_pack:
            for n in evidence_pack["source_numbers"]:
                try:
                    val = float(n)
                    source_by_dim["plain"].append(val)
                    all_raw_sources.append(val)
                except (TypeError, ValueError):
                    pass
        if "chunks" in evidence_pack:
            for ch in evidence_pack["chunks"]:
                if isinstance(ch, dict):
                    text_content = str(
                        ch.get("text")
                        or ch.get("content")
                        or ch.get("verbatim_text")
                        or ch.get("snippet")
                        or ""
                    )
                else:
                    text_content = str(ch)
                if text_content:
                    source_texts.append(text_content)
        if "context" in evidence_pack and evidence_pack["context"]:
            source_texts.append(str(evidence_pack["context"]))
        if "structured_rows" in evidence_pack:
            for row in evidence_pack["structured_rows"]:
                if isinstance(row, dict):
                    for v in row.values():
                        source_texts.append(str(v))
        if "facts" in evidence_pack or "graph_facts" in evidence_pack:
            raw_facts = evidence_pack.get("facts") or evidence_pack.get("graph_facts") or []
            for gf in raw_facts:
                if isinstance(gf, dict):
                    stmt = gf.get("statement") or f"{gf.get('subject', '')} {gf.get('predicate', '')} {gf.get('object', '')}"
                else:
                    stmt = getattr(gf, "statement", "")
                if stmt:
                    source_texts.append(str(stmt))

        for src_text in source_texts:
            for raw_val, norm_val, dim in self._extract_normalized_metrics(src_text):
                source_by_dim.setdefault(dim, []).append(norm_val)
                all_raw_sources.append(raw_val)

        if not all_raw_sources:
            return RuleResult(
                rule_id="C03_NUMERIC_ACCURACY",
                rule_name="Numeric Accuracy",
                verdict=RuleVerdict.INCONCLUSIVE,
                confidence=0.0,
                evidence={"response_numbers": response_numbers},
                explanation="No reference numbers found in source context to verify against"
            )

        # Build same-dimension comparison pools (including same-unit derived sums/differences)
        pools_by_dim: Dict[str, List[float]] = {}
        for dim, vals in source_by_dim.items():
            distinct_vals = list(dict.fromkeys(vals))
            derived: List[float] = []
            if 2 <= len(distinct_vals) <= 30:
                for i in range(len(distinct_vals)):
                    for j in range(i + 1, len(distinct_vals)):
                        a, b = distinct_vals[i], distinct_vals[j]
                        derived.append(a + b)
                        derived.append(abs(a - b))
            pools_by_dim[dim] = distinct_vals + derived

        # Plain pool also admits normalized numbers when source omits unit formatting
        all_distinct_raw = list(dict.fromkeys(all_raw_sources))
        plain_pool = pools_by_dim.get("plain", []) + all_distinct_raw

        mismatches = []
        for raw_resp, norm_resp, dim in response_items:
            dim_pool = pools_by_dim.get(dim) or []
            if dim == "plain":
                target_val = raw_resp
                candidate_pool = plain_pool
            else:
                # For explicit unit metrics (%, bps, Cr, Lakh), require match in same dimension,
                # or plain numbers only when source had no explicit unit in that dimension.
                target_val = norm_resp
                candidate_pool = dim_pool if dim_pool else plain_pool

            closest_source = self._find_closest_number(target_val, candidate_pool)
            if closest_source is None:
                continue
            if closest_source == 0.0:
                deviation_pct = abs(target_val)
            else:
                deviation_pct = abs(target_val - closest_source) / abs(closest_source)

            if deviation_pct > self.numeric_deviation_threshold:
                mismatches.append({
                    "response_value": raw_resp,
                    "source_value": closest_source,
                    "deviation_pct": round(deviation_pct, 4)
                })

        if mismatches:
            return RuleResult(
                rule_id="C03_NUMERIC_ACCURACY",
                rule_name="Numeric Accuracy",
                verdict=RuleVerdict.FAIL,
                confidence=1.0,
                evidence={
                    "mismatches": mismatches,
                    "threshold_pct": self.numeric_deviation_threshold
                },
                explanation=f"Numeric mismatch detected: {len(mismatches)} values deviate from source"
            )
        else:
            return RuleResult(
                rule_id="C03_NUMERIC_ACCURACY",
                rule_name="Numeric Accuracy",
                verdict=RuleVerdict.PASS,
                confidence=1.0,
                evidence={"verified_numbers": len(response_numbers)},
                explanation=f"All {len(response_numbers)} numeric values match retrieved sources"
            )

    def evaluate_citation_integrity(
        self,
        response_text: str,
        evidence_pack: Dict[str, Any]
    ) -> RuleResult:
        """Rule F06: Citation Integrity
        Verifies that citation identifiers in the response resolve to retrieved chunks.

        Args:
            response_text (str): The response text.
            evidence_pack (Dict[str, Any]): The evidence pack.

        Returns:
            RuleResult: Resulting RuleResult instance.
        """
        citation_ids = self._extract_citation_ids(response_text)
        if not citation_ids:
            return RuleResult(
                rule_id="F06_CITATION_INTEGRITY",
                rule_name="Citation Integrity",
                verdict=RuleVerdict.INCONCLUSIVE,
                confidence=0.0,
                evidence={},
                explanation="No citations found in response text"
            )

        chunk_ids = set(evidence_pack.get("chunk_ids") or [])
        if not chunk_ids and isinstance(evidence_pack.get("chunks"), list):
            for idx, ch in enumerate(evidence_pack["chunks"], start=1):
                if isinstance(ch, dict):
                    cid = ch.get("chunk_id") or ch.get("id")
                    if cid:
                        chunk_ids.add(str(cid))
        if not chunk_ids:
            return RuleResult(
                rule_id="F06_CITATION_INTEGRITY",
                rule_name="Citation Integrity",
                verdict=RuleVerdict.INCONCLUSIVE,
                confidence=0.0,
                evidence={"citations": citation_ids},
                explanation="No retrieved chunk IDs provided to verify citations against"
            )

        broken_citations = []
        for cid in citation_ids:
            if cid in chunk_ids:
                continue
            if cid.isdigit():
                idx_num = int(cid)
                if f"src.{cid}" in chunk_ids or (1 <= idx_num <= len(chunk_ids)):
                    continue
            elif cid.startswith("src."):
                num_part = cid.split(".", 1)[1]
                if num_part.isdigit() and 1 <= int(num_part) <= len(chunk_ids):
                    continue
            broken_citations.append(cid)

        if broken_citations:
            return RuleResult(
                rule_id="F06_CITATION_INTEGRITY",
                rule_name="Citation Integrity",
                verdict=RuleVerdict.FAIL,
                confidence=1.0,
                evidence={
                    "broken_citations": broken_citations,
                    "total_citations": len(citation_ids),
                    "retrieved_chunk_ids": list(chunk_ids)
                },
                explanation=f"{len(broken_citations)} citation(s) do not resolve to retrieved chunks"
            )
        else:
            return RuleResult(
                rule_id="F06_CITATION_INTEGRITY",
                rule_name="Citation Integrity",
                verdict=RuleVerdict.PASS,
                confidence=1.0,
                evidence={"verified_citations": len(citation_ids)},
                explanation=f"All {len(citation_ids)} citations successfully verified"
            )

    def evaluate_all(
        self,
        response_text: str,
        evidence_pack: Dict[str, Any],
        chunk_store: Any = None
    ) -> List[RuleResult]:
        """Run all Tier 1A deterministic rules.

        Args:
            response_text (str): The response text.
            evidence_pack (Dict[str, Any]): The evidence pack.
            chunk_store (Any): The chunk store.

        Returns:
            List[RuleResult]: List of resulting items or records.
        """
        return [
            self.evaluate_source_currency(evidence_pack),
            self.evaluate_numeric_accuracy(response_text, evidence_pack, chunk_store),
            self.evaluate_citation_integrity(response_text, evidence_pack)
        ]

    def should_stop(self, results: List[RuleResult]) -> bool:
        """STOP-1 gate decision.
        If ANY rule returns FAIL with confidence >= 0.9, stop immediately (0 LLM tokens).

        Args:
            results (List[RuleResult]): Collection or list of results.

        Returns:
            bool: True if condition is met or operation succeeded, False otherwise.
        """
        critical_failures = [
            r for r in results
            if r.verdict == RuleVerdict.FAIL and r.confidence >= 0.9
        ]
        return len(critical_failures) > 0

    # Helpers
    def _extract_normalized_metrics(self, text: str) -> List[Tuple[float, float, str]]:
        """Extract metric numeric values with unit-normalized values and dimension tags.

        Returns tuples of `(raw_val, norm_val, dim)` where `dim` is one of:
        - `"percent"`: `%` (kept) or `bps` (`raw_val / 100.0`)
        - `"lakh"`: `L`/`Lakh` (kept) or `Cr`/`Crore` (`raw_val * 100.0`)
        - `"plain"`: dimensionless number
        """
        if not text:
            return []
        cleaned = _strip_non_metric_numbers(text)
        pattern = (
            r"(?:₹|Rs\.?\s*)?(\d+(?:,\d+)*(?:\.\d+)?)"
            r"\s*(%|bps|crores?|cr\.?(?!\w)|lakhs?|l\b)?"
        )
        items: List[Tuple[float, float, str]] = []
        for num_str, unit in re.findall(pattern, cleaned, flags=re.IGNORECASE):
            if not num_str:
                continue
            try:
                raw_val = float(num_str.replace(",", ""))
            except ValueError:
                continue
            unit_low = (unit or "").strip().lower().rstrip(".")
            if unit_low == "bps":
                items.append((raw_val, raw_val / 100.0, "percent"))
            elif unit_low == "%":
                items.append((raw_val, raw_val, "percent"))
            elif unit_low in ("cr", "crore", "crores"):
                items.append((raw_val, raw_val * 100.0, "lakh"))
            elif unit_low in ("l", "lakh", "lakhs"):
                items.append((raw_val, raw_val, "lakh"))
            else:
                items.append((raw_val, raw_val, "plain"))
        return items

    def _extract_numbers(self, text: str) -> List[float]:
        """Extract metric numbers after filtering non-metric citations, dates, and list indices.

        Args:
            text (str): Input text content.

        Returns:
            List[float]: List of resulting items or records.
        """
        return [raw_val for raw_val, _, _ in self._extract_normalized_metrics(text)]

    def _find_closest_number(self, target: float, numbers: List[float]) -> Optional[float]:
        """Find closest number.

        Args:
            target (float): The target.
            numbers (List[float]): Collection or list of numbers.

        Returns:
            Optional[float]: Matching object or record if found, None otherwise.
        """
        if not numbers:
            return None
        return min(numbers, key=lambda x: abs(x - target))

    def _extract_citation_ids(self, text: str) -> List[str]:
        """Extract citation ids including C_*, chunk_*, src.*, and [N] markers.

        Args:
            text (str): Input text content.

        Returns:
            List[str]: List of resulting items or records.
        """
        pattern = r"\[(?:source|chunk_id|chunk):\s*([A-Za-z0-9_.\-]+)\]|\[(src\.\d+|C_\d+|chunk_\d+|\d{1,3})\]"
        matches = re.findall(pattern, text or "")
        citations = []
        for m1, m2 in matches:
            cid = m1 or m2
            if not cid:
                continue
            if cid.startswith(("C_", "chunk_", "src.")) or (cid.isdigit() and 1 <= int(cid) <= 999):
                citations.append(cid)
        return citations
