# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
#
# Author: NuSummit Developers
#
# ===========================================================================
"""Generate synthetic v2 and v1_stale RFC-5322 email (.eml) fixtures for the repair test pipeline."""

from __future__ import annotations

from datetime import datetime
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path
from typing import Dict, List

from fixture_common import (
    AMC_NAME,
    COMPLIANCE_KEYWORDS_V1,
    COMPLIANCE_KEYWORDS_V2,
    DOCS_DIR,
    ENTITY_NAME,
    ISIN,
    METRICS_V1_STALE,
    SEBI_REG_NO,
    get_reference_dates,
    update_manifest_section,
)


def _write_eml(
    output_path: Path,
    *,
    headers: Dict[str, str],
    body: str,
) -> Path:
    """Serialize an RFC-5322 UTF-8 plain-text email message."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    msg = EmailMessage()
    for key, val in headers.items():
        msg[key] = val
    msg.set_content(body, subtype="plain", charset="utf-8")
    output_path.write_bytes(msg.as_bytes())
    return output_path


def generate_emails(now: datetime | None = None) -> List[Path]:
    """Generate both v2 and v1_stale EML fixtures and register them in fixtures_manifest.json."""
    dates = get_reference_dates(now)

    v2_body = "\n".join(
        [
            f"Circular Notice for {ENTITY_NAME} (ISIN: {ISIN}), managed by {AMC_NAME}.",
            "For Direct Plan unitholders, the current Total Expense Ratio (TER) is 0.85% per annum.",
            "",
            "--- Original Message ---",
            f"Update on Net Asset Value (NAV) for {ENTITY_NAME} ({ISIN}): the applicable NAV is ₹142.50 per unit.",
            "",
            "--- Original Message ---",
            f"Update on Assets Under Management (AUM) for {ENTITY_NAME} ({ISIN}): total AUM stands at ₹4500 Cr.",
            "",
            "--- Original Message ---",
            f"Exit Load terms for {ENTITY_NAME} ({ISIN}): an Exit Load of 1.00% applies on redemptions within 365 days of allotment.",
            "",
            "--- Original Message ---",
            f"Minimum investment disclosure for {ENTITY_NAME} ({ISIN}): the minimum lump-sum investment is ₹5000.",
            "",
            "--- Original Message ---",
            f"SEBI and AMFI Regulatory Disclosure for {ENTITY_NAME} ({ISIN}): pursuant to SEBI Master Circular and AMFI categorization norms, the scheme must maintain at least 65% equity allocation across market capitalizations. Any breach of this mandatory statutory threshold requires immediate regulatory compliance reporting.",
            "",
        ]
    )

    v1_body = "\n".join(
        [
            f"Superseded Circular Notice for {ENTITY_NAME} (ISIN: {ISIN}), managed by {AMC_NAME}.",
            "For Direct Plan unitholders, the historical Total Expense Ratio (TER) was 1.05% per annum.",
            "",
            "--- Original Message ---",
            f"SEBI and AMFI Regulatory Disclosure for {ENTITY_NAME} ({ISIN}): minimum statutory equity allocation under SEBI categorization guidelines is 65%.",
            "",
        ]
    )

    v2_path = DOCS_DIR / "nusummit_horizon_flexi_cap_v2.eml"
    v1_path = DOCS_DIR / "nusummit_horizon_flexi_cap_v1_stale.eml"

    _write_eml(
        v2_path,
        headers={
            "Subject": f"{ENTITY_NAME} Regulatory and Factsheet Circular",
            "From": "NuSummit Compliance Desk <compliance@nusummit.com>",
            "To": "Institutional Unitholders <investors@nusummit.com>",
            "Date": format_datetime(dates["now_utc"]),
            "Message-ID": "<nusummit-flexicap-circular-v2@amc.nusummit.com>",
            "X-Sender-AMC": AMC_NAME,
            "X-Regulatory-SEBI-Reg-No": SEBI_REG_NO,
            "X-Source-Version": "v2",
        },
        body=v2_body,
    )

    _write_eml(
        v1_path,
        headers={
            "Subject": f"{ENTITY_NAME} Superseded TER Circular",
            "From": "NuSummit Compliance Desk <compliance@nusummit.com>",
            "To": "Institutional Unitholders <investors@nusummit.com>",
            "Date": format_datetime(dates["stale_utc"]),
            "Message-ID": "<nusummit-flexicap-circular-v1@amc.nusummit.com>",
            "X-Sender-AMC": AMC_NAME,
            "X-Source-Version": "v1",
        },
        body=v1_body,
    )

    update_manifest_section(
        "eml_fixtures",
        [
            {
                "filename": v2_path.name,
                "doc_type": "email",
                "source_version": "v2",
                "source_age_days": 0,
                "date_header_offset_days": 0,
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
                "doc_type": "email",
                "source_version": "v1",
                "source_age_days": 45,
                "date_header_offset_days": -45,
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
    paths = generate_emails()
    for p in paths:
        print(f"Generated EML: {p}")
