# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
#
# Author: NuSummit Developers
#
# ===========================================================================
"""Production remediation planning, deduplication, and circuit-breaking for self-evaluation.

Separates failure detection from safe remediation so that:
- Clean responses resolve cleanly without repairs.
- Runtime LLM / citation hallucinations purge poisoned cache entries and alert
  without overwriting Neo4j or FAISS ground truth.
- Source staleness / retrieval coverage gaps enqueue deduplicated canonical
  source-resync jobs (re-ingesting/re-embedding authoritative documents).
- Infrastructure outage spikes trip a sliding-window circuit breaker instead of
  emitting storm repairs.
"""
from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass, field
import hashlib
import logging
import threading
import time
from typing import Any, Deque, Dict, List, Optional

from sqlalchemy.orm import Session

logger = logging.getLogger("app.validation.remediation_planner")


@dataclass
class PassiveRemediationPlan:
    """Actionable, deduplicated remediation decision derived from evaluation findings."""

    action: str  # none | purge_cache_and_alert | canonical_source_resync | governed_patch_repair | defer_dependency_outage | defer_circuit_breaker
    failure_category: str  # none | runtime_model_error | source_staleness | infra_outage | review_required | human_feedback
    repair: bool
    repair_target: Optional[str]
    dedup_key: Optional[str] = None
    affected_document_ids: List[str] = field(default_factory=list)
    affected_entities: List[str] = field(default_factory=list)
    corroboration_count: int = 1
    circuit_breaker_tripped: bool = False
    notes: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class PassiveFailureCircuitBreaker:
    """Sliding-window circuit breaker guarding against mass failure/outage storms."""

    def __init__(
        self,
        *,
        window_seconds: float = 300.0,
        outage_threshold: int = 8,
        burst_threshold: int = 25,
    ) -> None:
        self.window_seconds = float(window_seconds)
        self.outage_threshold = int(outage_threshold)
        self.burst_threshold = int(burst_threshold)
        self._lock = threading.Lock()
        self._outage_timestamps: Deque[float] = deque()
        self._mutation_timestamps: Deque[float] = deque()

    def _prune(self, dq: Deque[float], now: float) -> None:
        cutoff = now - self.window_seconds
        while dq and dq[0] < cutoff:
            dq.popleft()

    def record_outage(self, now: Optional[float] = None) -> int:
        """Record an infrastructure/dependency error timestamp and return recent count."""
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            self._prune(self._outage_timestamps, ts)
            self._outage_timestamps.append(ts)
            return len(self._outage_timestamps)

    def record_mutation_trigger(self, now: Optional[float] = None) -> int:
        """Record an automated resync/repair trigger timestamp and return recent count."""
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            self._prune(self._mutation_timestamps, ts)
            self._mutation_timestamps.append(ts)
            return len(self._mutation_timestamps)

    def is_open(self, now: Optional[float] = None) -> bool:
        """Return True if outage storm or excessive mutation rate threshold is breached."""
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            self._prune(self._outage_timestamps, ts)
            self._prune(self._mutation_timestamps, ts)
            return (
                len(self._outage_timestamps) >= self.outage_threshold
                or len(self._mutation_timestamps) >= self.burst_threshold
            )

    def reset(self) -> None:
        """Reset recorded events (primarily for deterministic unit testing)."""
        with self._lock:
            self._outage_timestamps.clear()
            self._mutation_timestamps.clear()


_passive_circuit_breaker: Optional[PassiveFailureCircuitBreaker] = None


def get_passive_circuit_breaker() -> PassiveFailureCircuitBreaker:
    """Return shared sliding-window passive remediation circuit breaker."""
    global _passive_circuit_breaker
    if _passive_circuit_breaker is None:
        _passive_circuit_breaker = PassiveFailureCircuitBreaker()
    return _passive_circuit_breaker


def _extract_evidence_targets(
    response_id: str,
    db: Optional[Session],
) -> Dict[str, Any]:
    """Read affected document_ids, entity identifiers, query_text, and tenant from QueryEvidence."""
    out: Dict[str, Any] = {
        "query_text": "",
        "tenant_id": "default",
        "document_ids": [],
        "entities": [],
    }
    if db is None:
        return out
    try:
        from app.evaluation.evidence_pack import build_evidence_pack_from_query_evidence
        from app.schemas.query_evidence_table import QueryEvidence

        qe = db.query(QueryEvidence).filter(QueryEvidence.response_id == response_id).first()
        if not qe:
            return out
        pack = build_evidence_pack_from_query_evidence(qe)
        out["query_text"] = pack.get("query") or ""
        out["tenant_id"] = pack.get("tenant_id") or getattr(qe, "tenant_id", None) or "default"
        out["document_ids"] = list(pack.get("document_ids") or [])
        entities: List[str] = []
        for k in ("entity_id", "entity_name"):
            val = pack.get(k)
            if val and str(val) not in entities:
                entities.append(str(val))
        out["entities"] = entities
    except Exception as exc:
        logger.debug("Could not extract QueryEvidence targets for %s: %s", response_id, exc)
    return out


def _make_dedup_key(prefix: str, tenant_id: str, parts: List[str]) -> str:
    joined = "|".join(str(p).strip().lower() for p in parts if p)
    digest = hashlib.sha256(f"{tenant_id}:{joined}".encode("utf-8")).hexdigest()[:16]
    return f"{prefix}:{tenant_id}:{digest}"


