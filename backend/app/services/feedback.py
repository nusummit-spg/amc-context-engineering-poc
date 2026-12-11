# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
# 
# Author: NuSummit Developers
#
# ===========================================================================

"""
feedback.py
===========
Service layer connecting AMC feedback submissions to the human-feedback-loop module.
"""

from __future__ import annotations

import logging
from typing import Optional
from sqlalchemy.orm import Session

# from feedback_loop import FeedbackLoopConfig, start_feedback_loop
# from app.adapters.feedback_adapters import AMCDatabaseAdapter, AMCEvidenceAdapter
# from app.core.database import SessionLocal
# from app.schemas.unified_evaluation_records_table import UnifiedEvaluationRecord
# from app.services.repair_service import process_unified_record_for_repair_sync
# from app.core.logging import (
#     log_step_info,
#     log_step_warning,
#     log_step_error,
#     log_step_debug,
# )

# logger = logging.getLogger("app.services.feedback")

# _config = FeedbackLoopConfig()
# _db_adapter = AMCDatabaseAdapter(session_factory=SessionLocal)
# _evidence_adapter = AMCEvidenceAdapter(session_factory=SessionLocal)
import asyncio
import concurrent.futures
import os
from datetime import datetime, timezone
from app.core.database import SessionLocal
from app.schemas.models import LifecycleStatus
from app.schemas.unified_evaluation_records_table import UnifiedEvaluationRecord
from app.services.repair_service import process_unified_record_for_repair_sync
from app.core.logging import (
    log_step_info,
    log_step_warning,
    log_step_error,
    log_step_debug,
)

logger = logging.getLogger("app.services.feedback")

# W22-05 FIX: Guard optional feedback_loop package so app startup never
# crashes when the external evaluator is absent.
# See remediation/wave2_2/07_FEEDBACK_DECISION.md for the decision record.
_FEEDBACK_LOOP_AVAILABLE = False
_config = None
_db_adapter = None
_evidence_adapter = None

try:
    from feedback_loop import FeedbackLoopConfig, start_feedback_loop  # type: ignore[import]
    from app.adapters.feedback_adapters import AMCDatabaseAdapter, AMCEvidenceAdapter
    _config = FeedbackLoopConfig()
    _db_adapter = AMCDatabaseAdapter(session_factory=SessionLocal)
    _evidence_adapter = AMCEvidenceAdapter(session_factory=SessionLocal)
    _FEEDBACK_LOOP_AVAILABLE = True
    logger.info("feedback_loop package loaded; evaluation pipeline active")
except ImportError as _fb_import_err:
    logger.warning(
        "feedback_loop package not available (%s). "
        "Evaluation endpoints will return 503. "
        "Set FEEDBACK_LOOP_REQUIRED=true to treat absence as a startup failure.",
        _fb_import_err,
    )
    if os.environ.get("FEEDBACK_LOOP_REQUIRED", "").lower() in ("1", "true", "yes"):
        raise RuntimeError(
            "FEEDBACK_LOOP_REQUIRED is set but the feedback_loop package is not "
            "installed. Install it or unset FEEDBACK_LOOP_REQUIRED."
        ) from _fb_import_err

