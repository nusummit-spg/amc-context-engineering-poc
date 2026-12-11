# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
#
# Author: NuSummit Developers
#
# ===========================================================================
"""Regression tests for passive self-evaluation wiring in app.services.feedback."""

import logging
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.schemas  # noqa: F401  # ensure all ORM tables are registered before create_all
from app.core.database import Base
from app.schemas.chat_sessions_table import ChatSession
from app.schemas.models import EntryRoute, LifecycleStatus, RepairTarget, RootCause, Severity, _now_iso
from app.schemas.query_evidence_table import QueryEvidence
from app.schemas.response_feedback_table import ResponseFeedback
from app.schemas.unified_evaluation_records_table import UnifiedEvaluationRecord
from app.services import feedback as feedback_service


@pytest.fixture
def isolated_db():
    """Isolated per-test in-memory SQLite session with FK enforcement."""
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


def _seed_feedback_and_record(
    db,
    *,
    entry_route: EntryRoute = EntryRoute.AUTOMATIC,
    feedback_text: str | None = None,
    selected_categories: list[str] | None = None,
    repair: bool = True,
    repair_target: RepairTarget | None = RepairTarget.GRAPH,
    dissatisfaction_evidence: dict | None = None,
    deterministic_results: list | None = None,
):
    uid = uuid.uuid4().hex[:8]
    session_id = f"sess_se_{uid}"
    response_id = f"resp_se_{uid}"
    feedback_id = f"fb_se_{uid}"
    now_iso = _now_iso()

    db.add(
        ChatSession(
            session_id=session_id,
            user_id="test_user",
            created_at=now_iso,
            updated_at=now_iso,
        )
    )
    db.flush()

    db.add(
        QueryEvidence(
            response_id=response_id,
            session_id=session_id,
            user_id="test_user",
            query_text="What is the TER of Axis Bluechip Fund?",
            retrieval_mode="contextgraph",
            assembled_context_json={"context": "Test context"},
            synthesis_output_json={"answer": "The TER is 0.79%."},
            created_at=now_iso,
        )
    )
    db.flush()

    fb = ResponseFeedback(
        feedback_id=feedback_id,
        response_id=response_id,
        interaction_id=f"int_se_{uid}",
        session_id=session_id,
        turn_number=1,
        query_text="What is the TER of Axis Bluechip Fund?",
        actor_id="test_user" if feedback_text else None,
        actor_role="Analyst" if feedback_text else None,
        selected_categories=selected_categories or [],
        feedback_text=feedback_text,
        created_at=now_iso,
        updated_at=now_iso,
    )
    db.add(fb)

    uer = UnifiedEvaluationRecord(
        session_id=session_id,
        response_id=response_id,
        entry_route=entry_route,
        feedback_ref=feedback_id if entry_route == EntryRoute.HITL else None,
        evidence_snapshot_ref=response_id,
        root_cause=RootCause.COMPLIANCE if entry_route == EntryRoute.AUTOMATIC else RootCause.KNOWLEDGE,
        severity=Severity.HIGH,
        lifecycle_status=LifecycleStatus.OPEN,
        repair=repair,
        repair_target=repair_target if repair else None,
        dissatisfaction_evidence_json=dissatisfaction_evidence,
        deterministic_results=deterministic_results,
        created_at=now_iso,
        updated_at="2020-01-01T00:00:00+00:00",
    )
    db.add(uer)
    db.commit()

    return session_id, response_id, feedback_id, uer


def test_trigger_feedback_loop_passive_idle_resolves_record(isolated_db, monkeypatch):
    """Idle passive feedback self-evaluates synchronously and marks record resolved."""
    session_id, response_id, feedback_id, _ = _seed_feedback_and_record(
        isolated_db,
        entry_route=EntryRoute.AUTOMATIC,
        feedback_text=None,
        selected_categories=[],
        repair=True,
        repair_target=RepairTarget.GRAPH,
        dissatisfaction_evidence=None,
    )

    monkeypatch.setattr(feedback_service, "_FEEDBACK_LOOP_AVAILABLE", True)
    monkeypatch.setattr(feedback_service, "start_feedback_loop", lambda **kwargs: True)

    with patch(
        "app.services.repair_integration.trigger_repair_on_feedback",
        new=AsyncMock(return_value={"success": True, "patches_created": []}),
    ) as mock_repair:
        result = feedback_service.trigger_feedback_loop(
            feedback_id=feedback_id,
            session_id=session_id,
            response_id=response_id,
            source="passive",
            db=isolated_db,
        )

    assert result is not None
    assert result.repair is False
    assert result.repair_target is None
    assert result.lifecycle_status == LifecycleStatus.RESOLVED.value
    assert result.updated_at != "2020-01-01T00:00:00+00:00"
    mock_repair.assert_not_awaited()


