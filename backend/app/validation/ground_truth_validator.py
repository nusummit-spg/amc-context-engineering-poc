# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
#
# Author: NuSummit Developers
#
# ===========================================================================
"""Ground-truth cross-reference validator against the canonical Neo4j graph."""

from __future__ import annotations

import asyncio
from difflib import SequenceMatcher
import inspect
import logging
import re
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from sqlalchemy.orm import Session

from app.graph.neo4j_client import get_neo4j_client
from app.validation.metrics import get_validation_metrics

logger = logging.getLogger("app.validation.ground_truth_validator")

# Structured canonical graph properties require >= 0.85 similarity (<= 15% relative numeric
# variance), whereas Stage 4 of FeedbackValidator uses 0.70 against unstructured FAISS chunks
# to accommodate natural-language phrasing variation in retrieved documents.
ALIGNMENT_THRESHOLD = 0.85

_SAFE_ATTR_NAME_RE = re.compile(r"^[A-Za-z0-9_]+$")

ALLOWED_ATTRIBUTES_BY_ENTITY_TYPE: Dict[str, Set[str]] = {
    "Scheme": {
        "scheme_code",
        "aum",
        "aum_cr",
        "assets_under_management",
        "corpus",
        "ter",
        "expense_ratio",
        "total_expense_ratio",
        "nav",
        "net_asset_value",
        "exit_load",
        "exit_load_format",
        "minimum_investment",
        "min_investment",
        "return",
        "returns",
        "cagr",
        "1yr_return",
        "3yr_return",
        "5yr_return",
        "sharpe_ratio",
        "alpha",
        "beta",
        "risk",
        "risk_grade",
        "risk_category",
        "benchmark",
        "index",
        "category",
        "fund_category",
        "cap_category",
        "isin",
        "name",
        "entity_id",
        "performance",
        "updated_at",
        "as_of_date",
        "last_updated",
    },
    "Issuer": {
        "ticker",
        "sector_name",
        "credit_rating",
        "revenue",
        "net_profit",
        "operating_margin",
        "net_profit_margin",
        "eps",
        "dividend_yield",
        "sales_growth",
        "return",
        "returns",
        "performance",
        "name",
        "entity_id",
        "updated_at",
        "as_of_date",
        "last_updated",
    },
    "IssuerGroup": {
        "credit_rating",
        "revenue",
        "net_profit",
        "name",
        "entity_id",
        "updated_at",
        "as_of_date",
    },
    "Analyst": {"coverage_area", "name", "entity_id", "updated_at"},
    "Sector": {"sector_type", "name", "entity_id", "updated_at"},
    "RiskTheme": {"risk_grade", "risk_category", "name", "entity_id", "updated_at"},
    "RegulatoryCircular": {
        "reference",
        "issued_date",
        "effective_date",
        "required_format",
        "issuing_body",
        "compliance",
        "disclaimer",
        "name",
        "entity_id",
        "updated_at",
    },
    "ClauseType": {
        "clause_type",
        "limit_value",
        "limit_unit",
        "compliance",
        "name",
        "entity_id",
        "updated_at",
    },
    "ComplianceRule": {
        "clause_type",
        "limit_value",
        "limit_unit",
        "compliance",
        "disclaimer",
        "name",
        "entity_id",
        "updated_at",
    },
    "Penalty": {
        "penalty",
        "limit_value",
        "limit_unit",
        "compliance",
        "name",
        "entity_id",
        "updated_at",
    },
    "Document": {"doc_type", "category", "name", "entity_id", "updated_at"},
    "TableFact": {"value", "metric_value", "unit", "name", "entity_id", "updated_at", "as_of_date"},
    "FinancialMetric": {
        "value",
        "metric_value",
        "unit",
        "ter",
        "nav",
        "aum",
        "return",
        "name",
        "entity_id",
        "updated_at",
        "as_of_date",
    },
    "ESGMetric": {"value", "metric_value", "unit", "name", "entity_id", "updated_at", "as_of_date"},
}

ALL_ALLOWED_ATTRIBUTES: Set[str] = set().union(*ALLOWED_ATTRIBUTES_BY_ENTITY_TYPE.values())

