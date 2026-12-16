# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
#
# Author: NuSummit Developers
#
# ===========================================================================
"""Generate synthetic v2 and v1_stale PDF fixtures for the repair test pipeline."""

from __future__ import annotations

import html
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

try:
    import pymupdf as fitz
except ImportError:  # pragma: no cover
    import fitz

from fixture_common import (
    AMC_NAME,
    BENCHMARK,
    CATEGORY,
    COMPLIANCE_KEYWORDS_V1,
    COMPLIANCE_KEYWORDS_V2,
    DOCS_DIR,
    ENTITY_NAME,
    ISIN,
    METRICS_V2,
    get_reference_dates,
    update_manifest_section,
)


def _pdf_date(dt: datetime) -> str:
    """Format a UTC datetime in PDF Info dictionary format (D:YYYYMMDDHHMMSS+00'00')."""
    return f"D:{dt.strftime('%Y%m%d%H%M%S')}+00'00'"


def _write_pdf(
    output_path: Path,
    metadata: Dict[str, str],
    sections: Sequence[Tuple[str, Sequence[str]]],
) -> Path:
    """Render sections with digit-free uppercase headings to a Unicode-safe PDF."""
    output_path.parent.mkdir(parents=True, exist_ok=True)

    html_blocks: List[str] = [
        "<style>"
        "body { font-family: sans-serif; font-size: 10pt; line-height: 1.35; }"
        "h2 { font-size: 11pt; margin: 10pt 0 3pt 0; }"
        "p { margin: 0 0 3pt 0; }"
        "</style>"
    ]
    for heading, body_lines in sections:
        html_blocks.append(f"<h2>{html.escape(heading)}</h2>")
        for line in body_lines:
            html_blocks.append(f"<p>{html.escape(line)}</p>")
    full_html = "".join(html_blocks)

    doc = fitz.open()
    page = doc.new_page(width=595, height=842)  # A4
    rect = fitz.Rect(48, 48, 547, 794)
    spare_height, _ = page.insert_htmlbox(rect, full_html)
    if spare_height < 0:
        raise RuntimeError(f"PDF content overflowed single A4 page for {output_path.name}")

    doc.set_metadata(metadata)
    doc.save(str(output_path), garbage=3, deflate=True)
    doc.close()
    return output_path


