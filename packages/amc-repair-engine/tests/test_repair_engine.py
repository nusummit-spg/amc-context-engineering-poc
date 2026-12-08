"""
Unit tests for amc-repair-engine package.
"""
import pytest
from amc_repair import RepairEngine, RepairConfig, MemoryCacheAdapter, MemoryGraphAdapter
from amc_repair.schemas import PatchStatus

@pytest.mark.asyncio
async def test_patch_lifecycle_and_context_healing():
    """Test patch lifecycle and context healing.
    """
    config = RepairConfig()
    cache = MemoryCacheAdapter()
    graph = MemoryGraphAdapter()
    engine = RepairEngine(config=config, cache_adapter=cache, graph_adapter=graph)

    # 1. Create provisional patch
    patch = await engine.patch_layer.create_patch(
        entity_id="INF846K01DP5",
        attribute="TER",
        corrected_value="0.82",
        original_value="0.79",
        confidence=0.98,
        source="feedback",
        auto_approve=False
    )
    assert patch.approved is False
    assert patch.attribute == "TER"

    # Verify pending
    pending = await engine.patch_layer.get_all_pending()
    assert len(pending) == 1

    # 2. Run governance batch (REP-01: no auto-approval; flagged for human review)
    report = await engine.governance.run_batch(dry_run=False)
    assert report.approved == 0
    assert report.needs_review == 1
    assert report.promoted_to_graph == 0

    # 2b. Explicit human approval & publication lifecycle transitions
    assert await engine.patch_layer.approve_patch(patch.patch_id, actor="reviewer_1") is True
    assert await engine.patch_layer.transition_patch(patch.patch_id, PatchStatus.STAGED, actor="deploy_svc") is True
    receipt = {"receipt_id": "rcpt_test_1", "status": "VERIFIED"}
    assert await engine.patch_layer.transition_patch(patch.patch_id, PatchStatus.VERIFIED, receipt=receipt) is True
    assert await engine.patch_layer.transition_patch(patch.patch_id, PatchStatus.ACTIVE, receipt=receipt) is True
    await graph.apply_entity_patch("INF846K01DP5", "TER", "0.82")

    # Verify graph updated
    updated_ter = await graph.get_entity_property("INF846K01DP5", "TER")
    assert updated_ter == "0.82"

    # 3. Verify context injection
    raw_context = "Axis Bluechip Fund has TER 0.79%."
    healed = await engine.patch_layer.apply_patches_to_context(["INF846K01DP5"], raw_context)
    assert "0.82" in healed
    assert "[CORRECTION PATCH APPLIED" in healed

    await engine.close()

@pytest.mark.asyncio
async def test_tiered_evaluator():
    """Test tiered evaluator.
    """
    config = RepairConfig()
    engine = RepairEngine(config=config)

    res_fail = engine.evaluator.evaluate(
        response_id="r1",
        evidence_pack={"response_text": "TER is 0.79%", "claimed_value": "0.82"}
    )
    assert res_fail.verdict == "REVISE"

    res_pass = engine.evaluator.evaluate(
        response_id="r2",
        evidence_pack={"response_text": "TER is 0.82%", "claimed_value": "0.82"}
    )
    assert res_pass.verdict == "PASS"

    await engine.close()


@pytest.mark.asyncio
async def test_governance_batch_auto_approve_enabled_strict_threshold_and_low_risk():
    """When auto_approve_enabled=True, only confidence > 0.98, LOW risk, validated & audited patches activate."""
    config = RepairConfig(auto_approve_enabled=True, auto_approve_confidence=0.98)
    cache = MemoryCacheAdapter()
    graph = MemoryGraphAdapter()
    engine = RepairEngine(config=config, cache_adapter=cache, graph_adapter=graph)

    valid_prov = {
        "proposer_username": "reviewer_a",
        "feedback_validation_status": "VALIDATED",
        "confidence_audit": {"confidence_reliable": True},
    }
    p_ok = await engine.patch_layer.create_patch(
        entity_id="INF846K01DP5",
        attribute="TER",
        corrected_value="0.82",
        original_value="0.79",
        confidence=0.99,
        provenance=valid_prov,
    )
    p_boundary = await engine.patch_layer.create_patch(
        entity_id="INF846K01DP5",
        attribute="EXIT_LOAD",
        corrected_value="1.02",
        original_value="1.00",
        confidence=0.98,
        provenance=valid_prov,
    )
    p_high_risk = await engine.patch_layer.create_patch(
        entity_id="INF846K01DP5",
        attribute="NAV",
        corrected_value="90.0",
        original_value="50.0",
        confidence=0.99,
        provenance=valid_prov,
    )
    p_unvalidated = await engine.patch_layer.create_patch(
        entity_id="INF846K01DP5",
        attribute="AUM",
        corrected_value="100.5",
        original_value="100.0",
        confidence=0.99,
        provenance={"proposer_username": "reviewer_a", "feedback_validation_status": "PENDING_VALIDATION"},
    )

    report = await engine.governance.run_batch(dry_run=False)
    assert report.approved == 1
    assert report.promoted_to_graph == 1
    assert report.needs_review == 3

    stored_ok = await engine.patch_layer.get_patch(p_ok.patch_id)
    stored_boundary = await engine.patch_layer.get_patch(p_boundary.patch_id)
    stored_high = await engine.patch_layer.get_patch(p_high_risk.patch_id)
    stored_unval = await engine.patch_layer.get_patch(p_unvalidated.patch_id)
    assert stored_ok is not None and stored_ok.status == PatchStatus.ACTIVE and stored_ok.can_serve()
    assert stored_boundary is not None and stored_boundary.status == PatchStatus.PENDING
    assert stored_high is not None and stored_high.status == PatchStatus.PENDING
    assert stored_unval is not None and stored_unval.status == PatchStatus.PENDING

    await engine.close()