_ATTRIBUTE_ALIASES: Dict[str, Tuple[str, ...]] = {
    "TER": ("ter", "expense_ratio", "total_expense_ratio"),
    "EXPENSE_RATIO": ("expense_ratio", "ter", "total_expense_ratio"),
    "TOTAL_EXPENSE_RATIO": ("total_expense_ratio", "ter", "expense_ratio"),
    "NAV": ("nav", "net_asset_value"),
    "NET_ASSET_VALUE": ("net_asset_value", "nav"),
    "AUM": ("aum", "aum_cr", "assets_under_management", "corpus"),
    "AUM_CR": ("aum_cr", "aum", "assets_under_management"),
    "EXIT_LOAD": ("exit_load", "exit_load_format"),
    "MINIMUM_INVESTMENT": ("minimum_investment", "min_investment"),
    "MIN_INVESTMENT": ("min_investment", "minimum_investment"),
    "RETURN": ("return", "returns", "cagr", "1yr_return", "3yr_return", "5yr_return"),
    "BENCHMARK": ("benchmark", "index"),
    "CATEGORY": ("category", "fund_category", "cap_category"),
    "RISK_GRADE": ("risk_grade", "risk", "risk_category"),
}

_UNIT_SCALE = {
    "crore": 1e7,
    "crores": 1e7,
    "cr": 1e7,
    "lakh": 1e5,
    "lakhs": 1e5,
    "lac": 1e5,
    "lacs": 1e5,
    "k": 1e3,
    "thousand": 1e3,
    "million": 1e6,
    "mn": 1e6,
    "billion": 1e9,
    "bn": 1e9,
}

_CURRENCY_GROUPS = {
    "₹": "INR",
    "rs": "INR",
    "inr": "INR",
    "$": "USD",
    "usd": "USD",
}

_NUM_WITH_UNIT_RE = re.compile(
    r"^\s*(?:(₹|rs\.?|inr|\$|usd)\s*)?"
    r"([-+]?\d+(?:,\d+)*(?:\.\d+)?)\s*"
    r"(%|bps|crores?|cr\.?|lakhs?|lacs?\.?|k|thousand|million|mn|billion|bn)?\s*$",
    re.IGNORECASE,
)


def is_safe_attribute_name(attribute: Optional[str]) -> bool:
    """Validate that an attribute name is a safe identifier in the domain whitelist."""
    if not attribute or not isinstance(attribute, str):
        return False
    clean = attribute.strip()
    if not _SAFE_ATTR_NAME_RE.match(clean):
        return False
    return clean.lower() in ALL_ALLOWED_ATTRIBUTES


def is_attribute_valid_for_entity(
    attribute: Optional[str],
    entity_labels: Optional[Iterable[str]] = None,
) -> bool:
    """Confirm that an attribute is whitelisted globally and for any known Neo4j entity labels."""
    if not is_safe_attribute_name(attribute):
        return False
    attr_low = str(attribute).strip().lower()
    if not entity_labels:
        return True

    specific_labels = [
        lbl for lbl in entity_labels
        if lbl in ALLOWED_ATTRIBUTES_BY_ENTITY_TYPE
    ]
    if not specific_labels:
        return True

    return any(attr_low in ALLOWED_ATTRIBUTES_BY_ENTITY_TYPE[lbl] for lbl in specific_labels)


