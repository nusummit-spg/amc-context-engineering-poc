import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch, MagicMock
from app.graph.correction_patch_layer import get_correction_patch_layer, PatchStatus, is_serving_eligible
from app.api.routes.governance import run_governance_batch, GovernanceBatchIn, assess_risk_level
from app.config import Settings
from app.services.repair_integration import RepairEngineIntegration


@pytest.fixture(autouse=True)
def clean_patch_layer():
    patch_layer = get_correction_patch_layer()
    patch_layer.clear_all()
    yield
    patch_layer.clear_all()


def _admin_user():
    return SimpleNamespace(username="admin_reviewer", role="admin", user_id="admin_reviewer", tenant_id="default")


@pytest.mark.asyncio
async def test_risk_level_assessment():
    """Verify that small relative changes with high confidence are LOW risk, but large shifts are HIGH risk."""
    assert assess_risk_level(0.96, "1.20%", "1.22%") == "LOW"
    assert assess_risk_level(0.96, "1.00%", "1.40%") == "HIGH"
    assert assess_risk_level(0.65, "1.20%", "1.22%") == "HIGH"


@pytest.mark.asyncio
async def test_governance_auto_batch_promotes_high_confidence_low_risk():
    """Patches with confidence > 0.95 and LOW risk should be auto-approved and activated."""
    patch_layer = get_correction_patch_layer()
    
    # Create high-confidence (>0.98), low-risk pending patch with validated feedback & reliable audit provenance
    p = patch_layer.add_correction(
        entity_id="HDFC_TOP_100",
        attribute="expense_ratio",
        canonical_value="1.20%",
        corrected_value="1.22%",
        confidence=0.99,
        provenance={
            "feedback_validation_status": "VALIDATED",
            "confidence_audit": {"confidence_reliable": True},
        },
        approved=False
    )
    patch_id = p["patch_id"]

    # Verify pending
    pending = patch_layer.get_all_pending()
    assert any(x.patch_id == patch_id for x in pending)

    # Run auto-approval batch
    result = await run_governance_batch(
        current_user=_admin_user(),
        payload=GovernanceBatchIn(auto_approve_threshold=0.95, max_risk_level="LOW", dry_run=False),
        db=MagicMock()
    )

    assert result["status"] == "completed"
    assert result["approved"] >= 1
    assert patch_id in result["approved_patches"]

    # Verify patch is now approved and serving-eligible
    stored = patch_layer.get_patch_by_id(patch_id)
    assert stored is not None
    assert stored.approved is True
    assert stored.status == PatchStatus.ACTIVE
    assert stored.expires_at is None
    assert is_serving_eligible(stored, tenant="default") is True


@pytest.mark.asyncio
async def test_governance_auto_batch_preserves_lower_confidence():
    """Patches with confidence <= 0.95 must remain pending for human review."""
    patch_layer = get_correction_patch_layer()
    
    p_low = patch_layer.add_correction(
        entity_id="SBI_BLUECHIP",
        attribute="exit_load",
        canonical_value="1.00%",
        corrected_value="0.95%",
        confidence=0.82,
        approved=False
    )
    p_exact_95 = patch_layer.add_correction(
        entity_id="SBI_BLUECHIP",
        attribute="expense_ratio",
        canonical_value="1.00%",
        corrected_value="1.02%",
        confidence=0.95,
        approved=False
    )
    pid_low = p_low["patch_id"]
    pid_exact_95 = p_exact_95["patch_id"]

    result = await run_governance_batch(
        current_user=_admin_user(),
        payload=GovernanceBatchIn(auto_approve_threshold=0.95, max_risk_level="LOW", dry_run=False),
        db=MagicMock()
    )

    assert result["status"] == "completed"
    assert pid_low not in result["approved_patches"]
    assert pid_exact_95 not in result["approved_patches"]
    assert result["needs_review"] >= 2

    assert patch_layer.get_patch_by_id(pid_low).approved is False
    assert patch_layer.get_patch_by_id(pid_exact_95).approved is False