def plan_passive_automatic_remediation(
    *,
    response_id: str,
    findings: Dict[str, Any],
    db: Optional[Session] = None,
    circuit_breaker: Optional[PassiveFailureCircuitBreaker] = None,
) -> PassiveRemediationPlan:
    """Classify Step 7/Step 1 passive automatic findings into a safe production action."""
    breaker = circuit_breaker or get_passive_circuit_breaker()
    targets = _extract_evidence_targets(response_id, db)
    tenant = targets["tenant_id"]
    doc_ids = targets["document_ids"]
    entities = targets["entities"]
    query_text = targets["query_text"]

    has_infra_error = bool(findings.get("tier1a_errors"))
    staleness_failures = list(findings.get("tier1a_staleness_failures") or [])
    runtime_failures = (
        list(findings.get("tier1a_runtime_failures") or [])
        + list(findings.get("tier2_failures") or [])
        + list(findings.get("tier3_failures") or [])
    )
    all_failures = (
        list(findings.get("tier1a_failures") or [])
        + list(findings.get("tier2_failures") or [])
        + list(findings.get("tier3_failures") or [])
    )
    warnings = list(findings.get("tier3_warnings") or [])
    adj_verdict = findings.get("adjudication_verdict") or ""
    auto_cat = findings.get("automated_category")

    # 1. Dependency / runtime evaluation error -> defer without creating data repairs
    if has_infra_error and not staleness_failures and not runtime_failures:
        breaker.record_outage()
        return PassiveRemediationPlan(
            action="defer_dependency_outage",
            failure_category="infra_outage",
            repair=False,
            repair_target=None,
            dedup_key=_make_dedup_key("outage", tenant, [response_id]),
            affected_document_ids=doc_ids,
            affected_entities=entities,
            notes="Evaluation encountered an infrastructure error; deferred without mutating stores.",
        )

    # 2. Clean response -> no repair needed
    if not all_failures and adj_verdict != "invalid":
        if warnings or adj_verdict in ("partially_valid", "insufficient_evidence", "subjective") or auto_cat in (
            "auto_compliance_issue",
            "auto_low_quality",
        ):
            return PassiveRemediationPlan(
                action="none",
                failure_category="review_required",
                repair=False,
                repair_target=None,
                dedup_key=_make_dedup_key("review", tenant, [query_text or response_id]),
                affected_document_ids=doc_ids,
                affected_entities=entities,
                notes="Flagged for human review without automatic store mutation.",
            )
        return PassiveRemediationPlan(
            action="none",
            failure_category="none",
            repair=False,
            repair_target=None,
            affected_document_ids=doc_ids,
            affected_entities=entities,
        )

    # 3. Source staleness (C02_SOURCE_CURRENCY fail) -> deduplicated canonical source resync
    if staleness_failures:
        if breaker.is_open():
            logger.warning(
                "PASSIVE_CIRCUIT_BREAKER_OPEN: blocking automated source resync for response_id=%s",
                response_id,
            )
            return PassiveRemediationPlan(
                action="defer_circuit_breaker",
                failure_category="source_staleness",
                repair=False,
                repair_target=None,
                dedup_key=_make_dedup_key("resync", tenant, doc_ids or entities or [response_id]),
                affected_document_ids=doc_ids,
                affected_entities=entities,
                circuit_breaker_tripped=True,
                notes="Circuit breaker tripped due to failure/outage burst; deferred automated resync.",
            )
        breaker.record_mutation_trigger()
        return PassiveRemediationPlan(
            action="canonical_source_resync",
            failure_category="source_staleness",
            repair=True,
            repair_target="vector",
            dedup_key=_make_dedup_key("resync", tenant, doc_ids or entities or [query_text or response_id]),
            affected_document_ids=doc_ids,
            affected_entities=entities,
            notes="Stale retrieved source detected; scheduled canonical source resync/reindex without overwriting canonical facts directly.",
        )

    # 4. Runtime LLM / citation / NLI / Critic failure -> purge poisoned cache & alert (preserve stores!)
    return PassiveRemediationPlan(
        action="purge_cache_and_alert",
        failure_category="runtime_model_error",
        repair=False,
        repair_target=None,
        dedup_key=_make_dedup_key("runtime", tenant, [query_text or response_id] + entities),
        affected_document_ids=doc_ids,
        affected_entities=entities,
        notes="Runtime synthesis/citation error against retrieved context; evicting semantic cache entry without mutating Neo4j/FAISS.",
    )


def apply_runtime_cache_eviction(
    response_id: str,
    plan: Dict[str, Any],
    db: Optional[Session] = None,
) -> int:
    """Evict poisoned semantic-cache entries when runtime hallucination or source staleness occurs."""
    action = plan.get("action")
    if action not in ("purge_cache_and_alert", "canonical_source_resync"):
        return 0
    targets = _extract_evidence_targets(response_id, db)
    query_text = targets.get("query_text") or ""
    if not query_text:
        return 0
    try:
        from app.retrieval.cache import get_semantic_cache

        tenant = targets.get("tenant_id")
        eff_tenant = None if tenant in (None, "default") else tenant
        evicted = get_semantic_cache().invalidate_query(query_text, tenant_id=eff_tenant)
        if not evicted and eff_tenant:
            evicted = get_semantic_cache().invalidate_query(query_text)
        return evicted
    except Exception as exc:
        logger.debug("Semantic cache eviction notice for %s: %s", response_id, exc)
        return 0
