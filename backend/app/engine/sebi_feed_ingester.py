# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
# 
# Author: NuSummit Developers
#
# ===========================================================================

"""
sebi_feed_ingester.py
=======================
Channel A: Poll SEBI RSS feed for regulatory circulars.
- Detect new/updated entries
- Download PDFs with rate limiting
- Detect supersessions via title parsing
- Log all activity

Rate limits:
  - 1 RSS poll per 5 minutes
  - 3 PDF downloads per minute
  
Legal gate: Historical backfill waits for Phase 0 legal permission letter.
Live feed polling can proceed without special approval.
"""
from __future__ import annotations
import hashlib
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urljoin

import feedparser
import requests

from app.engine import config
from app.engine.ingestion_gateway import (
    IngestNamespace,
    IngestRequest,
    IngestionChannel,
    process_ingest,
)


logger = logging.getLogger(__name__)
_SEBI_POLL_LOG = config.LOG_DIR / "sebi_poll_log.jsonl"
_SEBI_ENTRY_HASH_FILE = config.LOG_DIR / "sebi_entry_hashes.txt"


class RateLimiter:
    """Token-bucket rate limiter."""
    
    def __init__(self, rate_per_minute: float):
        """Initialize a new instance of RateLimiter.

        Args:
            rate_per_minute (float): The rate per minute.
        """
        self.rate_per_minute = rate_per_minute
        self.tokens = rate_per_minute
        self.last_refill = time.time()
    
    def acquire(self, tokens: float = 1.0, blocking: bool = True) -> bool:
        """Try to acquire tokens. If blocking=True, wait if needed.
        Returns True if tokens acquired, False if rate limit exceeded (non-blocking).

        Args:
            tokens (float): Collection or list of tokens.
            blocking (bool): The blocking.

        Returns:
            bool: True if condition is met or operation succeeded, False otherwise.
        """
        now = time.time()
        elapsed = now - self.last_refill
        
        # Refill tokens
        refill_rate = self.rate_per_minute / 60.0
        self.tokens = min(self.rate_per_minute, self.tokens + elapsed * refill_rate)
        self.last_refill = now
        
        if self.tokens >= tokens:
            self.tokens -= tokens
            return True
        
        if blocking:
            wait_time = (tokens - self.tokens) / refill_rate
            time.sleep(wait_time)
            self.tokens -= tokens
            return True
        
        return False