@pytest.mark.asyncio
async def test_governance_auto_batch_preserves_high_risk_even_with_high_confidence():
    """Large financial deltas (>20%) should NOT auto-approve even if confidence is 0.98."""
    patch_layer = get_correction_patch_layer()
    
    p = patch_layer.add_correction(
        entity_id="AXIS_GROWTH",
        attribute="nav",
        canonical_value="50.0",
        corrected_value="85.0",  # 70% jump -> HIGH risk
        confidence=0.98,
        approved=False
    )
    patch_id = p["patch_id"]

    result = await run_governance_batch(
        current_user=_admin_user(),
        payload=GovernanceBatchIn(auto_approve_threshold=0.95, max_risk_level="LOW", dry_run=False),
        db=MagicMock()
    )

    assert patch_id not in result["approved_patches"]
    assert result["needs_review"] >= 1

    stored = patch_layer.get_patch_by_id(patch_id)
    assert stored.approved is False


@pytest.mark.asyncio
async def test_governance_auto_batch_dry_run():
    """Dry run should report eligible patches without mutating their approval status."""
    patch_layer = get_correction_patch_layer()
    
    p = patch_layer.add_correction(
        entity_id="NIPPON_INDIA",
        attribute="aum",
        canonical_value="1000",
        corrected_value="1050",
        confidence=0.99,
        provenance={
            "feedback_validation_status": "VALIDATED",
            "confidence_audit": {"confidence_reliable": True},
        },
        approved=False
    )
    patch_id = p["patch_id"]

    result = await run_governance_batch(
        current_user=_admin_user(),
        payload=GovernanceBatchIn(auto_approve_threshold=0.95, max_risk_level="LOW", dry_run=True),
        db=MagicMock()
    )

    assert result["dry_run"] is True
    assert patch_id in result["approved_patches"]

    # But stored status must NOT have changed
    stored = patch_layer.get_patch_by_id(patch_id)
    assert stored.approved is False


def test_production_config_enforces_95_percent_floor():
    """Settings enforce >= 0.98 threshold when auto-approval is enabled."""
    with pytest.raises(ValueError, match="repair_confidence_threshold"):
        Settings(
            environment="production",
            auth_secret_key="x" * 32,
            groq_api_key="gsk_test_key",
            repair_auto_approve_enabled=True,
            repair_confidence_threshold=0.95,
        )

    prod_ok = Settings(
        environment="production",
        auth_secret_key="x" * 32,
        groq_api_key="gsk_test_key",
        repair_auto_approve_enabled=True,
        repair_confidence_threshold=0.98,
    )
    assert prod_ok.repair_auto_approve_enabled is True
    assert prod_ok.repair_confidence_threshold == 0.98