def generate_pdfs(now: datetime | None = None) -> List[Path]:
    """Generate both v2 and v1_stale PDF fixtures and register them in fixtures_manifest.json."""
    dates = get_reference_dates(now)

    # Note: Use "Scheme ISIN:" instead of standalone "ISIN: INF999K01T01" on its own line
    # because PdfParser._is_heading() classifies any line with >=2 all-uppercase words
    # as a new section heading.
    v2_sections: List[Tuple[str, Sequence[str]]] = [
        (
            "SCHEME METADATA AND IDENTIFIERS",
            [
                f"Entity: {ENTITY_NAME}",
                f"Scheme ISIN: {ISIN}",
                f"AMC: {AMC_NAME}",
                f"Category: {CATEGORY}",
                f"Benchmark: {BENCHMARK}",
                "Source Version: v2",
                f"As Of Date: {dates['v2_today_date']}",
                f"Source Updated At: {dates['v2_1d_iso']}",
                "Source Age Days: 1",
            ],
        ),
        (
            "DIRECT PLAN TER",
            [
                f"For {ENTITY_NAME} (ISIN: {ISIN}), the Direct Plan Total Expense Ratio (TER) is 0.85% per annum.",
            ],
        ),
        (
            "NET ASSET VALUE",
            [
                f"For {ENTITY_NAME} (ISIN: {ISIN}), the current Net Asset Value (NAV) is ₹142.50 per unit.",
            ],
        ),
        (
            "ASSETS UNDER MANAGEMENT",
            [
                f"For {ENTITY_NAME} (ISIN: {ISIN}), the Assets Under Management (AUM) stand at ₹4500 Cr.",
            ],
        ),
        (
            "EXIT LOAD DETAILS",
            [
                f"For {ENTITY_NAME} (ISIN: {ISIN}), the Exit Load is 1.00% if units are redeemed or switched out within 365 days of allotment.",
            ],
        ),
        (
            "MINIMUM LUMP SUM INVESTMENT",
            [
                f"For {ENTITY_NAME} (ISIN: {ISIN}), the minimum lump-sum investment amount is ₹5000.",
            ],
        ),
        (
            "SEBI AND AMFI REGULATORY ALLOCATION",
            [
                f"In accordance with SEBI Master Circular and AMFI Risk-o-Meter compliance guidelines, {ENTITY_NAME} (ISIN: {ISIN}) must maintain a minimum equity allocation of 65% across large-cap, mid-cap, and small-cap stocks. Any breach of this mandatory statutory threshold constitutes a compliance violation.",
            ],
        ),
    ]

    v1_sections: List[Tuple[str, Sequence[str]]] = [
        (
            "SCHEME METADATA AND IDENTIFIERS",
            [
                f"Entity: {ENTITY_NAME}",
                f"Scheme ISIN: {ISIN}",
                f"AMC: {AMC_NAME}",
                f"Benchmark: {BENCHMARK}",
                "Source Version: v1",
                f"As Of Date: {dates['stale_date']}",
                f"Source Updated At: {dates['stale_iso']}",
                "Source Age Days: 45",
            ],
        ),
        (
            "HISTORICAL DIRECT PLAN TER",
            [
                f"For {ENTITY_NAME} (ISIN: {ISIN}), the historical Direct Plan Total Expense Ratio (TER) in this superseded addendum was 1.05% per annum.",
            ],
        ),
    ]

    v2_path = DOCS_DIR / "nusummit_horizon_flexi_cap_v2.pdf"
    v1_path = DOCS_DIR / "nusummit_horizon_flexi_cap_v1_stale.pdf"

    _write_pdf(
        v2_path,
        metadata={
            "title": f"{ENTITY_NAME} - Current Factsheet (v2)",
            "author": AMC_NAME,
            "subject": f"source_version=v2; source_updated_at={dates['v2_1d_iso']}; source_age_days=1; isin={ISIN}",
            "keywords": f"{ENTITY_NAME}, {ISIN}, v2, source_age_days=1",
            "creationDate": _pdf_date(dates["v2_1d_utc"]),
            "modDate": _pdf_date(dates["v2_1d_utc"]),
        },
        sections=v2_sections,
    )

    _write_pdf(
        v1_path,
        metadata={
            "title": f"{ENTITY_NAME} - Historical Addendum (v1)",
            "author": AMC_NAME,
            "subject": f"source_version=v1; source_updated_at={dates['stale_iso']}; source_age_days=45; isin={ISIN}",
            "keywords": f"{ENTITY_NAME}, {ISIN}, v1, stale, source_age_days=45",
            "creationDate": _pdf_date(dates["stale_utc"]),
            "modDate": _pdf_date(dates["stale_utc"]),
        },
        sections=v1_sections,
    )

    update_manifest_section(
        "pdf_fixtures",
        [
            {
                "filename": v2_path.name,
                "doc_type": "pdf",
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
                "filename": v1_path.name,
                "doc_type": "pdf",
                "source_version": "v1",
                "source_age_days": 45,
                "as_of_date_offset_days": -45,
                "entity_name": ENTITY_NAME,
                "isin": ISIN,
                "amc": AMC_NAME,
                "metrics": {"TER": "1.05%"},
                "compliance_keywords": COMPLIANCE_KEYWORDS_V1,
            },
        ],
    )
    return [v2_path, v1_path]


if __name__ == "__main__":
    paths = generate_pdfs()
    for p in paths:
        print(f"Generated PDF: {p}")
