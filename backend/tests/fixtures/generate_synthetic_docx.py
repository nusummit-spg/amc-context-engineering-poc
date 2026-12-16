# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
#
# Author: NuSummit Developers
#
# ===========================================================================
"""Generate synthetic v2 and v1_stale Word (.docx) fixtures for the repair test pipeline."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import List, Sequence, Tuple

from docx import Document as DocxFile

from fixture_common import (
    AMC_NAME,
    BENCHMARK,
    COMPLIANCE_KEYWORDS_V1,
    COMPLIANCE_KEYWORDS_V2,
    DOCS_DIR,
    ENTITY_NAME,
    ISIN,
    METRICS_V2,
    get_reference_dates,
    update_manifest_section,
)


def _write_docx(
    output_path: Path,
    *,
    title: str,
    subject: str,
    keywords: str,
    version: str,
    modified_naive: datetime,
    sections: Sequence[Tuple[str, Sequence[str]]],
) -> Path:
    """Create a .docx document with Heading 1 sections and explicit core_properties."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    doc = DocxFile()
    props = doc.core_properties
    props.title = title
    props.author = AMC_NAME
    props.subject = subject
    props.keywords = keywords
    props.version = version
    props.created = modified_naive
    props.modified = modified_naive

    for heading, paragraphs in sections:
        doc.add_heading(heading, level=1)
        for text in paragraphs:
            doc.add_paragraph(text)

    doc.save(str(output_path))
    return output_path


def generate_docx(now: datetime | None = None) -> List[Path]:
    """Generate both v2 and v1_stale DOCX fixtures and register them in fixtures_manifest.json."""
    dates = get_reference_dates(now)

    v2_sections: List[Tuple[str, Sequence[str]]] = [
        (
            "Scheme Metadata and Identifiers",
            [
                f"Entity: {ENTITY_NAME}",
                f"ISIN: {ISIN}",
                f"AMC: {AMC_NAME}",
                f"Benchmark: {BENCHMARK}",
                "Source Version: v2",
                f"As Of Date: {dates['v2_today_date']}",
            ],
        ),
        (
            "Direct Plan TER",
            [
                f"For {ENTITY_NAME} (ISIN: {ISIN}), the Direct Plan Total Expense Ratio (TER) is 0.85% per annum.",
            ],
        ),
        (
            "Net Asset Value",
            [
                f"For {ENTITY_NAME} (ISIN: {ISIN}), the current Net Asset Value (NAV) is ₹142.50 per unit.",
            ],
        ),
        (
            "Assets Under Management",
            [
                f"For {ENTITY_NAME} (ISIN: {ISIN}), the Assets Under Management (AUM) stand at ₹4500 Cr.",
            ],
        ),
        (
            "Exit Load Details",
            [
                f"For {ENTITY_NAME} (ISIN: {ISIN}), the Exit Load is 1.00% if redeemed or switched out within 365 days of allotment.",
            ],
        ),
        (
            "Minimum Lump Sum Investment",
            [
                f"For {ENTITY_NAME} (ISIN: {ISIN}), the minimum lump-sum investment is ₹5000.",
            ],
        ),
        (
            "SEBI and AMFI Regulatory Allocation",
            [
                f"Under SEBI Master Circular and AMFI compliance rules, {ENTITY_NAME} (ISIN: {ISIN}) must maintain a minimum equity allocation threshold of 65% across market capitalizations. Any breach of this mandatory statutory limit requires compliance escalation.",
            ],
        ),
    ]

    v1_sections: List[Tuple[str, Sequence[str]]] = [
        (
            "Scheme Metadata and Identifiers",
            [
                f"Entity: {ENTITY_NAME}",
                f"ISIN: {ISIN}",
                f"AMC: {AMC_NAME}",
                "Source Version: v1",
                f"As Of Date: {dates['stale_date']}",
            ],
        ),
        (
            "Historical Direct Plan TER",
            [
                f"For {ENTITY_NAME} (ISIN: {ISIN}), the historical Direct Plan Total Expense Ratio (TER) was 1.05% per annum.",
            ],
        ),
    ]

    v2_path = DOCS_DIR / "nusummit_horizon_flexi_cap_v2.docx"
    v1_path = DOCS_DIR / "nusummit_horizon_flexi_cap_v1_stale.docx"

    _write_docx(
        v2_path,
        title=f"{ENTITY_NAME} Factsheet",
        subject=f"Current Factsheet (v2) - {ISIN}",
        keywords=f"{ENTITY_NAME}, {ISIN}, v2, source_age_days=1",
        version="v2",
        modified_naive=dates["v2_naive"],
        sections=v2_sections,
    )

    _write_docx(
        v1_path,
        title=f"{ENTITY_NAME} Historical Addendum",
        subject=f"Superseded Addendum (v1) - {ISIN}",
        keywords=f"{ENTITY_NAME}, {ISIN}, v1, stale, source_age_days=45",
        version="v1",
        modified_naive=dates["stale_naive"],
        sections=v1_sections,
    )

    update_manifest_section(
        "docx_fixtures",
        [
            {
                "filename": v2_path.name,
                "doc_type": "docx",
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
                "filename": v1_path.name,
                "doc_type": "docx",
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
    paths = generate_docx()
    for p in paths:
        print(f"Generated DOCX: {p}")
