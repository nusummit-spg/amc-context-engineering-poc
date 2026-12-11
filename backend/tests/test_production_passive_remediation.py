# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
#
# Author: NuSummit Developers
#
# ===========================================================================
"""Production tests for passive self-evaluation, false-positive hardening,
pre-cache guardrails, deduplicated source resync, circuit breakers, and real FAISS reindexing.
"""

from datetime import datetime, timedelta, timezone
import uuid
from unittest.mock import patch

import numpy as np
import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.schemas  # noqa: F401
from app.core.database import Base
from app.evaluation.deterministic_rules import DeterministicRuleEngine, RuleVerdict
from app.evaluation.evidence_pack import build_evidence_pack_from_query_evidence
from app.models.query import AssembledContext, GraphFact, RetrievedChunk, SourceAttribution
from app.retrieval.cache import SemanticQueryCache
from app.retrieval.orchestrator import RetrievalOrchestrator
from app.schemas.chat_sessions_table import ChatSession
from app.schemas.models import EntryRoute, LifecycleStatus, _now_iso
from app.schemas.outbox_events_table import OutboxEvent
from app.schemas.query_evidence_table import QueryEvidence
from app.schemas.reindex_jobs_table import ReindexJob
from app.schemas.repair_proposals import RepairProposal
from app.schemas.response_feedback_table import ResponseFeedback
from app.schemas.unified_evaluation_records_table import UnifiedEvaluationRecord
from app.services import feedback as feedback_service
from app.services.outbox_processor import OutboxProcessor
from app.validation.remediation_planner import (
    PassiveFailureCircuitBreaker,
    plan_passive_automatic_remediation,
)
from app.vector.client import VectorStore


@pytest.fixture(autouse=True)
def _reset_passive_circuit_breaker():
    """Keep circuit breaker state isolated between tests."""
    from app.validation.remediation_planner import get_passive_circuit_breaker
    get_passive_circuit_breaker().reset()
    yield
    get_passive_circuit_breaker().reset()


