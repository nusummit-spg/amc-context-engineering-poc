# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
#
# Author: NuSummit Developers
#
# ===========================================================================
"""Generate all synthetic repair-pipeline document fixtures and fixtures_manifest.json."""

from __future__ import annotations

import sys
from pathlib import Path

_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from fixture_common import MANIFEST_PATH, get_reference_dates
from generate_synthetic_docx import generate_docx
from generate_synthetic_emails import generate_emails
from generate_synthetic_pdfs import generate_pdfs
from generate_synthetic_pptx import generate_pptx
from generate_synthetic_text import generate_text_and_markdown


def generate_all() -> list[Path]:
    """Generate PDF, DOCX, PPTX, EML, TXT, and MD fixtures using a shared UTC reference."""
    now = get_reference_dates()["now_utc"]
    generated: list[Path] = []
    generated.extend(generate_pdfs(now=now))
    generated.extend(generate_docx(now=now))
    generated.extend(generate_pptx(now=now))
    generated.extend(generate_emails(now=now))
    generated.extend(generate_text_and_markdown(now=now))
    return generated


if __name__ == "__main__":
    files = generate_all()
    print(f"Generated {len(files)} fixture files:")
    for f in files:
        print(f"  - {f}")
    print(f"Manifest: {MANIFEST_PATH}")