@pytest.mark.asyncio
async def test_feedback_repair_integration_auto_approves_only_above_95_and_low_risk(monkeypatch):
    """Hands-free auto-approval activates >95% LOW-risk claims and leaves <=95% or HIGH-risk pending."""
    monkeypatch.setenv("AMC_VERIFIED_SERVING_MODE", "off")
    patch_layer = get_correction_patch_layer()
    integration = RepairEngineIntegration(repair_service_url="http://127.0.0.1:9")

    record = SimpleNamespace(
        response_id="resp_auto_01",
        feedback_ref=None,
        repair=True,
        lifecycle_status="open",
        root_cause="knowledge",
        adjudication_confidence=0.99,
        dissatisfaction_evidence_json={
            "feedback_validation_status": "VALIDATED",
            "correction_claims": [
                {
                    "entity_id": "INF846K01DP5",
                    "entity_name": "Axis Bluechip Fund",
                    "attribute": "TER",
                    "rejected_value": "0.79%",
                    "asserted_value": "0.82%",
                    "confidence": 0.99,
                    "confidence_method": "nli_model",
                    "source": "structured_claim",
                },
                {
                    "entity_id": "INF846K01DP5",
                    "entity_name": "Axis Bluechip Fund",
                    "attribute": "exit_load",
                    "rejected_value": "1.00%",
                    "asserted_value": "1.02%",
                    "confidence": 0.95,
                    "source": "structured_claim",
                },
                {
                    "entity_id": "INF846K01DP5",
                    "entity_name": "Axis Bluechip Fund",
                    "attribute": "NAV",
                    "rejected_value": "50.0",
                    "asserted_value": "90.0",
                    "confidence": 0.99,
                    "source": "structured_claim",
                },
            ]
        },
    )

    consistent_cross_ref = AsyncMock(
        return_value={
            "is_consistent": True,
            "canonical_value": "0.79%",
            "alignment_score": 0.96,
            "discrepancy_details": None,
        }
    )
    with patch.object(integration, "_create_patch_via_api", new=AsyncMock(return_value=None)), patch(
        "app.validation.ground_truth_validator.cross_reference_canonical_graph",
        new=consistent_cross_ref,
    ):
        res = await integration.trigger_repair_engine(record, db=None)

    assert len(res["patches_created"]) == 3
    assert res["patches_failed"] == []
    assert res["errors"] == []
    p_ter = patch_layer.get_correction("INF846K01DP5", "TER")
    p_exit = patch_layer.get_correction("INF846K01DP5", "exit_load")
    p_nav = patch_layer.get_correction("INF846K01DP5", "NAV")

    assert p_ter is not None and p_ter.status == PatchStatus.ACTIVE
    assert is_serving_eligible(p_ter, tenant="default") is True
    assert res["auto_approved"] == [p_ter.patch_id]

    assert p_exit is not None and p_exit.status == PatchStatus.PENDING and p_exit.approved is False
    assert p_nav is not None and p_nav.status == PatchStatus.PENDING and p_nav.approved is False


@pytest.mark.asyncio
async def test_feedback_repair_integration_enforce_mode_stops_at_approved(monkeypatch):
    """In AMC_VERIFIED_SERVING_MODE=enforce, auto-approval transitions to APPROVED without faking ACTIVE."""
    monkeypatch.setenv("AMC_VERIFIED_SERVING_MODE", "enforce")
    monkeypatch.delenv("AMC_PUBLICATION_CORPUS_SNAPSHOT", raising=False)
    patch_layer = get_correction_patch_layer()
    integration = RepairEngineIntegration(repair_service_url="http://127.0.0.1:9")

    record = SimpleNamespace(
        response_id="resp_enforce_01",
        feedback_ref=None,
        repair=True,
        lifecycle_status="open",
        root_cause="knowledge",
        adjudication_confidence=0.99,
        dissatisfaction_evidence_json={
            "feedback_validation_status": "VALIDATED",
            "correction_claims": [
                {
                    "entity_id": "INF846K01DP5",
                    "entity_name": "Axis Bluechip Fund",
                    "attribute": "TER",
                    "rejected_value": "0.79%",
                    "asserted_value": "0.82%",
                    "confidence": 0.99,
                    "confidence_method": "nli_model",
                    "source": "structured_claim",
                }
            ]
        },
    )

    consistent_cross_ref = AsyncMock(
        return_value={
            "is_consistent": True,
            "canonical_value": "0.79%",
            "alignment_score": 0.96,
            "discrepancy_details": None,
        }
    )
    with patch.object(integration, "_create_patch_via_api", new=AsyncMock(return_value=None)), patch(
        "app.validation.ground_truth_validator.cross_reference_canonical_graph",
        new=consistent_cross_ref,
    ):
        res = await integration.trigger_repair_engine(record, db=None)

    assert res["patches_failed"] == []
    assert res["errors"] == []
    p_ter = patch_layer.get_correction("INF846K01DP5", "TER")
    assert p_ter is not None
    assert p_ter.status == PatchStatus.APPROVED
    assert p_ter.approved is True
    assert is_serving_eligible(p_ter, tenant="default") is False
    assert res.get("auto_approved") == [p_ter.patch_id]
    assert not res.get("auto_activated")