def _parse_numeric_value(val: Any) -> Optional[Tuple[float, Optional[str], Optional[str]]]:
    """Parse (number, normalized_unit, currency_group) from a scalar or formatted string."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return float(val), None, None
    text = str(val).strip()
    if not text:
        return None
    match = _NUM_WITH_UNIT_RE.match(text)
    if not match:
        return None
    curr_raw = (match.group(1) or "").rstrip(".").lower()
    curr_group = _CURRENCY_GROUPS.get(curr_raw) if curr_raw else None
    num = float(match.group(2).replace(",", ""))
    unit_raw = (match.group(3) or "").rstrip(".").lower() or None
    return num, unit_raw, curr_group


def compute_value_similarity(canonical_value: Any, proposed_value: Any) -> float:
    """Compute similarity score in [0.0, 1.0] across numeric, unit/currency, and text values."""
    if canonical_value is None or proposed_value is None:
        return 0.0

    c_parsed = _parse_numeric_value(canonical_value)
    p_parsed = _parse_numeric_value(proposed_value)
    if c_parsed is not None and p_parsed is not None:
        c_num, c_unit, c_curr = c_parsed
        p_num, p_unit, p_curr = p_parsed

        # Explicit conflicting currencies (e.g. INR vs USD) cannot match directly
        if c_curr and p_curr and c_curr != p_curr:
            return 0.0

        # Normalize percentage vs basis points (100 bps == 1%)
        if {c_unit, p_unit} == {"%", "bps"}:
            if c_unit == "bps":
                c_num /= 100.0
            if p_unit == "bps":
                p_num /= 100.0
        else:
            c_scale = _UNIT_SCALE.get(c_unit or "")
            p_scale = _UNIT_SCALE.get(p_unit or "")
            if c_scale is not None:
                c_num *= c_scale
            if p_scale is not None:
                p_num *= p_scale

        if c_num == p_num:
            return 1.0
        if c_num == 0:
            return 0.0
        rel_diff = abs(p_num - c_num) / abs(c_num)
        return round(max(0.0, 1.0 - rel_diff), 4)

    c_norm = " ".join(str(canonical_value).strip().lower().split())
    p_norm = " ".join(str(proposed_value).strip().lower().split())
    if not c_norm or not p_norm:
        return 0.0
    if c_norm == p_norm:
        return 1.0
    return round(SequenceMatcher(None, c_norm, p_norm).ratio(), 4)


def _extract_attribute_from_props(props: Dict[str, Any], attribute: str) -> Tuple[bool, Any]:
    """Lookup an attribute on node properties case-insensitively with domain aliases."""
    if not isinstance(props, dict) or not attribute:
        return False, None
    if attribute in props:
        return True, props[attribute]

    attr_lower = attribute.strip().lower()
    lower_map = {str(k).lower(): v for k, v in props.items()}
    if attr_lower in lower_map:
        return True, lower_map[attr_lower]

    for alias in _ATTRIBUTE_ALIASES.get(attribute.strip().upper(), ()):
        if alias in lower_map:
            return True, lower_map[alias]

    return False, None


async def fetch_canonical_entity(entity_id: Optional[str]) -> Dict[str, Any]:
    """Fetch canonical entity properties and labels from Neo4j safely (async or sync driver)."""
    if not entity_id or not str(entity_id).strip():
        return {
            "found": False,
            "dependency_error": None,
            "labels": [],
            "properties": {},
            "canonical_value": None,
            "updated_at": None,
        }

    entity_str = str(entity_id).strip()
    query = """
    MATCH (n)
    WHERE n.entity_id = $entity_id
       OR n.isin = $entity_id
       OR toLower(coalesce(n.name, '')) = toLower($entity_id)
    RETURN properties(n) AS props, labels(n) AS labels
    LIMIT 1
    """

    try:
        neo4j_client = get_neo4j_client()
        if inspect.iscoroutinefunction(neo4j_client.run):
            raw = await neo4j_client.run(query, entity_id=entity_str)
        else:
            raw = await asyncio.to_thread(neo4j_client.run, query, entity_id=entity_str)
            if inspect.isawaitable(raw):
                raw = await raw

        if isinstance(raw, list):
            row = raw[0] if raw else None
        elif hasattr(raw, "single"):
            row = raw.single()
        elif isinstance(raw, dict):
            row = raw
        else:
            row = None
    except Exception as exc:
        logger.warning("Canonical graph lookup failed for entity=%s: %s", entity_str, exc)
        get_validation_metrics().record_dependency_error("neo4j")
        return {
            "found": False,
            "dependency_error": str(exc),
            "labels": [],
            "properties": {},
            "canonical_value": None,
            "updated_at": None,
        }

    if not row:
        return {
            "found": False,
            "dependency_error": None,
            "labels": [],
            "properties": {},
            "canonical_value": None,
            "updated_at": None,
        }

    if isinstance(row, dict) and "canonical_value" in row and "props" not in row:
        return {
            "found": True,
            "dependency_error": None,
            "labels": list(row.get("labels") or []),
            "properties": {},
            "canonical_value": row["canonical_value"],
            "updated_at": row.get("updated_at"),
        }

    props = row.get("props") if isinstance(row, dict) and isinstance(row.get("props"), dict) else (row if isinstance(row, dict) else {})
    labels = list(row.get("labels") or []) if isinstance(row, dict) else []
    updated_at = props.get("updated_at") or props.get("as_of_date") or props.get("last_updated")
    return {
        "found": True,
        "dependency_error": None,
        "labels": labels,
        "properties": props,
        "canonical_value": None,
        "updated_at": updated_at,
    }


async def cross_reference_canonical_graph(
    entity_id: Optional[str],
    attribute: Optional[str],
    proposed_value: Any,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Cross-reference a proposed correction against the canonical Neo4j graph.

    Returns:
        Dict containing is_consistent, canonical_value, alignment_score, discrepancy_details.
    """
    metrics = get_validation_metrics()

    if not entity_id or not str(entity_id).strip():
        metrics.record_ground_truth_check(is_consistent=False)
        return {
            "is_consistent": False,
            "canonical_value": None,
            "alignment_score": 0.0,
            "discrepancy_details": "Missing entity_id for canonical graph lookup",
        }

    if not attribute or not str(attribute).strip():
        metrics.record_ground_truth_check(is_consistent=False)
        return {
            "is_consistent": False,
            "canonical_value": None,
            "alignment_score": 0.0,
            "discrepancy_details": "Missing attribute for canonical graph lookup",
        }

    entity_str = str(entity_id).strip()
    attr_str = str(attribute).strip()

    if not is_safe_attribute_name(attr_str):
        metrics.record_ground_truth_check(is_consistent=False)
        return {
            "is_consistent": False,
            "canonical_value": None,
            "alignment_score": 0.0,
            "discrepancy_details": f"Invalid or unsupported attribute '{attr_str}'",
        }

    entity_data = await fetch_canonical_entity(entity_str)
    if entity_data["dependency_error"] is not None:
        metrics.record_ground_truth_check(is_consistent=False)
        return {
            "is_consistent": False,
            "canonical_value": None,
            "alignment_score": 0.0,
            "discrepancy_details": f"Canonical graph lookup unavailable: {entity_data['dependency_error']}",
        }

    if not entity_data["found"]:
        metrics.record_ground_truth_check(is_consistent=False)
        return {
            "is_consistent": False,
            "canonical_value": None,
            "alignment_score": 0.0,
            "discrepancy_details": "Entity not found in canonical graph",
        }

    labels = entity_data["labels"]
    if not is_attribute_valid_for_entity(attr_str, labels):
        metrics.record_ground_truth_check(is_consistent=False)
        return {
            "is_consistent": False,
            "canonical_value": None,
            "alignment_score": 0.0,
            "discrepancy_details": f"Attribute '{attr_str}' is not valid for entity type {labels}",
        }

    if entity_data["canonical_value"] is not None:
        canonical_value = entity_data["canonical_value"]
        found_attr = True
    else:
        found_attr, canonical_value = _extract_attribute_from_props(entity_data["properties"], attr_str)

    if not found_attr or canonical_value is None:
        metrics.record_ground_truth_check(is_consistent=False)
        return {
            "is_consistent": False,
            "canonical_value": None,
            "alignment_score": 0.0,
            "discrepancy_details": f"Attribute '{attr_str}' not found on canonical entity '{entity_str}'",
        }

    alignment_score = compute_value_similarity(canonical_value, proposed_value)
    is_consistent = alignment_score >= ALIGNMENT_THRESHOLD
    metrics.record_ground_truth_check(is_consistent=is_consistent)

    return {
        "is_consistent": is_consistent,
        "canonical_value": canonical_value,
        "alignment_score": alignment_score,
        "discrepancy_details": (
            f"Proposed '{proposed_value}' differs from canonical '{canonical_value}' "
            f"(alignment: {alignment_score:.2f})"
            if not is_consistent
            else None
        ),
    }
