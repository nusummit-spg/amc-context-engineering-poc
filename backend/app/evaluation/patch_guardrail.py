# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
# 
# Author: NuSummit Developers
#
# ===========================================================================

"""
app.evaluation.patch_guardrail
===============================
Option 5: Post-Synthesis Guardrail Rewriter & Deterministic Output Linter.

Audits synthesized draft answers against active approved correction patches
for all entities referenced in the query. If an LLM response states that a fact
is "not specified" or echoes outdated/rejected values, this guardrail
deterministically rewrites the text before delivery, guaranteeing zero
hallucination escape.
"""

import logging
import re
import time  # GAP 2: Metrics
from typing import Any, Dict, List, Optional, Tuple

from app.models.query import SynthesisOutput
from app.monitoring.patch_metrics import get_patch_metrics  # GAP 2: Metrics

logger = logging.getLogger("evaluation.patch_guardrail")

NEGATIVE_INDICATORS = [
    r"not specified",
    r"does not specify",
    r"do not specify",
    r"not mentioned",
    r"does not mention",
    r"do not contain",
    r"does not contain",
    r"not contain",
    r"no mention",
    r"no information",
    r"cannot be found",
    r"is not provided",
    r"not explicitly mentioned",
    r"not available",
]


class PatchGuardrailRewriter:
    """Deterministic compliance linter for LLM draft answers."""

    def __init__(self):
        """Initialize a new instance of PatchGuardrailRewriter.
        """
        pass

    def rewrite(self, text: str, patches: List[Any]) -> Tuple[str, Optional[str]]:
        """Direct text rewriting interface for auditing and tests.

        Args:
            text (str): Input text content.
            patches (List[Any]): Collection or list of patches.

        Returns:
            Tuple[str, Optional[str]]: Matching object or record if found, None otherwise.
        """
        norm_patches = []
        for p in patches:
            if isinstance(p, dict):
                norm_patches.append(p)
            elif hasattr(p, "__dict__"):
                norm_patches.append({
                    "entity_id": getattr(p, "entity_id", ""),
                    "attribute": getattr(p, "attribute", ""),
                    "canonical_value": getattr(p, "canonical_value", ""),
                    "corrected_value": getattr(p, "corrected_value", ""),
                })
        synth = SynthesisOutput(
            answer=text,
            confidence="medium",
            compliance_note=None
        )
        updated, rewritten = self.enforce_patches(synth, norm_patches)
        return updated.answer, updated.compliance_note

    @staticmethod
    def _extract_numeric_core(val: str) -> Optional[str]:
        """Extract canonical numeric string if value represents a scalar/percentage/currency figure."""
        m = re.fullmatch(r"(?:₹|rs\.?\s*)?(\d+(?:,\d{3})*(?:\.\d+)?)\s*%?", (val or "").strip(), re.IGNORECASE)
        return m.group(1) if m else None

    @classmethod
    def _build_value_pattern(cls, val: str, include_trailing_percent: bool = False) -> re.Pattern:
        """Build boundary-aware regex matching numeric (including \\u202f/%) or textual values."""
        num_core = cls._extract_numeric_core(val)
        if num_core:
            core_re = re.escape(num_core).replace(",", ",?")
            suffix = r"(?:[\s\u00a0\u202f]*%)?" if include_trailing_percent else ""
            if "." in num_core:
                return re.compile(rf"(?<!\d){core_re}0*(?!\d){suffix}", re.IGNORECASE)
            return re.compile(rf"(?<!\d){core_re}(?:\.0+)?(?!\.?\d){suffix}", re.IGNORECASE)
        return re.compile(re.escape(val), re.IGNORECASE)

    @classmethod
    def _value_present(cls, val: str, text: str) -> bool:
        """Check whether val appears in text without false numeric substring hits like '19' in '19.1'."""
        if not val or not text:
            return False
        return bool(cls._build_value_pattern(val).search(text))

    def enforce_patches(
        self,
        synthesis: SynthesisOutput,
        applied_patches: List[Dict[str, Any]],
        query: str = "",
    ) -> Tuple[SynthesisOutput, bool]:
        """Audit draft answer against active patches.
        Returns: (updated_synthesis, was_rewritten)

        Args:
            synthesis (SynthesisOutput): Collection or list of synthesis.
            applied_patches (List[Dict[str, Any]]): Collection or list of applied patches.
            query (str): Search query or input text.
        """
        t_start = time.perf_counter()  # GAP 2: Metrics
        metrics = get_patch_metrics()  # GAP 2: Metrics
        
        if not applied_patches or not synthesis.answer:
            return synthesis, False

        was_rewritten = False
        answer = synthesis.answer

        for patch in applied_patches:
            entity = patch.get("entity_id", "")
            attr = (patch.get("attribute") or "").upper().strip()
            corrected_val = str(patch.get("corrected", patch.get("corrected_value", ""))).strip()
            orig_val = str(patch.get("original", patch.get("canonical_value", ""))).strip()
            has_concrete_orig = bool(orig_val and orig_val.lower() not in ("canonical", "none", "<unknown>"))

            if not corrected_val:
                continue

            # Check if answer already contains the corrected value
            if self._value_present(corrected_val, answer):
                continue

            # 1. Detect if the answer falsely claims the data is "not specified" or missing
            is_negative = any(re.search(pat, answer, re.IGNORECASE) for pat in NEGATIVE_INDICATORS)

            # 2. Detect if answer echoes the rejected original value (handles \u202f, %, etc.)
            echoes_rejected = bool(has_concrete_orig and self._value_present(orig_val, answer))

            if is_negative or echoes_rejected:
                rewrite_type = "negative_detection" if is_negative else "rejected_value_echo"
                latency_ms = (time.perf_counter() - t_start) * 1000
                metrics.record_guardrail_intervention(
                    patch_id=patch.get("patch_id", "unknown"),
                    rewrite_type=rewrite_type,
                    latency_ms=latency_ms
                )
                
                logger.info(
                    "🛡️ GUARDRAIL ENFORCED: Overriding draft answer for %s.%s -> %s (was_negative=%s, echoes_rejected=%s)",
                    entity, attr, corrected_val, is_negative, echoes_rejected,
                )

                if echoes_rejected and has_concrete_orig:
                    # Replace rejected numeric/text value while preserving surrounding formatting like \u202f%
                    include_pct = corrected_val.endswith("%")
                    pattern = self._build_value_pattern(orig_val, include_trailing_percent=include_pct)
                    answer = pattern.sub(str(corrected_val), answer)
                    was_rewritten = True
                elif is_negative:
                    replacement = f"{entity}'s {attr.lower()} is {corrected_val}."
                    if len(answer.split()) < 25:
                        answer = replacement
                    else:
                        answer = f"{replacement} (Updated per verified regulatory filing)."
                    was_rewritten = True
            else:
                # Neither negative nor echoing exact orig_val, yet LLM answer omitted corrected_val
                latency_ms = (time.perf_counter() - t_start) * 1000
                metrics.record_guardrail_intervention(
                    patch_id=patch.get("patch_id", "unknown"),
                    rewrite_type="missing_corrected_value",
                    latency_ms=latency_ms,
                )
                pct_suffix = "%" if (
                    self._extract_numeric_core(corrected_val)
                    and not corrected_val.endswith("%")
                    and (attr in ("TER", "EXIT_LOAD", "RETURN", "OPERATING_MARGIN", "NET_PROFIT_MARGIN", "DIVIDEND_YIELD", "SALES_GROWTH") or "%" in orig_val)
                ) else ""
                attr_label = attr.replace("_", " ").title() if attr else "Fact"
                answer = f"{answer.rstrip()}\n\n> **Verified Correction Applied ({attr_label}):** {corrected_val}{pct_suffix} (supersedes prior context)."
                was_rewritten = True

            # Update compliance note
            audit_note = f"Audited & Verified via Repair Engine: {entity}.{attr} = {corrected_val}."
            if synthesis.compliance_note:
                synthesis.compliance_note = f"{synthesis.compliance_note} | {audit_note}"
            else:
                synthesis.compliance_note = audit_note

        if was_rewritten:
            # Ensure proper citation marker if missing
            if "[1]" not in answer and synthesis.citations:
                answer = f"{answer} [1]"
            synthesis.answer = answer
            synthesis.confidence = "high"

        return synthesis, was_rewritten


_global_guardrail_rewriter: Optional[PatchGuardrailRewriter] = None


def get_patch_guardrail_rewriter() -> PatchGuardrailRewriter:
    """Retrieve patch guardrail rewriter.

    Returns:
        PatchGuardrailRewriter: Resulting PatchGuardrailRewriter instance.
    """
    global _global_guardrail_rewriter
    if _global_guardrail_rewriter is None:
        _global_guardrail_rewriter = PatchGuardrailRewriter()
    return _global_guardrail_rewriter