@pytest.mark.asyncio
async def test_feedback_repair_integration_skips_synthetic_triage_claims(monkeypatch):
    """Fallback synthetic triage claims must never be auto-approved even at high confidence."""
    monkeypatch.setenv("AMC_VERIFIED_SERVING_MODE", "off")
    patch_layer = get_correction_patch_layer()
    integration = RepairEngineIntegration(repair_service_url="http://127.0.0.1:9")

    record = SimpleNamespace(
        response_id="resp_synth_01",
        feedback_ref=None,
        repair=True,
        lifecycle_status="open",
        root_cause="compliance",
        adjudication_confidence=0.99,
        dissatisfaction_evidence_json={"feedback_text": "Wrong disclaimer text"},
    )

    with patch.object(integration, "_create_patch_via_api", new=AsyncMock(return_value=None)):
        res = await integration.trigger_repair_engine(record, db=None)

    assert len(res["patches_created"]) == 1
    assert res["patches_failed"] == []
    assert res["errors"] == []
    assert not res.get("auto_approved")
    stored = patch_layer.get_patch_by_id(res["patches_created"][0])
    assert stored is not None and stored.status == PatchStatus.PENDING and stored.approved is False


@pytest.mark.asyncio
async def test_governance_scheduler_auto_approves_only_above_98_and_safe():
    """GovernanceBatchScheduler auto-approves a >0.98 safe proposal whose linked patch passed independent validation,
    and keeps <=0.98 or unsafe-Cypher proposals pending (Phase 1 safeguards: no unvalidated auto-approval)."""
    from app.services.governance_scheduler import GovernanceBatchScheduler

    # Every proposal gets a linked, approved, independently validated patch, so each one is kept pending only by its
    # own reason (confidence not above 0.98, or unsafe Cypher), never by missing validation.
    patch_layer = get_correction_patch_layer()
    for ref in ("resp_ok", "resp_eq", "resp_unsafe"):
        created = patch_layer.add_correction(
            entity_id="INF846K01DP5",
            attribute=f"ter_{ref}",
            canonical_value="0.80",
            corrected_value="0.82",
            confidence=0.99,
            provenance={
                "response_id": ref,
                "proposer_username": "analyst",
                "feedback_validated_by": "validator",
                "feedback_validation_status": "VALIDATED",
                "confidence_audit": {"confidence_reliable": True},
            },
        )
        await patch_layer.transition_patch(created["patch_id"], PatchStatus.APPROVED, actor="reviewer")

    p_ok = SimpleNamespace(
        proposal_id="prop_ok",
        unified_record_ref="resp_ok",
        proposal_type="graph",
        confidence=0.99,
        corrected_value="0.82",
        mutation_cypher="MATCH (e:Entity {id: 'INF846K01DP5'}) SET e.ter = '0.82' RETURN e",
        status="pending",
        regression_score=None,
        reviewed_at=None,
        reviewed_by=None,
    )
    p_eq = SimpleNamespace(
        proposal_id="prop_eq",
        unified_record_ref="resp_eq",
        proposal_type="graph",
        confidence=0.98,
        corrected_value="0.82",
        mutation_cypher="MATCH (e:Entity {id: 'INF846K01DP5'}) SET e.ter = '0.82' RETURN e",
        status="pending",
        regression_score=None,
        reviewed_at=None,
        reviewed_by=None,
    )
    p_unsafe = SimpleNamespace(
        proposal_id="prop_unsafe",
        unified_record_ref="resp_unsafe",
        proposal_type="graph",
        confidence=0.99,
        corrected_value="0.82",
        mutation_cypher="MATCH (e:Entity) DETACH DELETE e",
        status="pending",
        regression_score=None,
        reviewed_at=None,
        reviewed_by=None,
    )

    mock_db = MagicMock()
    mock_query = mock_db.query.return_value
    mock_query.filter.return_value.order_by.return_value.all.return_value = [p_unsafe, p_ok, p_eq]

    with patch("app.services.governance_scheduler.SessionLocal", return_value=mock_db):
        res = await GovernanceBatchScheduler(confidence_threshold=0.75).run_weekly_batch()

    assert res["auto_approved"] == 1
    assert res["auto_approved_ids"] == ["prop_ok"]
    assert res["manual_review"] == 2
    assert p_ok.status == "approved"
    assert p_ok.reviewed_by == "auto_governance_batch"
    assert p_eq.status == "pending"
    assert p_unsafe.status == "pending"