def test_trigger_feedback_loop_passive_dependency_failure_opens_repair(isolated_db, monkeypatch):
    """Passive feedback with a Neo4j outage during self-evaluation opens graph repair."""
    session_id, response_id, feedback_id, _ = _seed_feedback_and_record(
        isolated_db,
        entry_route=EntryRoute.DISSATISFACTION_CONVERTED,
        feedback_text="TER of Axis Bluechip Fund should be 0.82% not 0.79%",
        selected_categories=[],
        repair=False,
        repair_target=None,
        dissatisfaction_evidence={
            "feedback_text": "TER of Axis Bluechip Fund should be 0.82% not 0.79%",
            "correction_claims": [
                {
                    "entity_id": "INF846K01DP5",
                    "entity_name": "Axis Bluechip Fund",
                    "attribute": "TER",
                    "asserted_value": "0.82%",
                    "rejected_value": "0.79%",
                    "confidence": 0.90,
                }
            ],
        },
    )

    monkeypatch.setattr(feedback_service, "_FEEDBACK_LOOP_AVAILABLE", True)
    monkeypatch.setattr(feedback_service, "start_feedback_loop", lambda **kwargs: True)

    mock_neo4j = MagicMock()
    mock_neo4j.run = AsyncMock(side_effect=RuntimeError("neo4j down"))
    mock_vstore = MagicMock()
    mock_vstore.search = AsyncMock(return_value=[{"score": 0.9, "text": "Axis Bluechip Fund TER 0.82%"}])

    with patch("app.validation.ground_truth_validator.get_neo4j_client", return_value=mock_neo4j), patch(
        "app.vector.client.get_vector_store", return_value=mock_vstore
    ), patch(
        "app.services.repair_integration.trigger_repair_on_feedback",
        new=AsyncMock(return_value={"success": True, "patches_created": ["patch_1"]}),
    ) as mock_repair:
        result = feedback_service.trigger_feedback_loop(
            feedback_id=feedback_id,
            session_id=session_id,
            response_id=response_id,
            source="passive",
            db=isolated_db,
        )

    assert result is not None
    assert result.repair is True
    assert result.repair_target == RepairTarget.GRAPH.value
    assert result.lifecycle_status == LifecycleStatus.OPEN.value
    mock_repair.assert_awaited_once()


@pytest.mark.asyncio
async def test_trigger_feedback_loop_passive_inside_running_event_loop(isolated_db, monkeypatch):
    """Sync trigger_feedback_loop succeeds even when called on a thread with an active loop."""
    session_id, response_id, feedback_id, _ = _seed_feedback_and_record(
        isolated_db,
        entry_route=EntryRoute.AUTOMATIC,
        feedback_text=None,
        selected_categories=[],
        repair=True,
        repair_target=RepairTarget.GRAPH,
        dissatisfaction_evidence=None,
    )

    monkeypatch.setattr(feedback_service, "_FEEDBACK_LOOP_AVAILABLE", True)
    monkeypatch.setattr(feedback_service, "start_feedback_loop", lambda **kwargs: True)

    result = feedback_service.trigger_feedback_loop(
        feedback_id=feedback_id,
        session_id=session_id,
        response_id=response_id,
        source="passive",
        db=isolated_db,
    )

    assert result is not None
    assert result.repair is False
    assert result.repair_target is None
    assert result.lifecycle_status == LifecycleStatus.RESOLVED.value


def test_trigger_feedback_loop_active_preserves_repair_on_validated_feedback(isolated_db, monkeypatch):
    """Active user corrections that pass validation must remain repair=True and trigger repair."""
    session_id, response_id, feedback_id, _ = _seed_feedback_and_record(
        isolated_db,
        entry_route=EntryRoute.HITL,
        feedback_text="TER of Axis Bluechip Fund should be 0.82% not 0.79%",
        selected_categories=["F01"],
        repair=True,
        repair_target=RepairTarget.VECTOR,
        dissatisfaction_evidence={
            "feedback_text": "TER of Axis Bluechip Fund should be 0.82% not 0.79%",
            "correction_claims": [
                {
                    "entity_id": "INF846K01DP5",
                    "entity_name": "Axis Bluechip Fund",
                    "attribute": "TER",
                    "asserted_value": "0.82%",
                    "rejected_value": "0.79%",
                    "confidence": 0.96,
                }
            ],
        },
    )

    monkeypatch.setattr(feedback_service, "_FEEDBACK_LOOP_AVAILABLE", True)
    monkeypatch.setattr(feedback_service, "start_feedback_loop", lambda **kwargs: True)

    with patch(
        "app.services.repair_integration.trigger_repair_on_feedback",
        new=AsyncMock(return_value={"success": True, "patches_created": ["patch_active_1"]}),
    ) as mock_repair:
        result = feedback_service.trigger_feedback_loop(
            feedback_id=feedback_id,
            session_id=session_id,
            response_id=response_id,
            source="active",
            db=isolated_db,
        )

    assert result is not None
    assert result.repair is True
    assert result.repair_target == RepairTarget.VECTOR.value
    assert result.lifecycle_status == LifecycleStatus.OPEN.value
    mock_repair.assert_awaited_once()


