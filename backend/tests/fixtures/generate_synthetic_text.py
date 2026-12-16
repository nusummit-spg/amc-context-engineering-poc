# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
#
# Author: NuSummit Developers
#
# ===========================================================================
"""Generate synthetic plain-text (.txt) and Markdown (.md) fixtures for the repair test pipeline."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import List

from fixture_common import (
    AMC_NAME,
    BENCHMARK,
    CATEGORY,
    COMPLIANCE_KEYWORDS_V1,
    COMPLIANCE_KEYWORDS_V2,
    DOCS_DIR,
    ENTITY_NAME,
    ISIN,
    METRICS_V1_STALE,
    METRICS_V2,
    get_reference_dates,
    update_manifest_section,
)


def generate_text_and_markdown(now: datetime | None = None) -> List[Path]:
    """Generate .txt and .md (v2 + v1_stale) fixtures and update fixtures_manifest.json."""
    dates = get_reference_dates(now)
    DOCS_DIR.mkdir(parents=True, exist_ok=True)

    v2_txt = "\n".join(
        [
            "SCHEME METADATA AND IDENTIFIERS:",
            f"Entity: {ENTITY_NAME}",
            f"ISIN: {ISIN}",
            f"AMC: {AMC_NAME}",
            f"Benchmark: {BENCHMARK}",
            "Source Version: v2",
            f"As Of Date: {dates['v2_today_date']}",
            "",
            "DIRECT PLAN TER:",
            f"For {ENTITY_NAME} (ISIN: {ISIN}), the Direct Plan Total Expense Ratio (TER) is 0.85% per annum.",
            "",
            "NET ASSET VALUE (NAV):",
            f"For {ENTITY_NAME} (ISIN: {ISIN}), the current Net Asset Value (NAV) is ₹142.50 per unit.",
            "",
            "ASSETS UNDER MANAGEMENT (AUM):",
            f"For {ENTITY_NAME} (ISIN: {ISIN}), the Assets Under Management (AUM) stand at ₹4500 Cr.",
            "",
            "EXIT LOAD DETAILS:",
            f"For {ENTITY_NAME} (ISIN: {ISIN}), the Exit Load is 1.00% if redeemed or switched out within 365 days from allotment.",
            "",
            "MINIMUM INVESTMENT:",
            f"For {ENTITY_NAME} (ISIN: {ISIN}), the minimum lump-sum investment is ₹5000.",
            "",
            "SEBI AND AMFI REGULATORY THRESHOLD:",
            f"In accordance with SEBI Master Circular and AMFI compliance guidelines, {ENTITY_NAME} (ISIN: {ISIN}) must maintain a minimum statutory equity allocation of 65% across market capitalizations. Any breach of this mandatory regulatory threshold requires compliance reporting.",
            "",
        ]
    )

    v1_txt = "\n".join(
        [
            "SCHEME METADATA AND IDENTIFIERS:",
            f"Entity: {ENTITY_NAME}",
            f"ISIN: {ISIN}",
            f"AMC: {AMC_NAME}",
            f"Benchmark: {BENCHMARK}",
            "Source Version: v1",
            f"As Of Date: {dates['stale_date']}",
            "",
            "HISTORICAL DIRECT PLAN TER:",
            f"For {ENTITY_NAME} (ISIN: {ISIN}), the historical Direct Plan Total Expense Ratio (TER) was 1.05% per annum.",
            "",
            "SEBI AND AMFI REGULATORY THRESHOLD:",
            f"Under SEBI and AMFI compliance guidelines, {ENTITY_NAME} (ISIN: {ISIN}) maintains a minimum statutory equity allocation of 65% of total assets.",
            "",
        ]
    )

    # Note: Markdown headings omit "Section 1:", "Section 2:", etc., so
    # MarkdownParser -> chunk_document() does not pollute first-number extraction
    # in feedback_loop._extract_numeric(), and NAV/AUM/Exit Load/Min Investment
    # are split into single-metric sections.
    v2_md = "\n".join(
        [
            f"# {ENTITY_NAME} — Scheme Factsheet & Regulatory Addendum",
            f"ISIN: {ISIN}",
            f"AMC: {AMC_NAME}",
            f"Category: {CATEGORY}",
            f"Benchmark: {BENCHMARK}",
            "Source Version: v2",
            f"As Of Date: {dates['v2_today_date']}",
            "",
            "## Direct Plan Total Expense Ratio (TER)",
            f"For {ENTITY_NAME} (ISIN: {ISIN}), the Total Expense Ratio (TER) for the Direct Plan is 0.85% per annum.",
            "",
            "## Net Asset Value (NAV)",
            f"As of the latest valuation date, the Net Asset Value (NAV) of {ENTITY_NAME} ({ISIN}) is ₹142.50 per unit.",
            "",
            "## Assets Under Management (AUM)",
            f"For {ENTITY_NAME} ({ISIN}), the total Assets Under Management (AUM) stands at ₹4500 Cr.",
            "",
            "## Exit Load Details",
            f"{ENTITY_NAME} charges an Exit Load of 1.00% if redeemed or switched out within 365 days from the date of allotment.",
            "",
            "## Minimum Lump-Sum Investment",
            f"For {ENTITY_NAME} ({ISIN}), the minimum lump-sum investment is ₹5000.",
            "",
            "## SEBI & AMFI Regulatory Compliance Disclosure",
            f"In accordance with SEBI Master Circular and AMFI Risk-o-Meter guidelines, {ENTITY_NAME} ({ISIN}) is classified as \"Very High Risk\" and must allocate at least 65% of total assets to equity and equity-related instruments across large-cap, mid-cap, and small-cap stocks. Any breach of this mandatory regulatory threshold requires immediate compliance reporting.",
            "",
        ]
    )

    v1_md = "\n".join(
        [
            f"# {ENTITY_NAME} — Historical Addendum (Superseded)",
            f"ISIN: {ISIN}",
            "Source Version: v1",
            f"As Of Date: {dates['stale_date']}",
            "",
            "## Historical TER Schedule",
            f"For {ENTITY_NAME} (ISIN: {ISIN}), the historical Total Expense Ratio (TER) for the Direct Plan was 1.05% per annum.",
            "",
        ]
    )

    v2_txt_path = DOCS_DIR / "nusummit_horizon_flexi_cap_v2.txt"
    v1_txt_path = DOCS_DIR / "nusummit_horizon_flexi_cap_v1_stale.txt"
    v2_md_path = DOCS_DIR / "nusummit_horizon_flexi_cap_factsheet.md"
    v1_md_path = DOCS_DIR / "nusummit_horizon_flexi_cap_v1_stale.md"

    v2_txt_path.write_text(v2_txt, encoding="utf-8", newline="\n")
    v1_txt_path.write_text(v1_txt, encoding="utf-8", newline="\n")
    v2_md_path.write_text(v2_md, encoding="utf-8", newline="\n")
    v1_md_path.write_text(v1_md, encoding="utf-8", newline="\n")

    update_manifest_section(
        "txt_fixtures",
        [
            {
                "filename": v2_txt_path.name,
                "doc_type": "text",
                "source_version": "v2",
                "source_age_days": 0,
                "as_of_date_offset_days": 0,
                "entity_name": ENTITY_NAME,
                "isin": ISIN,
                "amc": AMC_NAME,
                "metrics": METRICS_V2,
                "compliance_keywords": COMPLIANCE_KEYWORDS_V2,
            },
            {
                "filename": v1_txt_path.name,
                "doc_type": "text",
                "source_version": "v1",
                "source_age_days": 45,
                "as_of_date_offset_days": -45,
                "entity_name": ENTITY_NAME,
                "isin": ISIN,
                "amc": AMC_NAME,
                "metrics": METRICS_V1_STALE,
                "compliance_keywords": COMPLIANCE_KEYWORDS_V1,
            },
        ],
    )

    update_manifest_section(
        "md_fixtures",
        [
            {
                "filename": v2_md_path.name,
                "doc_type": "markdown",
                "source_version": "v2",
                "source_age_days": 1,
                "as_of_date_offset_days": 0,
                "entity_name": ENTITY_NAME,
                "isin": ISIN,
                "amc": AMC_NAME,
                "metrics": METRICS_V2,
                "compliance_keywords": COMPLIANCE_KEYWORDS_V2,
            },
            {
                "filename": v1_md_path.name,
                "doc_type": "markdown",
                "source_version": "v1",
                "source_age_days": 45,
                "as_of_date_offset_days": -45,
                "entity_name": ENTITY_NAME,
                "isin": ISIN,
                "amc": AMC_NAME,
                "metrics": {"TER": "1.05%"},
                "compliance_keywords": [],
            },
        ],
    )

    return [v2_txt_path, v1_txt_path, v2_md_path, v1_md_path]


if __name__ == "__main__":
    paths = generate_text_and_markdown()
    for p in paths:
        print(f"Generated text/md: {p}")
