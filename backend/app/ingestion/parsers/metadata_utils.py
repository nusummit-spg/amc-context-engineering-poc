# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
#
# Author: NuSummit Developers
#
# ===========================================================================
"""Shared parser helper for extracting source_version, source_updated_at, and source_age_days."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, Optional

_SOURCE_VERSION_RE = re.compile(
    r"(?:^|[;\n|])\s*Source[\s_-]*Version\s*[:=]\s*([^\s;\n,|]+)",
    re.IGNORECASE,
)
_SOURCE_UPDATED_AT_RE = re.compile(
    r"(?:^|[;\n|])\s*Source[\s_-]*Updated[\s_-]*At\s*[:=]\s*([^\n;|]+)",
    re.IGNORECASE,
)
_AS_OF_DATE_RE = re.compile(
    r"(?:^|[;\n|])\s*As[\s_-]*Of[\s_-]*Date\s*[:=]\s*([^\n;|]+)",
    re.IGNORECASE,
)
_SOURCE_AGE_DAYS_RE = re.compile(
    r"(?:^|[;\n|])\s*Source[\s_-]*Age[\s_-]*Days\s*[:=]\s*(\d+)\b",
    re.IGNORECASE,
)
_PDF_DATE_RE = re.compile(
    r"^D:(\d{4})(\d{2})?(\d{2})?(\d{2})?(\d{2})?(\d{2})?([Zz]|[+-]\d{2}'?\d{2}'?)?$"
)


def _parse_any_datetime(value: Any) -> Optional[datetime]:
    """Parse datetime, ISO-8601, RFC-2822, or PDF Info date strings into UTC datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)

    raw = str(value).strip()
    if not raw:
        return None

    # PDF date format: D:YYYYMMDDHHmmSSOHH'mm'
    pdf_m = _PDF_DATE_RE.match(raw)
    if pdf_m:
        year = int(pdf_m.group(1))
        month = int(pdf_m.group(2) or 1)
        day = int(pdf_m.group(3) or 1)
        hour = int(pdf_m.group(4) or 0)
        minute = int(pdf_m.group(5) or 0)
        second = int(pdf_m.group(6) or 0)
        return datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)

    # ISO-8601 (date or full datetime, including trailing 'Z')
    iso_candidate = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(iso_candidate)
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except ValueError:
        pass

    # RFC-2822 / RFC-5322 email Date header
    try:
        dt = parsedate_to_datetime(raw)
        if dt is not None:
            return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except (TypeError, ValueError, IndexError):
        pass

    return None


def extract_temporal_metadata(
    *,
    text: str = "",
    extra_text: Optional[str] = None,
    source_version: Optional[str] = None,
    source_updated_at: Any = None,
    source_age_days: Optional[int] = None,
    reference_now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Extract normalized source currency metadata from structured properties and document text."""
    combined = "\n".join(part for part in (extra_text or "", text or "") if part)

    resolved_version = str(source_version).strip() if source_version and str(source_version).strip() else None
    if not resolved_version and combined:
        m = _SOURCE_VERSION_RE.search(combined)
        if m:
            resolved_version = m.group(1).strip()

    parsed_dt = _parse_any_datetime(source_updated_at)
    if parsed_dt is None and combined:
        for pattern in (_SOURCE_UPDATED_AT_RE, _AS_OF_DATE_RE):
            m = pattern.search(combined)
            if m:
                parsed_dt = _parse_any_datetime(m.group(1).strip())
                if parsed_dt is not None:
                    break

    resolved_age: Optional[int] = None
    if source_age_days is not None:
        try:
            resolved_age = max(0, int(source_age_days))
        except (TypeError, ValueError):
            resolved_age = None
    if resolved_age is None and combined:
        m = _SOURCE_AGE_DAYS_RE.search(combined)
        if m:
            resolved_age = max(0, int(m.group(1)))
    if resolved_age is None and parsed_dt is not None:
        now_utc = (reference_now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        resolved_age = max(0, (now_utc - parsed_dt).days)

    out: Dict[str, Any] = {}
    if resolved_version is not None:
        out["source_version"] = resolved_version
    if parsed_dt is not None:
        out["source_updated_at"] = parsed_dt.replace(microsecond=0).isoformat()
    if resolved_age is not None:
        out["source_age_days"] = resolved_age
    return out
