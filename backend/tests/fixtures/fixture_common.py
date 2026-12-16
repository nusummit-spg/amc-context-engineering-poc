# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
#
# Author: NuSummit Developers
#
# ===========================================================================
"""Shared constants, dates, and manifest helpers for synthetic repair test fixtures."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict

FIXTURES_ROOT = Path(__file__).resolve().parent
DOCS_DIR = FIXTURES_ROOT / "docs"
MANIFEST_PATH = DOCS_DIR / "fixtures_manifest.json"

ENTITY_NAME = "NuSummit Horizon Flexi Cap Fund"
ISIN = "INF999K01T01"
AMC_NAME = "NuSummit Asset Management Pvt. Ltd."
CATEGORY = "Equity - Flexi Cap Fund (Open Ended)"
BENCHMARK = "NIFTY 500 TRI"
SEBI_REG_NO = "MF/099/24/01"

METRICS_V2: Dict[str, str] = {
    "TER": "0.85%",
    "NAV": "₹142.50",
    "AUM": "₹4500 Cr",
    "EXIT_LOAD": "1.00%",
    "MINIMUM_INVESTMENT": "₹5000",
    "EQUITY_ALLOCATION": "65%",
}

METRICS_V1_STALE: Dict[str, str] = {
    "TER": "1.05%",
    "EQUITY_ALLOCATION": "65%",
}

COMPLIANCE_KEYWORDS_V2 = ["SEBI", "AMFI", "mandatory", "regulatory", "breach"]
COMPLIANCE_KEYWORDS_V1 = ["SEBI", "AMFI", "statutory"]


def get_reference_dates(now: datetime | None = None) -> Dict[str, Any]:
    """Return consistent UTC timestamps for current (v2) and 45-day-old (v1_stale) fixtures."""
    base_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    v2_1d_utc = base_utc - timedelta(days=1)
    stale_utc = base_utc - timedelta(days=45)
    return {
        "now_utc": base_utc,
        "v2_today_date": base_utc.strftime("%Y-%m-%d"),
        "v2_today_iso": base_utc.replace(microsecond=0).isoformat(),
        "v2_1d_utc": v2_1d_utc,
        "v2_1d_iso": v2_1d_utc.replace(microsecond=0).isoformat(),
        "v2_naive": base_utc.replace(tzinfo=None, microsecond=0),
        "stale_utc": stale_utc,
        "stale_date": stale_utc.strftime("%Y-%m-%d"),
        "stale_iso": stale_utc.replace(microsecond=0).isoformat(),
        "stale_naive": stale_utc.replace(tzinfo=None, microsecond=0),
    }


def update_manifest_section(section_key: str, entries: list[dict[str, Any]]) -> Path:
    """Merge a format fixture list into fixtures_manifest.json without clobbering other sections."""
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    data: Dict[str, Any] = {}
    if MANIFEST_PATH.exists():
        try:
            loaded = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except json.JSONDecodeError:
            data = {}

    data.setdefault("schema_version", "1.0")
    data["entity_name"] = ENTITY_NAME
    data["isin"] = ISIN
    data["amc"] = AMC_NAME
    data[section_key] = entries
    MANIFEST_PATH.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return MANIFEST_PATH