def _install_recording_repair_client(monkeypatch, repair_app, base_url: str = "http://repair-sync-test"):
    """Route httpx.AsyncClient calls directly to the in-memory amc_repair ASGI app."""
    import httpx

    real_async_client = httpx.AsyncClient
    calls = []

    class _RecordingTransport(httpx.ASGITransport):
        async def handle_async_request(self, request):
            response = await super().handle_async_request(request)
            calls.append((request.method, str(request.url), response.status_code))
            return response

    transport = _RecordingTransport(app=repair_app)

    def _client_factory(*args, **kwargs):
        kwargs.setdefault("transport", transport)
        kwargs.setdefault("base_url", base_url)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _client_factory)
    return calls


@pytest.mark.asyncio
async def test_pre_registered_local_patch_syncs_and_auto_approves_without_404(monkeypatch):
    """Reused local patches from feedback submission must sync to repair microservice without 404."""
    from amc_repair import MemoryCacheAdapter, MemoryGraphAdapter, RepairConfig, RepairEngine
    import amc_repair.server as repair_server
    from amc_repair.schemas import PatchStatus as MsPatchStatus
    from app.services.repair_service_auth import build_repair_service_headers
    import httpx

    monkeypatch.setenv("AMC_VERIFIED_SERVING_MODE", "off")
    isolated_engine = RepairEngine(
        config=RepairConfig(auto_approve_enabled=True, auto_approve_confidence=0.98),
        cache_adapter=MemoryCacheAdapter(),
        graph_adapter=MemoryGraphAdapter(),
    )
    monkeypatch.setattr(repair_server, "_repair_engine", isolated_engine)
    calls = _install_recording_repair_client(monkeypatch, repair_server.app)

    patch_layer = get_correction_patch_layer()
    pre = patch_layer.add_correction(
        entity_id="INF846K01DP5",
        attribute="TER",
        canonical_value="0.79%",
        corrected_value="0.82%",
        confidence=0.99,
        provenance={
            "feedback_id": "fb_sync_01",
            "response_id": "resp_sync_01",
            "actor_id": "analyst",
            "proposer_username": "analyst",
            "proposer_id": "analyst",
            "entity_name": "Axis Bluechip Fund",
            "source": "User Feedback Submission",
        },
        approved=False,
    )
    local_patch_id = pre["patch_id"]

    record = SimpleNamespace(
        response_id="resp_sync_01",
        feedback_ref="fb_sync_01",
        repair=True,
        lifecycle_status="open",
        root_cause="knowledge",
        adjudication_confidence=0.99,
        dissatisfaction_evidence_json={
            "feedback_validation_status": "VALIDATED",
            "correction_claims": [
                {
                    "entity_id": "INF846K01DP5",
                    "entity_name": "Axis Bluechip Fund",
                    "attribute": "TER",
                    "rejected_value": "0.79%",
                    "asserted_value": "0.82%",
                    "confidence": 0.99,
                    "confidence_method": "nli_model",
                    "source": "structured_claim",
                }
            ]
        },
    )

    integration = RepairEngineIntegration(repair_service_url="http://repair-sync-test")
    consistent_cross_ref = AsyncMock(
        return_value={
            "is_consistent": True,
            "canonical_value": "0.79%",
            "alignment_score": 0.96,
            "discrepancy_details": None,
        }
    )
    with patch(
        "app.validation.ground_truth_validator.cross_reference_canonical_graph",
        new=consistent_cross_ref,
    ):
        res = await integration.trigger_repair_engine(record, db=None)

    assert res["patches_created"] == [local_patch_id]
    assert res["patches_failed"] == []
    assert res["errors"] == []
    assert res["auto_approved"] == [local_patch_id]
    assert res["auto_activated"] == [local_patch_id]

    # Zero 404s across create, approve, and promote microservice calls
    assert calls
    assert all(status != 404 for _, _, status in calls)
    assert any(method == "POST" and url.endswith(f"/api/patches/{local_patch_id}/approve") and status == 200 for method, url, status in calls)
    assert any(method == "POST" and url.endswith(f"/api/governance/promote/{local_patch_id}") and status == 200 for method, url, status in calls)

    ms_stored = await isolated_engine.patch_layer.get_patch(local_patch_id)
    assert ms_stored is not None
    assert ms_stored.approved is True
    assert ms_stored.status == MsPatchStatus.ACTIVE

    # Idempotent re-POST with same patch_id must not downgrade ACTIVE -> PENDING
    async with httpx.AsyncClient() as client:
        dup_res = await client.post(
            "http://repair-sync-test/api/patches",
            json={
                "patch_id": local_patch_id,
                "entity_id": "INF846K01DP5",
                "attribute": "TER",
                "canonical_value": "0.79%",
                "corrected_value": "0.82%",
                "confidence": 0.98,
                "provenance": {"proposer_username": "analyst"},
                "approved": False,
            },
            headers=build_repair_service_headers(["patch_read", "patch_create"]),
        )
    assert dup_res.status_code == 200
    assert dup_res.json()["status"] == "exists"
    ms_after_dup = await isolated_engine.patch_layer.get_patch(local_patch_id)
    assert ms_after_dup is not None and ms_after_dup.status == MsPatchStatus.ACTIVE