def test_trigger_feedback_loop_passive_captures_tier1a_failure_reason(isolated_db, monkeypatch, caplog):
    """Passive automatic evaluation logs actual Step 7 Tier 1A failure reason rather than empty_feedback."""
    session_id, response_id, feedback_id, _ = _seed_feedback_and_record(
        isolated_db,
        entry_route=EntryRoute.AUTOMATIC,
        feedback_text=None,
        selected_categories=[],
        repair=True,
        repair_target=RepairTarget.GRAPH,
        dissatisfaction_evidence=None,
        deterministic_results=[
            {
                "rule_id": "C03_NUMERIC_ACCURACY",
                "rule_name": "Numeric Accuracy",
                "verdict": "FAIL",
                "explanation": "Numeric mismatch detected: 5 values deviate from source",
                "evidence": {
                    "mismatches": [
                        {"response_value": 12.5, "source_value": 10.0, "deviation_pct": 0.25}
                    ],
                    "threshold_pct": 0.05,
                },
            }
        ],
    )

    monkeypatch.setattr(feedback_service, "_FEEDBACK_LOOP_AVAILABLE", True)
    monkeypatch.setattr(feedback_service, "start_feedback_loop", lambda **kwargs: True)

    with caplog.at_level(logging.INFO):
        with patch(
            "app.services.repair_integration.trigger_repair_on_feedback",
            new=AsyncMock(return_value={"success": True, "patches_created": []}),
        ) as mock_repair:
            result = feedback_service.trigger_feedback_loop(
                feedback_id=feedback_id,
                session_id=session_id,
                response_id=response_id,
                source="passive",
                db=isolated_db,
            )

    assert result is not None
    assert result.repair is False
    assert result.repair_target is None
    assert result.lifecycle_status == LifecycleStatus.RESOLVED.value
    mock_repair.assert_not_awaited()
    assert "[SELF_EVALUATION]" in caplog.text
    assert f"Self-evaluation for response {response_id}:" in caplog.text
    assert "status=FAILED" in caplog.text
    assert "Step 7 / Tier 1A Deterministic Rules (C03_NUMERIC_ACCURACY)" in caplog.text
    assert "Numeric mismatch detected: 5 values deviate from source" in caplog.text
    assert "empty_feedback" not in caplog.text


def test_trigger_feedback_loop_passive_idle_logs_validated_not_empty_feedback(isolated_db, monkeypatch, caplog):
    """Idle passive automatic turn logs status=VALIDATED without false empty_feedback failure."""
    session_id, response_id, feedback_id, _ = _seed_feedback_and_record(
        isolated_db,
        entry_route=EntryRoute.AUTOMATIC,
        feedback_text=None,
        selected_categories=[],
        repair=False,
        repair_target=None,
        dissatisfaction_evidence=None,
        deterministic_results=None,
    )

    monkeypatch.setattr(feedback_service, "_FEEDBACK_LOOP_AVAILABLE", True)
    monkeypatch.setattr(feedback_service, "start_feedback_loop", lambda **kwargs: True)

    with caplog.at_level(logging.INFO):
        with patch(
            "app.services.repair_integration.trigger_repair_on_feedback",
            new=AsyncMock(return_value={"success": True, "patches_created": []}),
        ) as mock_repair:
            result = feedback_service.trigger_feedback_loop(
                feedback_id=feedback_id,
                session_id=session_id,
                response_id=response_id,
                source="passive",
                db=isolated_db,
            )

    assert result is not None
    assert result.repair is False
    assert result.lifecycle_status == LifecycleStatus.RESOLVED.value
    mock_repair.assert_not_awaited()
    assert "[SELF_EVALUATION]" in caplog.text
    assert f"Self-evaluation for response {response_id}:" in caplog.text
    assert "status=VALIDATED" in caplog.text
    assert "empty_feedback" not in caplog.text