class SEBIFeedIngester:
    """Ingester for SEBI regulatory feed."""
    
    def __init__(
        self,
        rss_url: str = config.SEBI_RSS_URL,
        poll_interval_minutes: int = config.SEBI_POLL_INTERVAL_MINUTES,
        download_rate_limit: int = config.SEBI_DOWNLOAD_RATE_LIMIT
    ):
        """Initialize a new instance of SEBIFeedIngester.

        Args:
            rss_url (str): The rss url.
            poll_interval_minutes (int): Collection or list of poll interval minutes.
            download_rate_limit (int): The download rate limit.
        """
        self.rss_url = rss_url
        self.poll_interval_minutes = poll_interval_minutes
        self.download_rate_limiter = RateLimiter(download_rate_limit)
        self.session = requests.Session()
        self._known_hashes = self._load_known_hashes()
    
    def _load_known_hashes(self) -> set[str]:
        """Load set of known entry hashes to avoid reprocessing.

        Returns:
            set[str]: List of resulting items or records.
        """
        if _SEBI_ENTRY_HASH_FILE.exists():
            return set(_SEBI_ENTRY_HASH_FILE.read_text().strip().split("\n"))
        return set()
    
    def _save_entry_hash(self, entry_hash: str) -> None:
        """Record a new entry hash.

        Args:
            entry_hash (str): The entry hash.
        """
        with open(_SEBI_ENTRY_HASH_FILE, "a") as f:
            f.write(entry_hash + "\n")
        self._known_hashes.add(entry_hash)
    
    def poll_sebi_rss(self) -> Dict[str, Any]:
        """
        Poll SEBI RSS feed and return results.
        
        Returns:
            Report with new_entries, supersessions, downloaded_count, errors
        """
        logger.info(f"[sebi] Polling RSS feed: {self.rss_url}")
        
        report = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "new_entries": [],
            "supersessions_detected": [],
            "downloaded_count": 0,
            "errors": [],
        }
        
        try:
            feed = feedparser.parse(self.rss_url)
        except Exception as e:
            logger.error(f"[sebi] Failed to parse RSS: {e}")
            report["errors"].append(str(e))
            return report
        
        if feed.bozo:
            logger.warning(f"[sebi] RSS parsing warnings: {feed.bozo_exception}")
        
        for entry in feed.entries[:20]:  # Limit to recent 20
            title = getattr(entry, "title", "") or "SEBI Circular"
            published = getattr(entry, "published", "") or ""
            link = getattr(entry, "link", "") or ""
            entry_hash = hashlib.sha256(f"{title}{published}{link}".encode()).hexdigest()

            # Skip if we've already processed this entry
            if entry_hash in self._known_hashes:
                continue

            logger.info(f"[sebi] New entry: {title}")
            report["new_entries"].append({
                "title": title,
                "published": published,
                "link": link,
            })

            # Detect supersession from title
            supersession = self.detect_supersession_from_title(title)
            if supersession:
                logger.info(f"[sebi] Supersession detected: {supersession}")
                report["supersessions_detected"].append(supersession)

            # Download PDF and record hash ONLY after download/ingest succeeds
            if link:
                try:
                    self.download_rate_limiter.acquire(blocking=True)
                    pdf_path = self.download_circular_pdf(link)
                    if pdf_path:
                        self._save_entry_hash(entry_hash)
                        report["downloaded_count"] += 1
                except Exception as e:
                    logger.error(f"[sebi] Failed to download {link}: {e}")
                    report["errors"].append(str(e))
            else:
                self._save_entry_hash(entry_hash)

        self._append_poll_log(report)
        logger.info(f"[sebi] Poll complete: {report['downloaded_count']} new PDFs")
        return report

    def _append_poll_log(self, report: Dict[str, Any]) -> None:
        """Append poll summary entry to sebi_poll_log.jsonl."""
        import json
        try:
            _SEBI_POLL_LOG.parent.mkdir(parents=True, exist_ok=True)
            with open(_SEBI_POLL_LOG, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(report, default=str) + "\n")
        except Exception as exc:
            logger.debug("Could not write SEBI poll log: %s", exc)
    
    def detect_supersession_from_title(self, title: str) -> Optional[Dict[str, str]]:
        """Parse title for supersession keywords.

        Examples:
          - "Circular 123 (Superseded by Circular 456)"
          - "Amendment to Master Circular XYZ"

        Returns:
            dict with {old: ..., new: ...} if supersession detected, else None

        Args:
            title (str): The title.
        """
        # Pattern 1: "X (Superseded by Y)"
        m = re.search(
            r"(?:Circular|Master Circular)[\s-]*(\d+)\s*\(.*Superseded\s+by\s*(?:Circular|Master Circular)[\s-]*(\d+)",
            title,
            re.IGNORECASE
        )
        if m:
            return {"old": m.group(1), "new": m.group(2), "reason": "superseded"}
        
        # Pattern 2: "Amendment to X"
        m = re.search(
            r"(?:Amendment|Modification).*?(?:Circular|Master Circular)[\s-]*(\d+)",
            title,
            re.IGNORECASE
        )
        if m:
            return {"old": m.group(1), "new": None, "reason": "amended"}
        
        return None
    
    @staticmethod
    def _extract_pdf_link_from_html(base_url: str, html_text: str) -> Optional[str]:
        """Extract first linked PDF URL from a SEBI circular HTML page."""
        from urllib.parse import parse_qs, urljoin, urlparse
        for pat in (
            r'href=["\']([^"\']+\.pdf(?:\?[^"\']*)?)["\']',
            r'(?:src|data)=["\']([^"\']+\.pdf(?:\?[^"\']*)?)["\']',
        ):
            m = re.search(pat, html_text, re.IGNORECASE)
            if m:
                resolved = urljoin(base_url, m.group(1))
                qs = parse_qs(urlparse(resolved).query)
                file_params = qs.get("file") or []
                if file_params and file_params[0].lower().endswith(".pdf"):
                    return urljoin(resolved, file_params[0])
                return resolved
        return None

    @staticmethod
    def _extract_readable_text_from_html(html_text: str) -> str:
        """Fallback readable text extractor when a circular page has no linked PDF."""
        from html.parser import HTMLParser

        class _TextExtractor(HTMLParser):
            def __init__(self) -> None:
                super().__init__()
                self.parts: list[str] = []
                self._skip = False

            def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
                if tag.lower() in ("script", "style", "noscript"):
                    self._skip = True

            def handle_endtag(self, tag: str) -> None:
                if tag.lower() in ("script", "style", "noscript"):
                    self._skip = False

            def handle_data(self, data: str) -> None:
                if not self._skip and data and data.strip():
                    self.parts.append(data.strip())

        parser = _TextExtractor()
        parser.feed(html_text)
        return "\n".join(parser.parts)

    def download_circular_pdf(self, url: str, dest_dir: Path = None) -> Optional[Path]:
        """
        Download a circular PDF (or extract linked PDF / text fallback) into canonical source_docs/.

        Args:
            url: direct PDF URL or HTML page containing PDF link
            dest_dir: directory override (defaults to canonical backend/data/source_docs/pdf)

        Returns:
            Path to saved file in canonical source_docs, or None if failed
        """
        from urllib.parse import urlparse
        from app.services.document_registry import canonical_source_root, sanitize_filename

        pdf_dest_dir = dest_dir or (canonical_source_root() / "pdf")
        text_dest_dir = dest_dir or (canonical_source_root() / "text")
        pdf_dest_dir.mkdir(parents=True, exist_ok=True)
        text_dest_dir.mkdir(parents=True, exist_ok=True)

        try:
            logger.info(f"[sebi] Downloading: {url}")
            resp = self.session.get(url, timeout=30, allow_redirects=True)
            resp.raise_for_status()
            effective_url = getattr(resp, "url", url) or url
            content_bytes = resp.content
            content_type = (resp.headers.get("content-type") or "").lower()

            # Follow linked PDF if response is HTML landing page
            if ("html" in content_type or not content_bytes.lstrip().startswith(b"%PDF")):
                html_text = content_bytes.decode("utf-8", errors="ignore")
                linked_pdf = self._extract_pdf_link_from_html(effective_url, html_text)
                if linked_pdf:
                    logger.info(f"[sebi] Following linked PDF {linked_pdf}")
                    pdf_resp = self.session.get(linked_pdf, timeout=30, allow_redirects=True)
                    pdf_resp.raise_for_status()
                    content_bytes = pdf_resp.content
                    effective_url = getattr(pdf_resp, "url", linked_pdf) or linked_pdf
                    content_type = (pdf_resp.headers.get("content-type") or "").lower()
                    resp = pdf_resp

            # Extract filename from Content-Disposition or URL
            parsed_path = urlparse(effective_url).path
            filename = Path(parsed_path).name or "sebi_circular"
            if "content-disposition" in resp.headers:
                m = re.search(
                    r'filename\*?=(?:UTF-8\'\')?"?([^";\r\n]+)"?',
                    resp.headers["content-disposition"],
                    re.IGNORECASE,
                )
                if m:
                    filename = m.group(1).strip()

            is_pdf = content_bytes.lstrip().startswith(b"%PDF")
            if is_pdf:
                filename = sanitize_filename(filename.split("?")[0])
                if not filename.lower().endswith(".pdf"):
                    filename = f"{Path(filename).stem}.pdf"
                saved_path = pdf_dest_dir / filename
                saved_path.write_bytes(content_bytes)
            else:
                extracted_text = self._extract_readable_text_from_html(
                    content_bytes.decode("utf-8", errors="ignore")
                )
                if not extracted_text.strip():
                    logger.warning(f"[sebi] Downloaded response from {effective_url} is neither PDF nor readable text")
                    return None
                filename = sanitize_filename(Path(filename.split("?")[0]).stem or "web_document") + ".txt"
                saved_path = text_dest_dir / filename
                saved_path.write_text(extracted_text, encoding="utf-8")

            logger.info(f"[sebi] Saved canonical document: {saved_path}")

            # Record provenance via gateway AND enqueue for vector/graph indexing if queue active
            req = IngestRequest(
                file_path=saved_path,
                source_channel=IngestionChannel.SEBI_RSS,
                namespace=IngestNamespace.SEBI_CIRCULAR,
                source_url=url,
                ingested_by="sebi_ingester",
                metadata={"sebi_pdf": is_pdf, "canonical_dir": str(saved_path.parent)},
            )
            result = process_ingest(req)
            if result.success:
                logger.info(f"[sebi] Gateway registered: {saved_path.name}")
            else:
                logger.info(f"[sebi] Gateway note for {saved_path.name}: {result.reason}")

            return saved_path

        except Exception as e:
            logger.error(f"[sebi] Download failed: {e}")
            return None
    
    def run_daily_sebi_poll(self) -> Dict[str, Any]:
        """Run a daily SEBI poll cycle.
        Can be called by the pipeline scheduler.

        Returns:
            Dict[str, Any]: Dictionary containing result data or status.
        """
        return self.poll_sebi_rss()


def get_sebi_poll_log() -> list[Dict[str, Any]]:
    """Read SEBI poll log.

    Returns:
        list[Dict[str, Any]]: List of resulting items or records.
    """
    import json
    events = []
    if _SEBI_POLL_LOG.exists():
        with open(_SEBI_POLL_LOG, "r") as f:
            for line in f:
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return events


if __name__ == "__main__":
    ingester = SEBIFeedIngester()
    report = ingester.run_daily_sebi_poll()
    print(report)

def detect_supersession_from_title(title: str) -> Optional[Dict[str, str]]:
    """Parse title for supersession keywords.

    This is a module-level wrapper for the method in SEBIFeedIngester.

    Examples:
      - "Circular 123 (Superseded by Circular 456)"
      - "Amendment to Master Circular XYZ"

    Returns:
        dict with {old: ..., new: ...} if supersession detected, else None

    Args:
        title (str): The title.
    """
    ingester = SEBIFeedIngester()
    return ingester.detect_supersession_from_title(title)