@pytest.mark.asyncio
async def test_apply_auto_approval_recovers_from_microservice_404_and_re_registers(monkeypatch):
    """If microservice lost a patch (404 on /approve), auto-approval re-registers it and retries cleanly."""
    from amc_repair import MemoryCacheAdapter, MemoryGraphAdapter, RepairConfig, RepairEngine
    import amc_repair.server as repair_server
    from amc_repair.schemas import PatchStatus as MsPatchStatus
    from app.api.routes.governance import apply_auto_approval_to_patch

    monkeypatch.setenv("AMC_VERIFIED_SERVING_MODE", "off")
    isolated_engine = RepairEngine(
        config=RepairConfig(auto_approve_enabled=True, auto_approve_confidence=0.98),
        cache_adapter=MemoryCacheAdapter(),
        graph_adapter=MemoryGraphAdapter(),
    )
    monkeypatch.setattr(repair_server, "_repair_engine", isolated_engine)
    calls = _install_recording_repair_client(monkeypatch, repair_server.app)

    patch_layer = get_correction_patch_layer()
    p = patch_layer.add_correction(
        entity_id="INF846K01DP5",
        attribute="exit_load",
        canonical_value="1.00%",
        corrected_value="1.02%",
        confidence=0.97,
        provenance={
            "_ms_synced": True,  # Simulate stale flag after microservice restart
            "proposer_username": "analyst",
            "proposer_id": "analyst",
            "feedback_validation_status": "VALIDATED",
        },
        approved=False,
    )
    pid = p["patch_id"]
    stored = patch_layer.get_patch_by_id(pid)

    outcome = await apply_auto_approval_to_patch(
        patch_layer,
        stored,
        actor="hands_free_auto_repair",
        repair_service_url="http://repair-sync-test",
    )

    assert outcome["approved"] is True
    assert outcome["activated"] is True
    assert any(method == "POST" and url.endswith(f"/api/patches/{pid}/approve") and status == 404 for method, url, status in calls)
    assert any(method == "POST" and url.endswith("/api/patches") and status == 200 for method, url, status in calls)
    assert any(method == "POST" and url.endswith(f"/api/patches/{pid}/approve") and status == 200 for method, url, status in calls)
    assert any(method == "POST" and url.endswith(f"/api/governance/promote/{pid}") and status == 200 for method, url, status in calls)

    ms_stored = await isolated_engine.patch_layer.get_patch(pid)
    assert ms_stored is not None
    assert ms_stored.approved is True
    assert ms_stored.approved_by == "hands_free_auto_repair"
    assert ms_stored.status == MsPatchStatus.ACTIVE


