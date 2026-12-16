# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
#
# Author: NuSummit Developers
#
# ===========================================================================
"""Generate synthetic v2 and v1_stale PowerPoint (.pptx) fixtures for the repair test pipeline."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import List, Sequence, Tuple

from pptx import Presentation

from fixture_common import (
    AMC_NAME,
    BENCHMARK,
    COMPLIANCE_KEYWORDS_V1,
    COMPLIANCE_KEYWORDS_V2,
    DOCS_DIR,
    ENTITY_NAME,
    ISIN,
    METRICS_V1_STALE,
    get_reference_dates,
    update_manifest_section,
)


def _write_pptx(
    output_path: Path,
    *,
    title: str,
    subject: str,
    keywords: str,
    version: str,
    modified_naive: datetime,
    slides: Sequence[Tuple[str, Sequence[str]]],
) -> Path:
    """Create a .pptx presentation using text-frame shapes only and digit-free slide titles."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    prs = Presentation()
    props = prs.core_properties
    props.title = title
    props.author = AMC_NAME
    props.subject = subject
    props.keywords = keywords
    props.version = version
    props.created = modified_naive
    props.modified = modified_naive

    layout = prs.slide_layouts[1]  # Title and Content
    for slide_title, body_lines in slides:
        slide = prs.slides.add_slide(layout)
        slide.shapes.title.text = slide_title
        tf = slide.placeholders[1].text_frame
        tf.clear()
        for idx, line in enumerate(body_lines):
            p = tf.paragraphs[0] if idx == 0 else tf.add_paragraph()
            p.text = line

    prs.save(str(output_path))
    return output_path


def generate_pptx(now: datetime | None = None) -> List[Path]:
    """Generate both v2 and v1_stale PPTX fixtures and register them in fixtures_manifest.json."""
    dates = get_reference_dates(now)

    v2_slides: List[Tuple[str, Sequence[str]]] = [
        (
            "Direct Plan TER and Scheme Overview",
            [
                f"Fund: {ENTITY_NAME} | ISIN: {ISIN}",
                "Direct Plan Total Expense Ratio (TER): 0.85% per annum.",
                f"AMC: {AMC_NAME} | Benchmark: {BENCHMARK}",
                f"Source Version: v2 | As Of Date: {dates['v2_today_date']}",
            ],
        ),
        (
            "Net Asset Value",
            [
                f"Fund: {ENTITY_NAME} | ISIN: {ISIN}",
                "Current Net Asset Value (NAV): ₹142.50 per unit.",
                "Source Version: v2",
            ],
        ),
        (
            "Assets Under Management",
            [
                f"Fund: {ENTITY_NAME} | ISIN: {ISIN}",
                "Assets Under Management (AUM): ₹4500 Cr.",
                "Source Version: v2",
            ],
        ),
        (
            "Exit Load Details",
            [
                f"Fund: {ENTITY_NAME} | ISIN: {ISIN}",
                "Exit Load: 1.00% if redeemed or switched out within 365 days from allotment.",
                "Source Version: v2",
            ],
        ),
        (
            "Minimum Lump Sum Investment",
            [
                f"Fund: {ENTITY_NAME} | ISIN: {ISIN}",
                "Minimum Lump-Sum Investment: ₹5000.",
                "Source Version: v2",
            ],
        ),
        (
            "SEBI and AMFI Compliance Disclosure",
            [
                f"Fund: {ENTITY_NAME} | ISIN: {ISIN}",
                "Pursuant to SEBI Master Circular and AMFI Risk-o-Meter compliance rules, the scheme must maintain at least 65% equity allocation across market capitalizations. Any breach of this mandatory statutory threshold requires immediate regulatory compliance reporting.",
                "Source Version: v2",
            ],
        ),
    ]

    v1_slides: List[Tuple[str, Sequence[str]]] = [
        (
            "Historical Direct Plan TER",
            [
                f"Fund: {ENTITY_NAME} | ISIN: {ISIN}",
                "Historical Direct Plan Total Expense Ratio (TER): 1.05% per annum.",
                f"AMC: {AMC_NAME} | Source Version: v1",
                f"As Of Date: {dates['stale_date']}",
            ],
        ),
        (
            "SEBI and AMFI Regulatory Threshold",
            [
                f"Fund: {ENTITY_NAME} | ISIN: {ISIN}",
                "Under SEBI and AMFI compliance guidelines, minimum statutory equity allocation is 65% of total assets.",
                f"Source Version: v1 | As Of Date: {dates['stale_date']}",
            ],
        ),
    ]

    v2_path = DOCS_DIR / "nusummit_horizon_flexi_cap_v2.pptx"
    v1_path = DOCS_DIR / "nusummit_horizon_flexi_cap_v1_stale.pptx"

    _write_pptx(
        v2_path,
        title=f"{ENTITY_NAME} Factsheet",
        subject=f"v2 Factsheet - {ISIN}",
        keywords=f"{ENTITY_NAME}, {ISIN}, v2, source_age_days=1",
        version="v2",
        modified_naive=dates["v2_naive"],
        slides=v2_slides,
    )

    _write_pptx(
        v1_path,
        title=f"{ENTITY_NAME} Historical Addendum",
        subject=f"v1 Superseded Addendum - {ISIN}",
        keywords=f"{ENTITY_NAME}, {ISIN}, v1, stale, source_age_days=45",
        version="v1",
        modified_naive=dates["stale_naive"],
        slides=v1_slides,
    )

    update_manifest_section(
        "pptx_fixtures",
        [
            {
                "filename": v2_path.name,
                "doc_type": "pptx",
                "slide_count": 6,
                "source_version": "v2",
                "source_age_days": 0,
                "as_of_date_offset_days": 0,
                "entity_name": ENTITY_NAME,
                "isin": ISIN,
                "amc": AMC_NAME,
                "metrics": {
                    "TER": "0.85%",
                    "NAV": "₹142.50",
                    "AUM": "₹4500 Cr",
                    "EXIT_LOAD": "1.00%",
                    "MINIMUM_INVESTMENT": "₹5000",
                    "EQUITY_ALLOCATION": "65%",
                },
                "compliance_keywords": COMPLIANCE_KEYWORDS_V2,
            },
            {
                "filename": v1_path.name,
                "doc_type": "pptx",
                "slide_count": 2,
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
    return [v2_path, v1_path]


if __name__ == "__main__":
    paths = generate_pptx()
    for p in paths:
        print(f"Generated PPTX: {p}")