def _run_coro_sync(coro):
    """Execute a coroutine synchronously, even if an event loop is already running."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _ensure_tiered_evaluation_for_new_record(
    local_db: Session,
    record: UnifiedEvaluationRecord,
    response_id: str,
) -> None:
    """Ensure Step 7 tiered evaluation runs unconditionally for newly built records."""
    if getattr(record, "deterministic_results", None) and isinstance(record.deterministic_results, list):
        # Check if an earlier minimal Step 7 pass missed C02/F06 because evidence_pack lacked metadata
        c02_inconclusive = any(
            isinstance(r, dict) and r.get("rule_id") == "C02_SOURCE_CURRENCY" and r.get("verdict") == "INCONCLUSIVE"
            for r in record.deterministic_results
        )
        if not c02_inconclusive:
            return
    try:
        from app.evaluation.evaluation_router import EvaluationRouter
        from app.evaluation.evidence_pack import build_evidence_pack_from_query_evidence
        from app.schemas.query_evidence_table import QueryEvidence

        qe = local_db.query(QueryEvidence).filter(QueryEvidence.response_id == response_id).first()
        if not qe:
            return
        evidence_pack = build_evidence_pack_from_query_evidence(qe)
        if getattr(record, "deterministic_results", None) and (
            "source_age_days" not in evidence_pack and not evidence_pack.get("chunk_ids")
        ):
            return
        router = EvaluationRouter()
        eval_out = _run_coro_sync(
            router.evaluate_async(response_id=response_id, evidence_pack=evidence_pack)
        )
        if not isinstance(eval_out, dict):
            return
        record.deterministic_results = eval_out.get("rule_results")
        record.gnn_plausibility_score = eval_out.get("gnn_plausibility_score")
        record.semantic_results = eval_out.get("nli_result")
        record.llm_evaluation = eval_out.get("critic_result")
        entry_route_str = str(
            record.entry_route.value if hasattr(record.entry_route, "value") else (record.entry_route or "")
        ).lower()
        # Map response verdict only on passive automatic turns so human feedback adjudication
        # is never conflated with an invalid LLM response verdict.
        if entry_route_str == "automatic" and not getattr(record, "adjudication_verdict", None):
            verdict_map = {
                "PASS": "valid",
                "FAIL": "invalid",
                "WARN": "partially_valid",
                "NEEDS_HUMAN_REVIEW": "insufficient_evidence",
            }
            raw_v = str(eval_out.get("verdict") or "").upper().strip()
            if raw_v in verdict_map:
                record.adjudication_verdict = verdict_map[raw_v]
                if eval_out.get("confidence") is not None:
                    record.adjudication_confidence = float(eval_out["confidence"])
        record.updated_at = datetime.now(timezone.utc).isoformat()
        local_db.commit()
        local_db.refresh(record)
    except Exception as eval_exc:
        logger.debug("Unconditional Step 7 evaluation notice for %s: %s", response_id, eval_exc)


def trigger_feedback_loop(
    feedback_id: str,
    session_id: str,
    response_id: str,
    source: str = "active",
    db: Optional[Session] = None,
    process_repair: bool = True,
) -> Optional[UnifiedEvaluationRecord]:
    """
    Executes the human-feedback-loop pipeline (Steps 1–4) for a feedback record.

    Uses AMC's AMCDatabaseAdapter and AMCEvidenceAdapter to read from
    response_feedback and query_evidence, and write the adjudicated
    result to unified_evaluation_records.
    
    Args:
        feedback_id: Primary key of the feedback record
        session_id: User session ID
        response_id: Response being evaluated
        source: 'active' or 'passive' feedback source
        db: Optional database session
        process_repair: Whether to automatically process repairs (default: True)
    
    Returns:
        UnifiedEvaluationRecord if created, else None
    """
    log_step_info(
        logger,
        "FEEDBACK_LOOP_START",
        "Step 1: Starting feedback loop for response %s (source=%s, feedback_id=%s)",
        response_id,
        source,
        feedback_id,
    )
    # W22-05: return None immediately if the evaluator package is absent
    if not _FEEDBACK_LOOP_AVAILABLE:
        log_step_warning(
            logger,
            "FEEDBACK_LOOP_UNAVAILABLE",
            "feedback_loop package not installed; skipping evaluation for response %s",
            response_id,
        )
        return None

    try:
        # Verify QueryEvidence exists and record whether UnifiedEvaluationRecord already existed
        had_existing_uer = False
        check_db = db or SessionLocal()
        try:
            from app.schemas.query_evidence_table import QueryEvidence
            has_evidence = (
                check_db.query(QueryEvidence)
                .filter(QueryEvidence.response_id == response_id)
                .first()
            )
            if not has_evidence:
                log_step_info(logger, "FEEDBACK_LOOP_SKIP", "Skipping feedback loop: Query evidence not found for response %s", response_id)
                return None
            had_existing_uer = (
                check_db.query(UnifiedEvaluationRecord.response_id)
                .filter(UnifiedEvaluationRecord.response_id == response_id)
                .first()
                is not None
            )
        finally:
            if db is None:
                check_db.close()

        log_step_info(logger, "FEEDBACK_LOOP_EXEC", "Step 2: Running 4-tier evaluation pipeline (Enrichment -> Routing -> Adjudication -> Diagnosis)...")
        success = start_feedback_loop(
            feedback_id=feedback_id,
            session_id=session_id,
            response_id=response_id,
            source=source,
            config=_config,
            db=_db_adapter,
            evidence_adapter=_evidence_adapter,
        )
        log_step_info(logger, "FEEDBACK_LOOP_COMPLETE", "Step 3: Feedback evaluation pipeline finished (success=%s)", success)

        # Retrieve the generated UnifiedEvaluationRecord
        local_db = db or SessionLocal()
        try:
            record = (
                local_db.query(UnifiedEvaluationRecord)
                .filter(UnifiedEvaluationRecord.response_id == response_id)
                .first()
            )
            
            if not record:
                log_step_warning(logger, "NO_UNIFIED_RECORD", "No UnifiedEvaluationRecord created for response_id=%s", response_id)
                return None
            
            log_step_info(
                logger,
                "UNIFIED_RECORD_CREATED",
                "Step 4: Created Unified Evaluation Record: route=%s, root_cause=%s, severity=%s, repair_needed=%s",
                record.entry_route, record.root_cause, record.severity, record.repair
            )

            # Ensure ResponseFeedback reverse reference is set to prevent repetitive retries
            try:
                from app.schemas.response_feedback_table import ResponseFeedback
                fb = local_db.query(ResponseFeedback).filter(
                    (ResponseFeedback.feedback_id == feedback_id) |
                    (ResponseFeedback.response_id == response_id)
                ).first()
                if fb and not fb.unified_record_ref:
                    fb.unified_record_ref = record.response_id
                    rc_val = record.root_cause.value if hasattr(record.root_cause, "value") else str(record.root_cause)
                    fb.root_cause = rc_val
                    local_db.commit()
            except Exception as fb_sync_err:
                logger.debug("ResponseFeedback reverse reference sync notice: %s", fb_sync_err)

            if not had_existing_uer:
                _ensure_tiered_evaluation_for_new_record(local_db, record, response_id)

            remediation_plan: Optional[Dict[str, Any]] = None
            remediation_action: Optional[str] = None

            # Run self-evaluation on passive and passive_followup paths
            if source in ("passive", "passive_followup"):
                from app.validation.remediation_planner import apply_runtime_cache_eviction
                from app.validation.self_evaluator import FeedbackSelfEvaluator

                evaluator = FeedbackSelfEvaluator()
                eval_result = _run_coro_sync(
                    evaluator.evaluate_and_update_repair(record, db=local_db)
                )

                # Update the record with self-evaluation decision
                record.repair = eval_result.repair
                record.repair_target = eval_result.repair_target
                record.lifecycle_status = (
                    LifecycleStatus.OPEN.value
                    if eval_result.repair
                    else LifecycleStatus.RESOLVED.value
                )
                record.updated_at = datetime.now(timezone.utc).isoformat()
                local_db.commit()
                local_db.refresh(record)

                remediation_plan = (eval_result.validation_result or {}).get("remediation_plan")
                if isinstance(remediation_plan, dict):
                    remediation_action = remediation_plan.get("action")
                    apply_runtime_cache_eviction(response_id, remediation_plan, db=local_db)

                log_step_info(
                    logger,
                    "SELF_EVALUATION_COMPLETE",
                    "Self-evaluation for response %s: repair=%s, target=%s, status=%s, reason=%s",
                    response_id,
                    eval_result.repair,
                    eval_result.repair_target,
                    eval_result.feedback_validation_status,
                    eval_result.decision_reason,
                )
            
            # Guard against idle/satisfied passive timer expirations or positive feedback generating bogus repairs
            should_run_repair = bool(process_repair and record.repair)
            if should_run_repair:
                try:
                    from app.schemas.response_feedback_table import ResponseFeedback as _RF
                    fb_check = local_db.query(_RF).filter(_RF.feedback_id == feedback_id).first()
                    if fb_check:
                        raw_cats = fb_check.selected_categories or []
                        has_cats = bool(raw_cats) if isinstance(raw_cats, list) else str(raw_cats).strip() not in ("", "[]", "null")
                        fb_txt = (fb_check.feedback_text or "").strip()
                        if source == "passive" and not has_cats and not fb_txt and remediation_action != "canonical_source_resync":
                            logger.info(
                                "Skipping repair trigger for passive timer expiration %s (no human feedback or categories)",
                                feedback_id,
                            )
                            should_run_repair = False
                        elif not has_cats and fb_txt:
                            from app.api.routes.feedback import _is_positive_feedback_text
                            if _is_positive_feedback_text(fb_txt):
                                logger.info("Skipping repair trigger for positive feedback %s", feedback_id)
                                should_run_repair = False
                except Exception as chk_exc:
                    logger.debug("Repair trigger pre-check notice: %s", chk_exc)

            # NEW: If repair is flagged, trigger repair engine microservice
            if should_run_repair:
                log_step_info(
                    logger,
                    "REPAIR_FLAGGED",
                    "Step 5: Repair required for response %s: target=%s, root_cause=%s",
                    response_id, record.repair_target, record.root_cause
                )
                try:
                    # Import here to avoid circular imports
                    from app.services.repair_integration import trigger_repair_on_feedback
                    
                    # Run async repair trigger safely
                    try:
                        loop = asyncio.get_running_loop()
                    except RuntimeError:
                        loop = None

                    repair_kwargs = (
                        {"remediation_plan": remediation_plan}
                        if remediation_action == "canonical_source_resync"
                        else {}
                    )
                    if loop and loop.is_running():
                        # Schedule on existing loop with a dedicated managed SessionLocal
                        from app.core.async_utils import create_task_with_logging

                        async def _run_repair_with_db():
                            bg_db = SessionLocal()
                            try:
                                return await trigger_repair_on_feedback(record, db=bg_db, **repair_kwargs)
                            finally:
                                bg_db.close()

                        create_task_with_logging(
                            _run_repair_with_db(),
                            task_name=f"trigger_repair_{response_id}",
                            custom_logger=logger,
                        )
                        log_step_info(
                            logger,
                            "REPAIR_INTEGRATION_SCHEDULED",
                            "Step 6: Scheduled background repair engine task for response %s",
                            response_id,
                        )
                    else:
                        repair_result = asyncio.run(trigger_repair_on_feedback(record, db=local_db, **repair_kwargs))
                        log_step_info(
                            logger,
                            "REPAIR_INTEGRATION_RESULT",
                            "Step 6b: Repair engine completed: success=%s, %d patches created",
                            repair_result.get("success"),
                            len(repair_result.get("patches_created", []))
                        )
                        if repair_result.get("patches_created"):
                            log_step_info(
                                logger,
                                "PATCHES_CREATED",
                                "Step 6c: Patches created via repair engine: %s",
                                repair_result["patches_created"]
                            )
                
                except Exception as repair_exc:
                    log_step_error(
                        logger,
                        "REPAIR_INTEGRATION_ERROR",
                        "Repair engine error: %s",
                        repair_exc,
                    )
            
            return record
        finally:
            if db is None:
                local_db.close()

    except Exception as exc:
        log_step_error(
            logger,
            "FEEDBACK_LOOP_FAILED",
            "Feedback loop failed for feedback_id=%s: %s",
            feedback_id,
            exc,
        )
        raise