@pytest.mark.asyncio
async def test_tcs_query_matches_scheme_patch_and_rewrites_nbsp_percent_stream(monkeypatch):
    """End-to-end TCS regression: alias/core-token/query lookup + Postgres merge + \\u202f% guardrail."""
    from types import SimpleNamespace as _NS
    from app.graph.correction_patch_layer import CorrectionPatchLayer
    from app.models.query import QueryIntent, QueryType
    from app.retrieval.orchestrator import RetrievalOrchestrator

    monkeypatch.setenv("AMC_VERIFIED_SERVING_MODE", "off")
    query = "What were Tata Consultancy Services (TCS) FY2024 revenue, net profit (PAT), and operating margin?"

    patch_layer = get_correction_patch_layer()
    added = patch_layer.add_correction(
        entity_id="Tata Consultancy Scheme",
        attribute="RETURN",
        canonical_value="18.4",
        corrected_value="19.0",
        confidence=1.0,
        provenance={
            "entity_name": "Tata Consultancy Scheme",
            "query_text": query,
            "proposer_username": "analyst",
        },
        approved=False,
    )
    pid = added["patch_id"]
    receipt = {"receipt_id": "rcpt_tcs_test", "status": "VERIFIED", "mode": "hands_free_auto_approval"}
    await patch_layer.transition_patch(pid, PatchStatus.APPROVED, actor="hands_free_auto_repair")
    await patch_layer.stage_patch(pid, receipt=receipt)
    await patch_layer.verify_patch(pid, receipt=receipt)
    await patch_layer.activate_patch(pid, receipt=receipt)

    # Positive matches across entity surface variations & negative safety against unrelated schemes
    assert [p.patch_id for p in patch_layer.get_patches_for_entity("Tata Consultancy Services (TCS)")] == [pid]
    assert patch_layer.get_patches_for_entity("Tata Digital India Fund") == []

    # Verify UTI AMC Fund <-> UTI Asset Management Company matching & safety against UTI Nifty 50
    uti = patch_layer.add_correction("UTI AMC Fund", "RETURN", "4.85", "5.1", 1.0, provenance={"entity_name": "UTI AMC Fund"})
    assert [p.patch_id for p in patch_layer.get_patches_for_entity("UTI Asset Management Company")] == [uti["patch_id"]]
    assert patch_layer.get_patches_for_entity("UTI Nifty 50 Index Fund") == []

    # Simulate AWS container where HTTP repair microservice returns [] (restart/cache miss), so durable layer serves
    from app.models.query import AssembledContext, SourceAttribution

    class _StubIntent:
        async def classify(self, q):
            return QueryIntent(
                query_type=QueryType.ENTITY_LOOKUP,
                entities_mentioned=["Tata Consultancy Services (TCS)"],
                taxonomy_paths=[],
                requires_graph=False,
                requires_vector=True,
            )

    class _StubResolver:
        def resolve_surface_form(self, s):
            return _NS(entity=None)

    class _StubTraversal:
        async def traverse(self, *args, **kwargs):
            return ([], [], [])

    class _StubVector:
        async def search(self, *args, **kwargs):
            return [
                {
                    "chunk_id": "CHK_TCS_1",
                    "document_id": "TCS_Equity_Research_Report.docx",
                    "document_title": "TCS_Equity_Research_Report",
                    "text": "FY2024 REVENUE Rs.240,893 Cr | NET PROFIT (PAT) Rs.46,099 Cr | OPERATING MARGIN 18.4%",
                    "score": 0.96,
                    "taxonomy_paths": [],
                }
            ]

    class _StubAssembler:
        def assemble(self, *args, **kwargs):
            chunks = kwargs.get("chunks") or (getattr(args[0], "chunks", None) if args else None) or []
            ctx_text = "[1] " + ("\n".join(c.text for c in chunks) if chunks else "OPERATING MARGIN 18.4%")
            src = SourceAttribution(
                source_index=1,
                document_id="TCS_Equity_Research_Report.docx",
                document_title="TCS_Equity_Research_Report",
                chunk_id="CHK_TCS_1",
                snippet="FY2024 REVENUE Rs.240,893 Cr | NET PROFIT (PAT) Rs.46,099 Cr | OPERATING MARGIN 18.4%",
                verbatim_text="FY2024 REVENUE Rs.240,893 Cr | NET PROFIT (PAT) Rs.46,099 Cr | OPERATING MARGIN 18.4%",
                score=0.96,
            )
            return AssembledContext(
                context_text=ctx_text,
                token_count=40,
                token_budget=12000,
                sources=[src],
                quality_score=0.96,
                passed_quality_gate=True,
            )

    seen_prompts = []

    class _StubLLM:
        async def complete_stream(self, prompt, system=None):
            seen_prompts.append(prompt)
            # Simulate GPT-OSS outputting narrow no-break space \u202f before % and still quoting 18.4\u202f%
            yield "| Metric | FY2024 Value |\n|---|---|\n| Revenue | ₹240,893 crore |\n| Operating Margin | **18.4\u202f%** | [1]"

    orch = RetrievalOrchestrator(
        intent_classifier=_StubIntent(),
        resolver=_StubResolver(),
        traversal=_StubTraversal(),
        vector_store=_StubVector(),
        assembler=_StubAssembler(),
        synthesizer=_NS(_llm=_StubLLM()),
    )
    orch._repair_client = MagicMock()
    orch._repair_client.get_patches_for_entities = AsyncMock(return_value=[])
    orch._repair_circuit_breaker = None

    events = [ev async for ev in orch.answer_stream(query, enable_hyde=False, track_metrics=False)]
    complete_ev = next(ev for ev in events if ev["type"] == "complete")
    streamed_text = "".join(ev["text"] for ev in events if ev["type"] == "answer_chunk")

    assert seen_prompts and "[CORRECTION PATCH APPLIED: RETURN = 19.0" in seen_prompts[0]
    assert "replaces previous value 18.4" in seen_prompts[0]
    assert complete_ev["trace"]["patches_applied"] == 1
    assert "19.0" in streamed_text
    assert "18.4" not in streamed_text


def test_aws_redis_settings_fields_accepted():
    """Settings preserves AWS ElastiCache Redis fields instead of dropping them as extra env vars."""
    s = Settings(
        redis_host="amc.redis.cache.amazonaws.com",
        redis_port=6380,
        redis_ssl=True,
        redis_url="rediss://amc.redis.cache.amazonaws.com:6380/0",
    )
    assert s.redis_host == "amc.redis.cache.amazonaws.com"
    assert s.redis_port == 6380
    assert s.redis_ssl is True
    assert s.redis_url == "rediss://amc.redis.cache.amazonaws.com:6380/0"
