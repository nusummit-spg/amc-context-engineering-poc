"""A promoted correction patch must keep serving after a restart and in every worker.

Regression for: feedback -> second-reviewer approval -> promote -> the next query is repaired, but the same query
asked later returns the original wrong answer while the issue stays RESOLVED and the patch stays "active" in the
records. Cause: the serving copy of a patch lived only in process memory (Redis absent), so a restart, a --reload or
another worker lost it; and promotion cleared the answer cache only in the process that handled the request.
"""
import asyncio

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import Base
from app import schemas  # noqa: F401  (registers every table, including correction_patches)
from app.graph.correction_patch_layer import CorrectionPatchLayer, PatchStatus, is_serving_eligible

RECEIPT = {"receipt_id": "rcpt_test", "status": "VERIFIED", "mode": "governance_local_promotion"}


@pytest.fixture()
def session_factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'patches.db'}")
    Base.metadata.create_all(engine)
    yield sessionmaker(bind=engine, expire_on_commit=False)
    engine.dispose()


def _layer(session_factory):
    """A fresh layer = a fresh process / worker: nothing in memory, no Redis."""
    return CorrectionPatchLayer(redis_client=None, session_factory=session_factory)


def _promote(layer, patch_id):
    async def run():
        await layer.transition_patch(patch_id, PatchStatus.APPROVED, actor="reviewer_b")
        await layer.stage_patch(patch_id, receipt=RECEIPT)
        await layer.verify_patch(patch_id, receipt=RECEIPT)
        await layer.activate_patch(patch_id, receipt=RECEIPT)
    asyncio.run(run())


def _create(layer):
    res = layer.add_correction(
        entity_id="Axis Bluechip Fund", attribute="TER", canonical_value="0.79%", corrected_value="0.52%",
        confidence=0.95, provenance={"entity_name": "Axis Bluechip Fund", "source": "user_feedback"},
    )
    return res["patch_id"]


def _serving(layer, entity="Axis Bluechip Fund"):
    return [p for p in layer.get_patches_for_entity(entity) if is_serving_eligible(p, tenant="default")]


def test_active_patch_still_serves_after_restart(session_factory):
    first = _layer(session_factory)
    pid = _create(first)
    _promote(first, pid)
    assert [p.patch_id for p in _serving(first)] == [pid]

    after_restart = _layer(session_factory)
    served = _serving(after_restart)
    assert [p.patch_id for p in served] == [pid]
    assert served[0].corrected_value == "0.52%"
    assert served[0].status == PatchStatus.ACTIVE
    assert served[0].publication_receipt == RECEIPT
    assert "[CORRECTION - TER]" in after_restart.apply_patches_to_context(["Axis Bluechip Fund"], "ctx")


def test_a_running_worker_sees_a_promotion_made_by_another_worker(session_factory):
    worker_a, worker_b = _layer(session_factory), _layer(session_factory)
    pid = _create(worker_a)
    assert _serving(worker_b) == []                      # pending: not served anywhere
    _promote(worker_a, pid)
    assert [p.patch_id for p in _serving(worker_b)] == [pid]


def test_rollback_in_one_worker_stops_serving_everywhere(session_factory):
    worker_a, worker_b = _layer(session_factory), _layer(session_factory)
    pid = _create(worker_a)
    _promote(worker_a, pid)
    assert _serving(worker_b)
    asyncio.run(worker_a.rollback_patch(pid, actor="admin"))
    assert _serving(worker_b) == []
    assert _serving(_layer(session_factory)) == []


def test_pending_patch_is_durable_but_never_served(session_factory):
    pid = _create(_layer(session_factory))
    fresh = _layer(session_factory)
    assert fresh.get_patch_by_id(pid) is not None
    assert _serving(fresh) == []


def test_clear_all_and_delete_remove_the_durable_copy(session_factory):
    layer = _layer(session_factory)
    pid = _create(layer)
    assert layer.delete_patch(pid)
    assert _layer(session_factory).get_patch_by_id(pid) is None
    _create(layer)
    layer.clear_all()
    assert _layer(session_factory).get_all_patches() == []


def test_patch_generation_changes_whenever_a_patch_changes(session_factory):
    worker_a, worker_b = _layer(session_factory), _layer(session_factory)
    g0 = worker_b.patch_generation()
    pid = _create(worker_a)
    g1 = worker_b.patch_generation()
    _promote(worker_a, pid)
    g2 = worker_b.patch_generation()
    assert len({g0, g1, g2}) == 3


def test_cached_answer_from_before_a_promotion_is_not_served_by_another_worker(session_factory, monkeypatch):
    """Worker B cached the wrong answer; worker A promotes (and clears only its own cache): B must miss."""
    from app.retrieval import cache as cache_mod
    from app.graph import correction_patch_layer as cpl

    worker_a, worker_b = _layer(session_factory), _layer(session_factory)
    monkeypatch.setattr(cpl, "_global_patch_layer", worker_b)       # worker B's view of the patch store
    b_cache = cache_mod.SemanticQueryCache()
    q = "What is the TER of Axis Bluechip Fund?"
    version_before = cpl.serving_cache_version("corpus_v1")
    b_cache.store(q, {"answer": "The TER is 0.79%.", "query": q}, corpus_version=version_before, user_id="u1")
    assert b_cache.lookup(q, corpus_version=version_before, user_id="u1")

    _promote(worker_a, _create(worker_a))
    version_after = cpl.serving_cache_version("corpus_v1")
    assert version_after != version_before
    assert version_after.startswith("corpus_v1")
    assert b_cache.lookup(q, corpus_version=version_after, user_id="u1") is None


def test_corpus_invalidation_still_removes_stamped_cache_entries():
    from app.retrieval.cache import SemanticQueryCache
    c = SemanticQueryCache()
    c.store("q1", {"answer": "a1", "query": "q1"}, corpus_version="corpus_v1|patches:3:2026-12-01T00:00:00")
    c.store("q2", {"answer": "a2", "query": "q2"}, corpus_version="corpus_v2|patches:3:2026-12-01T00:00:00")
    c.invalidate(corpus_version="corpus_v1")
    assert [e["query"] for e in c._cache_data] == ["q2"]


def test_verified_mode_keeps_the_plain_corpus_version(monkeypatch):
    from app.graph.correction_patch_layer import serving_cache_version
    monkeypatch.setenv("AMC_VERIFIED_SERVING_MODE", "enforce")
    assert serving_cache_version("corpus_v1") == "corpus_v1"