@pytest.fixture
def isolated_db():
    """Isolated per-test in-memory SQLite session with foreign keys enabled."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _enable_fk(dbapi_conn, _record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    session = Session()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _fake_embedder(text_or_texts):
    def _vec(text: str) -> np.ndarray:
        rng = np.random.RandomState(abs(hash(text)) % (2**31))
        v = rng.randn(384).astype("float32")
        v /= np.linalg.norm(v) + 1e-12
        return v

    if isinstance(text_or_texts, list):
        return np.vstack([_vec(t) for t in text_or_texts])
    return _vec(text_or_texts)


def _seed_turn(
    db,
    *,
    query_text: str,
    response_text: str,
    chunks: list[dict],
    source_age_days: int | None = None,
    graph_edges: list[dict] | None = None,
    feedback_text: str | None = None,
    selected_categories: list[str] | None = None,
    entry_route_after_loop: EntryRoute = EntryRoute.AUTOMATIC,
    tenant_id: str = "tenant_alpha",
):
    uid = uuid.uuid4().hex[:8]
    session_id = f"sess_prod_{uid}"
    response_id = f"resp_prod_{uid}"
    feedback_id = f"fb_prod_{uid}"
    now_iso = _now_iso()

    db.add(ChatSession(session_id=session_id, user_id="passive_user", created_at=now_iso, updated_at=now_iso))
    db.flush()

    assembled: dict = {"chunks": chunks}
    if source_age_days is not None:
        assembled["source_age_days"] = source_age_days

    db.add(
        QueryEvidence(
            response_id=response_id,
            session_id=session_id,
            user_id="passive_user",
            tenant_id=tenant_id,
            query_text=query_text,
            retrieval_mode="contextgraph",
            assembled_context_json=assembled,
            synthesis_output_json={"answer": response_text},
            graph_highlight_json={"edges": graph_edges or [], "entities": ["Axis Bluechip Fund"]},
            created_at=now_iso,
        )
    )
    db.flush()

    db.add(
        ResponseFeedback(
            feedback_id=feedback_id,
            response_id=response_id,
            interaction_id=f"int_prod_{uid}",
            session_id=session_id,
            turn_number=1,
            query_text=query_text,
            actor_id="passive_user" if feedback_text else None,
            actor_role="Analyst" if feedback_text else None,
            selected_categories=selected_categories or [],
            feedback_text=feedback_text,
            created_at=now_iso,
            updated_at=now_iso,
        )
    )
    db.commit()
    return session_id, response_id, feedback_id


def test_deterministic_rules_prevent_false_positives_and_normalize_units():
    """Years, dates, list bullets, bps/Cr aliases, derived sums, and [1] citations pass without false failures."""
    engine = DeterministicRuleEngine(source_max_age_days=7, numeric_deviation_threshold=0.05)

    # Calendar years, dates, bullet numbering, bps vs %, Cr vs Lakh, derived sum (10 + 5 = 15), and [1] citation
    evidence = {
        "chunks": [
            {
                "chunk_id": "src.1",
                "text": "The TER is 0.79% and AUM is 150 Lakh as of circular 2024. Base fee 10.0% plus exit 5.0%.",
                "updated_at": (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(),
            }
        ],
        "chunk_ids": ["src.1"],
    }
    response = (
        "1. Per SEBI circular 2025 dated 31 March 2025:\n"
        "The TER is 79 bps, AUM is 1.5 Cr, and combined fee is 15.0% [1]."
    )

    results = {r.rule_id: r for r in engine.evaluate_all(response, evidence)}
    assert results["C02_SOURCE_CURRENCY"].verdict == RuleVerdict.PASS
    assert results["C03_NUMERIC_ACCURACY"].verdict == RuleVerdict.PASS
    assert results["F06_CITATION_INTEGRITY"].verdict == RuleVerdict.PASS

    # Broken [99] citation still fails F06
    bad_cit = engine.evaluate_citation_integrity("Wrong citation ref [99].", evidence)
    assert bad_cit.verdict == RuleVerdict.FAIL
    assert "99" in bad_cit.evidence["broken_citations"]

    # True numeric hallucination still fails C03
    bad_num = engine.evaluate_numeric_accuracy("The TER is 2.40%.", evidence)
    assert bad_num.verdict == RuleVerdict.FAIL


def test_pre_cache_grounding_gate_and_targeted_cache_eviction():
    """Pre-cache gate blocks hallucinated answers from entering cache; invalidate_query evicts selectively."""
    orch = RetrievalOrchestrator.__new__(RetrievalOrchestrator)
    context = AssembledContext(
        context_text="Axis Bluechip Fund has TER 0.82% [src.1].",
        token_count=20,
        token_budget=100,
        sources=[
            SourceAttribution(
                source_index=1,
                document_id="factsheet_axis.pdf",
                document_title="factsheet_axis.pdf",
                chunk_id="src.1",
                snippet="Axis Bluechip Fund has TER 0.82%.",
                verbatim_text="Axis Bluechip Fund has TER 0.82%.",
            )
        ],
        quality_score=0.92,
        passed_quality_gate=True,
    )

    ok, reason = orch._passes_pre_cache_grounding_gate(
        query="What is TER of Axis Bluechip Fund?",
        answer_text="The TER of Axis Bluechip Fund is 0.82% [1].",
        context=context,
        facts=[
            GraphFact(
                subject="Axis Bluechip Fund",
                predicate="has_ter",
                object="0.82%",
                statement="Axis Bluechip Fund has_ter 0.82%",
            )
        ],
    )
    assert ok is True
    assert reason is None

    blocked, block_reason = orch._passes_pre_cache_grounding_gate(
        query="What is TER of Axis Bluechip Fund?",
        answer_text="The TER is 2.95%.",
        context=context,
        facts=[],
    )
    assert blocked is False
    assert "C03_NUMERIC_ACCURACY" in (block_reason or "")

    # Targeted query eviction preserves unrelated cache entries
    cache = SemanticQueryCache(dim=384)
    q1 = "What is the TER of Axis Bluechip Fund?"
    q2 = "What is the exit load of HDFC Top 100?"
    cache.store(q1, {"answer": "Wrong 2.95%"}, embedder=_fake_embedder, tenant_id="t1")
    cache.store(q2, {"answer": "Exit load is 1%"}, embedder=_fake_embedder, tenant_id="t1")
    assert cache.count() == 2

    removed = cache.invalidate_query(q1, tenant_id="t1")
    assert removed == 1
    assert cache.count() == 1
    assert cache.lookup(q1, embedder=_fake_embedder, tenant_id="t1") is None
    assert cache.lookup(q2, embedder=_fake_embedder, tenant_id="t1")["answer"] == "Exit load is 1%"


def test_passive_clean_and_hallucination_cache_eviction(isolated_db, monkeypatch):
    """Unconditional Step 7 evaluation resolves clean passive turns and purges cache on LLM hallucination."""
    cache = SemanticQueryCache(dim=384)
    monkeypatch.setattr("app.retrieval.cache.get_semantic_cache", lambda: cache)
    monkeypatch.setattr(feedback_service, "_FEEDBACK_LOOP_AVAILABLE", True)

    # Case A: Clean passive turn -> VALIDATED, no repair, cache untouched
    q_clean = "What is the NAV of SBI Bluechip?"
    s1, r1, f1 = _seed_turn(
        isolated_db,
        query_text=q_clean,
        response_text="The NAV of SBI Bluechip is 78.40 [1].",
        chunks=[
            {
                "chunk_id": "src.1",
                "document_id": "sbi_nav.pdf",
                "text": "SBI Bluechip NAV is 78.40.",
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        ],
    )
    cache.store(q_clean, {"answer": "The NAV is 78.40"}, embedder=_fake_embedder, tenant_id="tenant_alpha")

    def _fake_loop_creates_record(feedback_id, session_id, response_id, source, config, db, evidence_adapter):
        isolated_db.add(
            UnifiedEvaluationRecord(
                session_id=session_id,
                response_id=response_id,
                entry_route=EntryRoute.AUTOMATIC,
                evidence_snapshot_ref=response_id,
                root_cause="model",
                lifecycle_status=LifecycleStatus.OPEN,
                repair=False,
                repair_target=None,
                deterministic_results=None,
            )
        )
        isolated_db.commit()
        return True

    monkeypatch.setattr(feedback_service, "start_feedback_loop", _fake_loop_creates_record)
    res_clean = feedback_service.trigger_feedback_loop(
        feedback_id=f1, session_id=s1, response_id=r1, source="passive", db=isolated_db
    )
    assert res_clean.repair is False
    assert res_clean.lifecycle_status == LifecycleStatus.RESOLVED.value
    assert isinstance(res_clean.deterministic_results, list) and len(res_clean.deterministic_results) == 3
    assert cache.lookup(q_clean, embedder=_fake_embedder, tenant_id="tenant_alpha") is not None

    # Case B: LLM numeric hallucination on passive turn -> repair=False (stores intact), cache purged!
    q_hall = "What is the TER of Axis Bluechip?"
    s2, r2, f2 = _seed_turn(
        isolated_db,
        query_text=q_hall,
        response_text="The TER is 3.50%.",
        chunks=[
            {
                "chunk_id": "src.1",
                "document_id": "axis_sid.pdf",
                "text": "Axis Bluechip TER is 0.82%.",
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        ],
    )
    cache.store(q_hall, {"answer": "The TER is 3.50%."}, embedder=_fake_embedder, tenant_id="tenant_alpha")

    res_hall = feedback_service.trigger_feedback_loop(
        feedback_id=f2, session_id=s2, response_id=r2, source="passive", db=isolated_db
    )
    assert res_hall.repair is False
    assert res_hall.lifecycle_status == LifecycleStatus.RESOLVED.value
    assert cache.lookup(q_hall, embedder=_fake_embedder, tenant_id="tenant_alpha") is None
    assert isolated_db.query(RepairProposal).count() == 0


def test_passive_stale_source_triggers_deduplicated_resync_and_outbox_faiss_update(
    isolated_db, monkeypatch, tmp_path
):
    """Stale retrieved sources enqueue ONE deduplicated SOURCE_RESYNC_REQUIRED job that updates FAISS & closes UER."""
    vstore = VectorStore(faiss_dir=str(tmp_path / "faiss_vec"), corpus_version="test_corpus")
    stale_doc = {
        "chunk_id": "chunk_axis_1",
        "document_id": "axis_factsheet_2025.pdf",
        "document_title": "axis_factsheet_2025.pdf",
        "text": "Axis Bluechip Fund expense ratio is 0.82% and benchmark is Nifty 100 TRI.",
        "tenant_id": "tenant_alpha",
        "metadata": {"indexed_at": (datetime.now(timezone.utc) - timedelta(days=20)).isoformat()},
    }
    import asyncio
    old_indexed_at = stale_doc["metadata"]["indexed_at"]
    asyncio.run(vstore.add([stale_doc]))
    expected_total = vstore.count()

    cache = SemanticQueryCache(dim=384)
    monkeypatch.setattr("app.vector.client.get_base_vector_store", lambda: vstore)
    monkeypatch.setattr("app.retrieval.cache.get_semantic_cache", lambda: cache)
    monkeypatch.setattr(feedback_service, "_FEEDBACK_LOOP_AVAILABLE", True)
    monkeypatch.setenv("AMC_VERIFIED_SERVING_MODE", "off")

    def _fake_loop(feedback_id, session_id, response_id, source, config, db, evidence_adapter):
        isolated_db.add(
            UnifiedEvaluationRecord(
                session_id=session_id,
                response_id=response_id,
                entry_route=EntryRoute.AUTOMATIC,
                evidence_snapshot_ref=response_id,
                root_cause="retrieval",
                lifecycle_status=LifecycleStatus.OPEN,
                repair=False,
                repair_target=None,
                deterministic_results=None,
            )
        )
        isolated_db.commit()
        return True

    monkeypatch.setattr(feedback_service, "start_feedback_loop", _fake_loop)

    old_ts = (datetime.now(timezone.utc) - timedelta(days=20)).isoformat()
    q1 = "What is Axis Bluechip TER?"
    s1, r1, f1 = _seed_turn(
        isolated_db,
        query_text=q1,
        response_text="Axis Bluechip TER is 0.82% [1].",
        chunks=[{"chunk_id": "chunk_axis_1", "document_id": "axis_factsheet_2025.pdf", "text": stale_doc["text"], "updated_at": old_ts}],
    )
    cache.store(q1, {"answer": "stale cached answer"}, embedder=_fake_embedder, tenant_id="tenant_alpha")

    res1 = feedback_service.trigger_feedback_loop(
        feedback_id=f1, session_id=s1, response_id=r1, source="passive", db=isolated_db
    )
    assert res1.repair is True
    assert res1.repair_target == "vector"
    assert res1.lifecycle_status == LifecycleStatus.OPEN.value
    assert cache.lookup(q1, embedder=_fake_embedder, tenant_id="tenant_alpha") is None

    # Second passive user hits same stale document -> deduplicated, still only ONE proposal/outbox job!
    s2, r2, f2 = _seed_turn(
        isolated_db,
        query_text="Tell me Axis Bluechip expense ratio",
        response_text="Expense ratio is 0.82% [1].",
        chunks=[{"chunk_id": "chunk_axis_1", "document_id": "axis_factsheet_2025.pdf", "text": stale_doc["text"], "updated_at": old_ts}],
    )
    feedback_service.trigger_feedback_loop(
        feedback_id=f2, session_id=s2, response_id=r2, source="passive", db=isolated_db
    )

    proposals = isolated_db.query(RepairProposal).all()
    outbox_events = isolated_db.query(OutboxEvent).filter(OutboxEvent.event_type == "SOURCE_RESYNC_REQUIRED").all()
    assert len(proposals) == 1
    assert len(outbox_events) == 1
    assert proposals[0].document_ids == ["axis_factsheet_2025.pdf"]

    # Process outbox -> executes real atomic FAISS reindex, probe check, ReindexJob receipt, and closes UER
    outbox_res = asyncio.run(OutboxProcessor(db=isolated_db).process_pending_events(limit=10))
    assert outbox_res["processed"] == 1
    assert outbox_res["failed"] == 0

    isolated_db.refresh(proposals[0])
    isolated_db.refresh(res1)
    assert proposals[0].status == "applied"
    assert res1.lifecycle_status == LifecycleStatus.RESOLVED.value

    jobs = isolated_db.query(ReindexJob).all()
    assert len(jobs) == 1
    assert jobs[0].verified is True
    assert jobs[0].verification_receipt["reindexed_chunks"] == 1
    assert jobs[0].verification_receipt["probe_hits"] >= 1
    assert vstore.count() == len(vstore._payloads) == expected_total
    refreshed_payload = next(
        p for p in vstore._payloads.values() if p.get("chunk_id") == "chunk_axis_1"
    )
    assert refreshed_payload["indexed_at"] > old_indexed_at


def test_circuit_breaker_and_outage_deferral(isolated_db):
    """Circuit breaker halts automated resyncs during outage storms; single outages defer without mutation."""
    breaker = PassiveFailureCircuitBreaker(window_seconds=300.0, outage_threshold=3, burst_threshold=10)
    findings_err = {
        "tier1a_failures": ["Step 7 / Tier 1A Deterministic Rules error: timeout"],
        "tier1a_errors": ["Step 7 / Tier 1A Deterministic Rules error: timeout"],
        "tier1a_staleness_failures": [],
        "tier1a_runtime_failures": [],
        "tier2_failures": [],
        "tier3_failures": [],
        "tier3_warnings": [],
        "adjudication_verdict": "",
        "automated_category": None,
    }
    plan_outage = plan_passive_automatic_remediation(
        response_id="resp_out1", findings=findings_err, db=isolated_db, circuit_breaker=breaker
    )
    assert plan_outage.action == "defer_dependency_outage"
    assert plan_outage.repair is False

    # Trip breaker with 2 more outages (threshold=3)
    breaker.record_outage()
    breaker.record_outage()

    findings_stale = {
        "tier1a_failures": ["Step 7 / Tier 1A Deterministic Rules (C02_SOURCE_CURRENCY) failed: Source is 20 days old"],
        "tier1a_errors": [],
        "tier1a_staleness_failures": ["Step 7 / Tier 1A Deterministic Rules (C02_SOURCE_CURRENCY) failed: Source is 20 days old"],
        "tier1a_runtime_failures": [],
        "tier2_failures": [],
        "tier3_failures": [],
        "tier3_warnings": [],
        "adjudication_verdict": "invalid",
        "automated_category": None,
    }
    plan_tripped = plan_passive_automatic_remediation(
        response_id="resp_stale_burst", findings=findings_stale, db=isolated_db, circuit_breaker=breaker
    )
    assert plan_tripped.action == "defer_circuit_breaker"
    assert plan_tripped.circuit_breaker_tripped is True
    assert plan_tripped.repair is False


def test_evidence_pack_builder_and_passive_followup_self_eval(isolated_db, monkeypatch):
    """evidence_pack builder extracts chunk_ids, docs, graph facts; passive_followup enters self-evaluation."""
    s1, r1, f1 = _seed_turn(
        isolated_db,
        query_text="What is TER of Axis Bluechip?",
        response_text="The TER is 0.82%.",
        chunks=[{"chunk_id": "c_1", "document_id": "axis.pdf", "text": "TER 0.82%."}],
        graph_edges=[{"s": "Axis Bluechip", "rel": "HAS_TER", "o": "0.82%"}],
        feedback_text="ok",
    )
    qe = isolated_db.query(QueryEvidence).filter(QueryEvidence.response_id == r1).first()
    pack = build_evidence_pack_from_query_evidence(qe)
    assert pack["chunk_ids"] == ["c_1"]
    assert pack["document_ids"] == ["axis.pdf"]
    assert len(pack["facts"]) == 1 and pack["facts"][0]["object"] == "0.82%"

    # passive_followup with low-quality/positive text is rejected by FeedbackSelfEvaluator instead of bypassing it
    monkeypatch.setattr(feedback_service, "_FEEDBACK_LOOP_AVAILABLE", True)

    def _fake_followup_loop(feedback_id, session_id, response_id, source, config, db, evidence_adapter):
        isolated_db.add(
            UnifiedEvaluationRecord(
                session_id=session_id,
                response_id=response_id,
                entry_route=EntryRoute.DISSATISFACTION_CONVERTED,
                feedback_ref=feedback_id,
                evidence_snapshot_ref=response_id,
                root_cause="knowledge",
                lifecycle_status=LifecycleStatus.OPEN,
                repair=True,
                repair_target="graph",
                dissatisfaction_evidence_json={"feedback_text": "thanks good answer"},
            )
        )
        isolated_db.commit()
        return True

    monkeypatch.setattr(feedback_service, "start_feedback_loop", _fake_followup_loop)
    with patch("app.services.repair_integration.trigger_repair_on_feedback") as mock_repair:
        res = feedback_service.trigger_feedback_loop(
            feedback_id=f1, session_id=s1, response_id=r1, source="passive_followup", db=isolated_db
        )
    assert res.repair is False
    assert res.lifecycle_status == LifecycleStatus.RESOLVED.value
    mock_repair.assert_not_called()
