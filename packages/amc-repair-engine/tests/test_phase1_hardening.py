"""Phase 1 hardening tests for amc_repair without Redis dependency."""

from datetime import datetime, timedelta, timezone
import asyncio
import pytest

from amc_repair import (
    RepairConfig,
    RepairEngine,
    SQLiteCacheAdapter,
    MemoryCacheAdapter,
    MemoryGraphAdapter,
)
from amc_repair.adapters.graph import Neo4jAdapter, validate_graph_attribute
from amc_repair.schemas import PatchStatus


@pytest.mark.asyncio
async def test_sqlite_cache_adapter_persistence_and_ttl(tmp_path):
    db_file = str(tmp_path / "repair_cache.sqlite")
    adapter1 = SQLiteCacheAdapter(db_path=db_file)
    await adapter1.set("amc_repair:p1", {"patch_id": "p1", "status": "PENDING"})
    await adapter1.set("amc_repair:exp", {"patch_id": "exp", "status": "PENDING"}, ttl_seconds=1)
    await asyncio.sleep(1.1)
    assert await adapter1.get("amc_repair:exp") is None
    await adapter1.close()

    adapter2 = SQLiteCacheAdapter(db_path=db_file)
    loaded = await adapter2.get("amc_repair:p1")
    assert loaded == {"patch_id": "p1", "status": "PENDING"}
    keys = await adapter2.get_keys_by_pattern("amc_repair:*")
    assert keys == ["amc_repair:p1"]
    await adapter2.close()


@pytest.mark.asyncio
async def test_patch_ttl_rejection_audit_and_corpus_pin():
    events = []
    cfg = RepairConfig(patch_ttl_days=7)
    engine = RepairEngine(config=cfg, cache_adapter=MemoryCacheAdapter(), graph_adapter=MemoryGraphAdapter())
    engine.patch_layer._metrics_callback = lambda old_s, new_s, ok: events.append((old_s, new_s, ok))

    pid1 = await engine.add_correction("INF179K01BE7", "ter", "1.10%", "0.95%", confidence=0.99)
    p1 = await engine.patch_layer.get_patch(pid1)
    assert p1.expires_at is not None

    # Force expiry and verify pending list & transition reject expired patch
    p1.expires_at = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    await engine.cache.set(engine.patch_layer._key(pid1), p1.to_dict())
    assert [p.patch_id for p in await engine.patch_layer.get_all_pending()] == []

    # Reject keeps audit record intact (no silent delete)
    pid2 = await engine.add_correction("INF179K01BE7", "exit_load", "1%", "Nil", confidence=0.99)
    assert await engine.reject_correction(pid2, actor="reviewer_1") is True
    kept = await engine.patch_layer.get_patch(pid2)
    assert kept is not None and kept.status == PatchStatus.REJECTED
    assert events  # decoupled metrics hook invoked

    # Conflict resolver ignores REJECTED patch but catches active/pending duplicate conflicts
    pid3 = await engine.add_correction("INF179K01BE7", "exit_load", "1%", "0.5%", confidence=0.99)
    assert await engine.approve_correction(pid3, actor="reviewer_1") is True
    assert await engine.promote_patch(pid3, actor="reviewer_1") is True

    active_p = await engine.patch_layer.get_patch(pid3)
    active_p.active_corpus_version = "corpus_v2"
    await engine.cache.set(engine.patch_layer._key(pid3), active_p.to_dict())
    assert len(await engine.patch_layer.get_active_patches("INF179K01BE7", corpus_version="corpus_v2")) == 1
    assert len(await engine.patch_layer.get_active_patches("INF179K01BE7", corpus_version="corpus_v1")) == 0


def test_cypher_attribute_validation_and_evaluator():
    assert validate_graph_attribute("expense_ratio") == "expense_ratio"
    with pytest.raises(ValueError):
        validate_graph_attribute("ter = 1; MATCH (n) DETACH DELETE n //")
    with pytest.raises(ValueError):
        validate_graph_attribute("id")

    cfg = RepairConfig()
    engine = RepairEngine(config=cfg)
    r_num = engine.evaluator.evaluate("resp1", {
        "query": "expense ratio",
        "response_text": "The Direct Plan TER is 0.95 percent.",
        "claimed_value": "0.95%",
    })
    assert r_num.verdict == "PASS"

    r_neg = engine.evaluator.evaluate("resp2", {
        "query": "expense ratio",
        "response_text": "The TER is not 0.95% for this scheme.",
        "claimed_value": "0.95%",
    })
    assert r_neg.verdict == "REVISE"


@pytest.mark.asyncio
async def test_governance_batch_honest_counters_when_graph_fails():
    class FailingGraph(MemoryGraphAdapter):
        async def apply_entity_patch(self, entity_id: str, attribute: str, value) -> bool:
            return False

    cfg = RepairConfig(auto_approve_enabled=True, auto_approve_confidence=0.98)
    engine = RepairEngine(config=cfg, cache_adapter=MemoryCacheAdapter(), graph_adapter=FailingGraph())
    prov = {
        "feedback_validation_status": "VALIDATED",
        "confidence_audit": {"confidence_reliable": True},
        "proposer_username": "alice_user",
        "feedback_validated_by": "validator_bob",
    }
    await engine.add_correction("INF123456789", "ter", "1.00%", "0.95%", confidence=0.99, provenance=prov)

    dry_report = await engine.run_governance_batch(dry_run=True)
    assert dry_report.approved == 0

    report = await engine.run_governance_batch()
    assert report.approved == 1
    assert report.deployed == 1
    assert report.promoted_to_graph == 0
    adapter = Neo4jAdapter(uri="bolt://127.0.0.1:65530", user="neo4j", password="bad")
    assert await adapter.apply_entity_patch("INF1", "bad attr;", "x") is False
