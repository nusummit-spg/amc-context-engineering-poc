# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
# 
# Author: NuSummit Developers
#
# ===========================================================================

"""
repair_integration.py
=====================
Integrates repair engine microservice with feedback loop and query context.

End-to-end flow:
  1. User submits feedback with corrections
  2. Feedback loop processes and creates UnifiedEvaluationRecord
  3. If repair=true, extract corrections and call repair engine
  4. Repair engine creates patches (persisted in layer)
  5. Next query: patches injected into context
  6. LLM synthesis uses corrected values
  7. User receives corrected response
"""

import asyncio
from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Dict, List, Optional
import uuid

import httpx
from app.config import get_settings
from app.schemas.unified_evaluation_records_table import UnifiedEvaluationRecord
from sqlalchemy.orm import Session
from app.core.logging import (
    log_step_info,
    log_step_warning,
    log_step_error,
    log_step_debug,
)

logger = logging.getLogger("app.services.repair_integration")


class RepairEngineIntegration:
    """
    Bridge between feedback loop and repair engine microservice.
    
    Handles:
    - Extraction of corrections from unified evaluation records
    - HTTP communication with repair engine
    - Patch injection into query context
    - Governance batch triggering
    """
    
    def __init__(self, repair_service_url: Optional[str] = None):
        """Initialize with repair engine URL.

        Args:
            repair_service_url (Optional[str]): The repair service url.
        """
        self.repair_service_url = repair_service_url or get_settings().repair_service_url or "http://localhost:8002"
        self.timeout = float(get_settings().service_timeout or 30.0)
    
    async def trigger_repair_engine(
        self,
        record: UnifiedEvaluationRecord,
        db: Optional[Session] = None,
        validation_result: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Trigger repair engine to create patches from unified evaluation record.
        
        Args:
            record: UnifiedEvaluationRecord with corrections
            db: Database session (optional)
        
        Returns:
            Dict with created patch IDs and status
        """
        if not self.repair_service_url:
            logger.debug("Repair service URL not configured, skipping repair engine trigger")
            return {"success": False, "reason": "repair_service_url_not_configured"}
        
        # Check if record has already been processed and resolved to prevent duplicate patches
        from app.schemas.models import LifecycleStatus
        status_val = record.lifecycle_status.value if hasattr(record.lifecycle_status, "value") else str(record.lifecycle_status or "").lower()
        if status_val == "resolved" and db:
            from app.schemas.repair_proposals import RepairProposal
            existing_prop = db.query(RepairProposal).filter(RepairProposal.unified_record_ref == record.response_id).first()
            if existing_prop:
                log_step_info(logger, "REPAIR_ALREADY_RESOLVED", "Skipping repair: Record %s is already resolved (proposal=%s)", record.response_id, existing_prop.proposal_id)
                return {
                    "success": True,
                    "response_id": record.response_id,
                    "patches_created": [],
                    "patches_failed": [],
                    "errors": [],
                    "proposal_id": existing_prop.proposal_id,
                    "already_processed": True,
                }
        
        evidence = record.dissatisfaction_evidence_json or {}
        raw_claims = evidence.get("correction_claims", []) if isinstance(evidence, dict) else []

        if validation_result is not None:
            if not validation_result.get("is_valid"):
                base_validation_status: Optional[str] = "FAILED"
            elif validation_result.get("requires_human_review"):
                base_validation_status = "REQUIRES_HUMAN_REVIEW"
            else:
                base_validation_status = "VALIDATED"
        elif isinstance(evidence, dict) and evidence.get("feedback_validation_status"):
            base_validation_status = evidence.get("feedback_validation_status")
        else:
            base_validation_status = None

        valid_claims = []
        for c in raw_claims:
            if isinstance(c, dict) and (c.get("attribute") or c.get("asserted_value") or c.get("entity_id")):
                valid_claims.append(c)

        if not valid_claims:
            # Fallback claim synthesis when repair is flagged by root_cause/adjudication
            synth_entity = None
            synth_attr = record.root_cause or "compliance"
            synth_val = None

            fb_notes = evidence.get("feedback_text") if isinstance(evidence, dict) else None
            fb_cats = []

            if db:
                try:
                    from app.schemas.response_feedback_table import ResponseFeedback
                    fb_row = db.query(ResponseFeedback).filter(ResponseFeedback.response_id == record.response_id).first()
                    if fb_row:
                        fb_notes = fb_notes or fb_row.feedback_text
                        fb_cats = fb_row.selected_categories or []
                except Exception as fb_err:
                    log_step_warning(logger, "REPAIR_SYNTHESIS", "Could not read the feedback row used to build the correction claim: %s", fb_err)

                try:
                    from app.schemas.query_evidence_table import QueryEvidence
                    q_ev = db.query(QueryEvidence).filter(QueryEvidence.response_id == record.response_id).first()
                    if q_ev:
                        if q_ev.query_text:
                            try:
                                from app.feedback import get_ner_pipeline, get_fund_name_matcher
                                resolved = get_fund_name_matcher().resolve(q_ev.query_text)
                                if resolved and not resolved.get("ambiguous"):
                                    synth_entity = resolved.get("fund_name") or resolved.get("isin")
                                if not synth_entity:
                                    extracted_q = get_ner_pipeline()._extract_entities(q_ev.query_text)
                                    if extracted_q:
                                        synth_entity = extracted_q[0]
                            except Exception as ner_exc:
                                log_step_debug(logger, "REPAIR_SYNTHESIS", "NER entity fallback failed: %s", ner_exc)
                        if not synth_entity and q_ev.assembled_context_json:
                            ctx = q_ev.assembled_context_json
                            if isinstance(ctx, dict):
                                sources = ctx.get("sources") or ctx.get("chunks") or []
                                if sources and isinstance(sources, list) and isinstance(sources[0], dict):
                                    cand_doc = sources[0].get("entity_id") or sources[0].get("document_title") or sources[0].get("document_id")
                                    if cand_doc and not str(cand_doc).startswith("mutual_fund_data_chunk_"):
                                        synth_entity = cand_doc
                        if not synth_entity and q_ev.query_text:
                            synth_entity = "Thematic Fund" if "thematic" in q_ev.query_text.lower() else "AMC Scheme"
                except Exception as q_err:
                    log_step_warning(logger, "REPAIR_SYNTHESIS", "Could not read the query evidence used to build the correction claim: %s", q_err)

            if not (fb_notes and str(fb_notes).strip()):
                logger.info(
                    "Skipping synthetic correction patch for response %s: no correction feedback text provided",
                    record.response_id,
                )
                return {
                    "success": True,
                    "response_id": record.response_id,
                    "patches_created": [],
                    "patches_failed": [],
                    "errors": [],
                    "skipped": "no_correction_text",
                }

            if fb_cats:
                synth_attr = f"{record.root_cause or 'compliance'}_{fb_cats[0]}"

            synth_entity = synth_entity or (record.root_cause.capitalize() if record.root_cause else "Compliance Entity")
            synth_val = fb_notes

            valid_claims = [{
                "entity_id": synth_entity,
                "entity_name": synth_entity,
                "attribute": synth_attr,
                "asserted_value": synth_val,
                "rejected_value": "canonical",
                "source": "unified_repair_synthesizer"
            }]

        correction_claims = valid_claims

        log_step_info(
            logger,
            "REPAIR_TRIGGER",
            "Step 1: Processing %d correction claim(s) for response %s",
            len(correction_claims),
            record.response_id
        )
        
        result = {
            "success": True,
            "response_id": record.response_id,
            "patches_created": [],
            "patches_failed": [],
            "errors": []
        }
        
        from app.api.routes.governance import apply_auto_approval_to_patch, is_auto_approve_eligible

        # Resolve original feedback provenance (feedback_id, actor_id, query_text, tenant_id)
        fb_id = record.feedback_ref
        fb_actor_id = None
        fb_query_text = None
        fb_tenant_id = None
        if db:
            try:
                from app.schemas.response_feedback_table import ResponseFeedback
                fb_row = None
                if fb_id:
                    fb_row = db.query(ResponseFeedback).filter(ResponseFeedback.feedback_id == fb_id).first()
                if not fb_row:
                    fb_row = db.query(ResponseFeedback).filter(ResponseFeedback.response_id == record.response_id).first()
                if fb_row:
                    fb_id = fb_row.feedback_id
                    fb_actor_id = fb_row.actor_id
                    fb_query_text = fb_row.query_text
            except Exception as fb_lookup_err:
                log_step_warning(logger, "REPAIR_PROVENANCE", "Could not read feedback provenance (feedback_id/actor/query) for the patch: %s", fb_lookup_err)

            try:
                from app.schemas.query_evidence_table import QueryEvidence
                qe_row = db.query(QueryEvidence).filter(QueryEvidence.response_id == record.response_id).first()
                if qe_row:
                    fb_query_text = fb_query_text or qe_row.query_text
                    fb_tenant_id = getattr(qe_row, "tenant_id", None)
                    fb_actor_id = fb_actor_id or getattr(qe_row, "user_id", None)
            except Exception as qe_lookup_err:
                log_step_warning(logger, "REPAIR_PROVENANCE", "Could not read query-evidence provenance (tenant/user) for the patch: %s", qe_lookup_err)

        settings = get_settings()
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            for idx, claim in enumerate(correction_claims, 1):
                try:
                    raw_claim_conf = claim.get("confidence")
                    raw_adj_conf = getattr(record, "adjudication_confidence", None)
                    if raw_claim_conf is not None:
                        conf = float(raw_claim_conf)
                    elif raw_adj_conf is not None:
                        conf = float(raw_adj_conf)
                    else:
                        conf = 0.0
                    canonical_val = claim.get("rejected_value") or "canonical"
                    corrected_val = claim.get("asserted_value") or claim.get("rejected_value") or "repair_flagged"

                    # Deduplication: check if patch layer already has an active patch for this entity/attribute
                    from app.graph.correction_patch_layer import get_correction_patch_layer, CorrectionPatch
                    p_layer = get_correction_patch_layer()
                    entity_str = str(claim.get("entity_id") or claim.get("entity_name") or "unknown_entity")
                    entity_name_str = str(claim.get("entity_name") or entity_str)
                    attr_str = str(claim.get("attribute") or "general")
                    claim["entity_id"] = entity_str
                    claim["entity_name"] = entity_name_str

                    # Phase 1.3: Cross-reference proposed correction against canonical Neo4j graph
                    from app.validation.ground_truth_validator import cross_reference_canonical_graph

                    cross_ref_result = await cross_reference_canonical_graph(
                        entity_id=entity_str,
                        attribute=attr_str,
                        proposed_value=corrected_val,
                        db=db,
                    )
                    claim["alignment_score"] = cross_ref_result["alignment_score"]
                    claim["ground_truth_cross_ref"] = cross_ref_result
                    gt_requires_review = False
                    if not cross_ref_result["is_consistent"]:
                        logger.warning(
                            "GROUND_TRUTH_MISMATCH: entity=%s, attr=%s, alignment=%.2f",
                            entity_str,
                            attr_str,
                            cross_ref_result["alignment_score"],
                        )
                        gt_requires_review = True
                        claim["requires_human_review"] = True
                        claim["review_reason"] = cross_ref_result["discrepancy_details"]
                        conf = min(conf, 0.85)

                    # Phase 3: Confidence score audit trail (fail closed on error)
                    if getattr(settings, "confidence_audit_enabled", True):
                        from app.validation.metrics import get_validation_metrics
                        audit_metrics = get_validation_metrics()
                        cap = float(getattr(settings, "confidence_unreliable_cap", 0.85))
                        try:
                            from app.validation.confidence_auditor import audit_confidence_score
                            audit = audit_confidence_score(conf, claim, record)
                            claim["confidence_audit"] = audit
                            logger.info(
                                "CONFIDENCE_AUDIT: response_id=%s confidence=%.3f source=%s reliable=%s reasons=%s",
                                record.response_id,
                                conf,
                                audit["confidence_source"],
                                audit["confidence_reliable"],
                                ",".join(audit["reasons"]) or "-",
                            )
                            audit_metrics.record_confidence_audit(
                                reliable=bool(audit["confidence_reliable"]),
                                reasons=audit.get("reasons") or [],
                            )
                            if not audit["confidence_reliable"]:
                                claim["requires_human_review"] = True
                                conf = min(conf, cap)
                        except Exception as audit_exc:
                            logger.error(
                                "CONFIDENCE_AUDIT_ERROR: response_id=%s error=%s",
                                record.response_id,
                                audit_exc,
                            )
                            from datetime import timezone as _tz
                            claim["confidence_audit"] = {
                                "confidence": conf,
                                "confidence_source": "error",
                                "contributing_factors": [],
                                "confidence_reliable": False,
                                "requires_human_review": True,
                                "reasons": ["audit_error"],
                                "audited_at": datetime.now(_tz.utc).isoformat(),
                            }
                            claim["requires_human_review"] = True
                            conf = min(conf, cap)
                            audit_metrics.record_confidence_audit(
                                reliable=False,
                                reasons=["audit_error"],
                            )

                    claim["confidence"] = conf

                    if gt_requires_review or base_validation_status == "REQUIRES_HUMAN_REVIEW":
                        claim_validation_status: Optional[str] = "REQUIRES_HUMAN_REVIEW"
                    elif base_validation_status == "FAILED":
                        claim_validation_status = "FAILED"
                    else:
                        claim_validation_status = base_validation_status

                    entity_aliases = [entity_str, entity_name_str]
                    for alias_list in (claim.get("entity_aliases"), claim.get("entity_candidates")):
                        if isinstance(alias_list, list):
                            entity_aliases.extend(str(a) for a in alias_list if a)
                    if fb_query_text:
                        try:
                            from app.feedback import get_ner_pipeline
                            entity_aliases.extend(get_ner_pipeline()._extract_entities(fb_query_text))
                        except Exception as ner_exc:
                            log_step_debug(logger, "REPAIR_ENTITY_ALIASES", "NER alias extraction failed: %s", ner_exc)
                    try:
                        from app.api.routes.feedback import _filter_clean_entity_aliases
                        dedup_aliases = _filter_clean_entity_aliases(entity_aliases, entity_str, entity_name_str)
                    except Exception:
                        dedup_aliases = list(dict.fromkeys(a.strip() for a in entity_aliases if a and str(a).strip()))

                    provenance_payload = {
                        "source": "unified_feedback_loop",
                        "response_id": record.response_id,
                        "feedback_id": fb_id or "manual",
                        "actor_id": fb_actor_id or "system",
                        "proposer_username": fb_actor_id or "system",
                        "proposer_id": fb_actor_id or "system",
                        "entity_name": entity_name_str,
                        "entity_aliases": dedup_aliases,
                        "query_text": fb_query_text,
                        "extraction_method": claim.get("source", "unknown"),
                        "tenant_id": fb_tenant_id or "default",
                        "ground_truth_cross_ref": cross_ref_result,
                    }
                    if claim_validation_status is not None:
                        provenance_payload["feedback_validation_status"] = claim_validation_status
                    if validation_result and validation_result.get("validation_details") is not None:
                        provenance_payload["validation_details"] = validation_result["validation_details"]
                    if claim.get("confidence_audit") is not None:
                        provenance_payload["confidence_audit"] = claim["confidence_audit"]
                    if claim.get("requires_human_review"):
                        provenance_payload["requires_human_review"] = True
                        if claim.get("review_reason") is not None:
                            provenance_payload["review_reason"] = claim.get("review_reason")

                    existing_p = p_layer.get_correction(entity_str, attr_str)
                    if not existing_p:
                        existing_p = next(
                            (
                                p for p in p_layer.get_all_patches()
                                if not getattr(p, "approved", False)
                                and isinstance(getattr(p, "provenance", None), dict)
                                and p.provenance.get("response_id") == record.response_id
                                and (p.attribute or "").lower() == attr_str.lower()
                            ),
                            None,
                        )
                    if existing_p and (existing_p.corrected_value == corrected_val or (existing_p.provenance and existing_p.provenance.get("response_id") == record.response_id)):
                        # Refresh provenance/confidence if the pre-registered patch had provisional values
                        if existing_p.provenance is None:
                            existing_p.provenance = {}
                        for pk, pv in provenance_payload.items():
                            if pk == "entity_aliases" and pv:
                                prev_aliases = existing_p.provenance.get("entity_aliases") or []
                                existing_p.provenance["entity_aliases"] = list(dict.fromkeys([*prev_aliases, *pv]))
                            elif pk in (
                                "feedback_validation_status",
                                "requires_human_review",
                                "review_reason",
                                "ground_truth_cross_ref",
                                "confidence_audit",
                            ) and pv is not None:
                                existing_p.provenance[pk] = pv
                            elif pv and not existing_p.provenance.get(pk):
                                existing_p.provenance[pk] = pv
                        if claim.get("requires_human_review"):
                            existing_p.confidence = min(float(getattr(existing_p, "confidence", conf) or conf), conf)
                        elif conf > float(getattr(existing_p, "confidence", 0.0) or 0.0):
                            existing_p.confidence = conf
                        if not existing_p.provenance.get("_ms_synced"):
                            sync_claim = {
                                **claim,
                                "entity_id": existing_p.entity_id,
                                "entity_name": existing_p.provenance.get("entity_name") or entity_name_str,
                                "attribute": existing_p.attribute,
                                "rejected_value": existing_p.canonical_value,
                                "asserted_value": existing_p.corrected_value,
                                "confidence": existing_p.confidence,
                            }
                            sync_res = await self._create_patch_via_api(
                                client=client,
                                claim=sync_claim,
                                response_id=record.response_id,
                                approved=False,
                                provenance=existing_p.provenance,
                                patch_id=existing_p.patch_id,
                            )
                            if isinstance(sync_res, dict) and sync_res.get("patch_id"):
                                existing_p.provenance["_ms_synced"] = True
                        await p_layer._update_patch(existing_p.patch_id, existing_p)
                        await self._sync_inprocess_engine(
                            patch_id=existing_p.patch_id,
                            entity_id=existing_p.entity_id,
                            entity_name=entity_name_str,
                            attribute=existing_p.attribute,
                            canonical_value=existing_p.canonical_value,
                            corrected_value=existing_p.corrected_value,
                            confidence=existing_p.confidence,
                            provenance=existing_p.provenance,
                        )
                        log_step_info(logger, "PATCH_REUSED", "Step 2: Found matching patch %s for %s.%s; reusing without duplication", existing_p.patch_id, entity_str, attr_str)
                        result["patches_created"].append(existing_p.patch_id)
                        continue

                    patch_response = await self._create_patch_via_api(
                        client=client,
                        claim=claim,
                        response_id=record.response_id,
                        approved=False,
                        provenance=provenance_payload,
                    )
                    if isinstance(patch_response, dict) and patch_response.get("patch_id"):
                        provenance_payload["_ms_synced"] = True

                    patch_id = (patch_response.get("patch_id") if isinstance(patch_response, dict) else None) or f"patch_{uuid.uuid4().hex[:12]}"
                    result["patches_created"].append(patch_id)
                    try:
                        from app.graph.correction_patch_layer import get_correction_patch_layer, CorrectionPatch, PatchStatus
                        from app.schemas.models import _now_iso
                        from dataclasses import asdict
                        p_layer = get_correction_patch_layer()
                        p_obj = CorrectionPatch(
                            patch_id=patch_id,
                            entity_id=entity_str,
                            attribute=attr_str,
                            canonical_value=canonical_val,
                            corrected_value=corrected_val,
                            confidence=conf,
                            provenance=provenance_payload,
                            status=PatchStatus.PENDING,
                            approved=False,
                            created_at=_now_iso(),
                            expires_at=(datetime.utcnow() + timedelta(days=7)).isoformat() + "Z",
                        )
                        p_dict = p_obj.to_dict() if hasattr(p_obj, "to_dict") else asdict(p_obj)
                        with p_layer._lock:
                            p_layer._mem_store[patch_id] = p_dict
                            p_layer._mem_store[p_layer._key(patch_id)] = p_dict
                            k = p_layer._make_key(p_obj.entity_id, p_obj.attribute)
                            p_layer._mem_store[k] = p_dict
                        p_layer._db_save(p_dict)
                    except Exception as p_sync_err:
                        log_step_warning(logger, "PATCH_STORE_SYNC", "Patch was created by the repair engine but not saved to the local patch store: %s", p_sync_err)

                    await self._sync_inprocess_engine(
                        patch_id=patch_id,
                        entity_id=entity_str,
                        entity_name=entity_name_str,
                        attribute=attr_str,
                        canonical_value=canonical_val,
                        corrected_value=corrected_val,
                        confidence=conf,
                        provenance=provenance_payload,
                    )
                    log_step_info(
                        logger,
                        "PATCH_CREATED",
                        "Step 2b: Created correction patch %s (%d/%d): entity=%s, attribute=%s, status=PENDING",
                        patch_id,
                        idx,
                        len(correction_claims),
                        claim.get("entity_id", "?"),
                        claim.get("attribute", "?"),
                    )
                
                except Exception as exc:
                    error_msg = f"Exception creating patch: {exc}"
                    result["patches_failed"].append(claim)
                    result["errors"].append(error_msg)
                    log_step_error(
                        logger,
                        "PATCH_ERROR",
                        "Patch %d/%d exception: %s",
                        idx,
                        len(correction_claims),
                        exc
                    )
        
        log_step_info(
            logger,
            "REPAIR_RESULT",
            "Step 3: Repair engine generated %d patch(es) for response %s (%d failed)",
            len(result["patches_created"]),
            record.response_id,
            len(result["patches_failed"])
        )

        if result["patches_created"]:
            try:
                from app.retrieval.cache import get_semantic_cache
                get_semantic_cache().clear()
                log_step_info(logger, "CACHE_CLEARED", "Step 4: Cleared semantic cache for %s so patched truth is immediately live", record.response_id)
            except Exception as cache_exc:
                log_step_warning(logger, "CACHE_CLEAR_NOTICE", "Could not clear semantic cache (answers may be stale): %s", cache_exc)

            # R05 FIX: DISABLED - Ingest synthetic patch chunk into vector store
            # 
            # Previous behavior: PENDING patches were immediately inserted into serving FAISS index.
            # 
            # Security rationale:
            # - Pending patches have NOT been verified or approved by human review
            # - They should never appear in user-facing answers, search, or chat
            # - Must be isolated in review-only store until VERIFIED->ACTIVE
            # 
            # Current behavior:
            # - PENDING patches are NOT ingested into serving vector index
            # - Use isolated review store or delay ingestion until after activation
            # - Vector store methods should only see ACTIVE patches with verified receipts
            # 
            # This block is retained for audit trail but functionally disabled.
            # To re-enable (NOT RECOMMENDED):
            # 1. Ensure only ACTIVE patches with verified receipts reach this point
            # 2. Add comprehensive negative tests for PENDING/APPROVED patch isolation
            
            # if False and getattr(settings, "repair_vector_ingestion_enabled", False):
            #     try:
            #         from app.vector.client import get_base_vector_store
            #         vstore = get_base_vector_store()
            #         for patch_id, claim in zip(result["patches_created"], correction_claims):
            #             entity = claim.get("entity_id") or claim.get("entity_name") or "Fund"
            #             attr = claim.get("attribute") or "general"
            #             val = claim.get("asserted_value")
            #             await vstore.ingest_synthetic_patch_chunk(
            #                 patch_id=patch_id,
            #                 entity_id=entity,
            #                 attribute=attr,
            #                 value=val,
            #             )
            #     except Exception as v_exc:
            #         logger.debug("Option 3 synthetic chunk ingestion notice: %s", v_exc)

            # Hands-free auto-approval: strictly gated on repair_auto_approve_enabled,
            # confidence > 0.95 (repair_confidence_threshold), and LOW risk.
            settings = get_settings()
            if getattr(settings, "repair_auto_approve_enabled", False):
                from app.graph.correction_patch_layer import get_correction_patch_layer
                p_layer = get_correction_patch_layer()
                for patch_id, claim in zip(result["patches_created"], correction_claims):
                    try:
                        patch_obj = p_layer.get_patch_by_id(patch_id)
                        if not patch_obj:
                            continue
                        if claim.get("confidence") is not None:
                            conf = float(claim["confidence"])
                        elif getattr(patch_obj, "confidence", None) is not None:
                            conf = float(patch_obj.confidence)
                        else:
                            conf = float(getattr(record, "adjudication_confidence", None) or 0.0)
                        canonical_val = claim.get("rejected_value") or patch_obj.canonical_value or "canonical"
                        corrected_val = claim.get("asserted_value") or claim.get("rejected_value") or patch_obj.corrected_value or "repair_flagged"
                        eligible, risk, gate_details = is_auto_approve_eligible(
                            conf,
                            canonical_val,
                            corrected_val,
                            threshold=getattr(settings, "repair_confidence_threshold", 0.95),
                            source=claim.get("source"),
                            provenance=patch_obj.provenance,
                        )
                        if not eligible:
                            logger.info(
                                "AUTO_APPROVAL_BLOCKED: patch_id=%s, reasons=%s",
                                patch_id,
                                gate_details["rejection_reasons"],
                            )
                            try:
                                from app.validation.metrics import get_validation_metrics
                                get_validation_metrics().record_auto_approval_blocked(
                                    gate_details["rejection_reasons"]
                                )
                            except Exception:
                                logger.debug("Validation metrics notice", exc_info=True)
                            result.setdefault("auto_approval_blocked_reasons", {})[patch_id] = gate_details["rejection_reasons"]
                            continue
                        outcome = await apply_auto_approval_to_patch(
                            p_layer,
                            patch_obj,
                            actor="hands_free_auto_repair",
                            receipt_mode="hands_free_auto_approval",
                            repair_service_url=self.repair_service_url,
                        )
                        if outcome.get("approved"):
                            result.setdefault("auto_approved", []).append(patch_id)
                            log_step_info(
                                logger,
                                "HANDS_FREE_AUTO_APPROVE",
                                "Step 5: Auto-approved low-risk patch %s (confidence=%.2f, risk=%s, activated=%s)",
                                patch_id,
                                conf,
                                risk,
                                outcome.get("activated", False),
                            )
                            if outcome.get("activated"):
                                result.setdefault("auto_activated", []).append(patch_id)
                        else:
                            block_reason = outcome.get("reason") or "auto_approval_blocked"
                            logger.info(
                                "AUTO_APPROVAL_BLOCKED: patch_id=%s, reason=%s",
                                patch_id,
                                block_reason,
                            )
                            result.setdefault("auto_approval_blocked_reasons", {})[patch_id] = [block_reason]
                    except Exception as auto_exc:
                        logger.warning("Hands-free auto-approval notice for %s: %s", patch_id, auto_exc)

        patches_total = len(result.get("patches_created") or [])
        is_auto_approved = bool(result.get("auto_approved")) and (
            patches_total == 0 or len(result.get("auto_approved", [])) >= patches_total
        )
        is_auto_activated = bool(result.get("auto_activated")) and (
            patches_total == 0 or len(result.get("auto_activated", [])) >= patches_total
        )

        if db and (result.get("patches_created") or record.repair):
            try:
                from app.services.repair_proposal_service import RepairProposalService
                from app.schemas.models import LifecycleStatus, _now_iso
                from app.graph.correction_patch_layer import get_correction_patch_layer

                proposal_conf_override = None
                try:
                    p_layer_for_prop = get_correction_patch_layer()
                    patch_confs = []
                    for created_pid in (result.get("patches_created") or []):
                        p_item = p_layer_for_prop.get_patch_by_id(created_pid)
                        if p_item and getattr(p_item, "confidence", None) is not None:
                            patch_confs.append(float(p_item.confidence))
                    if patch_confs:
                        proposal_conf_override = min(patch_confs)
                except Exception as conf_exc:
                    log_step_debug(logger, "PROPOSAL_CONFIDENCE", "Could not derive proposal confidence from patches: %s", conf_exc)
                if proposal_conf_override is None and isinstance(feedback_validation_result, dict):
                    if feedback_validation_result.get("status") != "VALIDATED":
                        proposal_conf_override = float(
                            getattr(get_settings(), "confidence_unreliable_cap", 0.85)
                        )

                proposal_svc = RepairProposalService()
                proposal = proposal_svc.create_proposal_from_record(
                    record,
                    db,
                    is_approved=is_auto_approved,
                    override_confidence=proposal_conf_override,
                )
                if is_auto_activated and proposal.status == "approved":
                    proposal.status = "applied"
                    proposal.applied_at = _now_iso()
                    db.commit()
                result["proposal_id"] = proposal.proposal_id
                log_step_info(
                    logger,
                    "PROPOSAL_CREATED",
                    "Step 6: Created repair proposal %s (status=%s, auto_approved=%s)",
                    proposal.proposal_id,
                    proposal.status,
                    is_auto_approved,
                )
            except Exception as prop_exc:
                log_step_error(logger, "PROPOSAL_CREATED", "Repair proposal was NOT created (governance will not see this repair): %s", prop_exc, exc_info=True)

            if is_auto_activated:
                try:
                    from app.schemas.models import LifecycleStatus, _now_iso
                    record.lifecycle_status = LifecycleStatus.RESOLVED
                    record.updated_at = _now_iso()
                    db.commit()
                    log_step_info(logger, "UNIFIED_RECORD_RESOLVED", "Step 7: Marked Unified Evaluation Record %s as resolved", record.response_id)
                except Exception as rec_exc:
                    log_step_warning(logger, "UNIFIED_RECORD_RESOLVED", "Could not update the unified evaluation record status: %s", rec_exc)

            # Link repair outcome back to FeedbackIssue so frontend reflects the new status
            try:
                from app.schemas.response_feedback_table import ResponseFeedback
                from app.feedback import issue_store
                from app.schemas.feedback_issues_table import IssueStatus
                from app.feedback.repair_linkage import RepairLinkageService
                from app.feedback.intent_matcher import clear_pending_feedback_cache
                from app.feedback.feedback_cache import get_feedback_cache
                from app.feedback.issue_matcher import get_issue_matcher

                fb_row = db.query(ResponseFeedback).filter(ResponseFeedback.response_id == record.response_id).first()
                if fb_row and fb_row.issue_id:
                    issue = issue_store.get_issue_by_id(db, fb_row.issue_id)
                    if issue:
                        primary_task = (
                            result["patches_created"][0]
                            if result.get("patches_created")
                            else result.get("proposal_id")
                        )
                        linkage_svc = RepairLinkageService()
                        if is_auto_activated:
                            linkage_svc.transition_issue_status(
                                db=db,
                                issue_id=issue.issue_id,
                                new_status=IssueStatus.RESOLVED.value,
                                resolution_notes=f"Auto-repaired: high-confidence (>0.95) correction applied (task={primary_task}).",
                                repair_task_id=primary_task,
                            )
                            log_step_info(
                                logger,
                                "ISSUE_AUTO_RESOLVED",
                                "FeedbackIssue %s transitioned to 'resolved' following auto-repair (task=%s)",
                                issue.issue_id,
                                primary_task,
                            )
                        else:
                            if issue.status == IssueStatus.REPORTED.value:
                                linkage_svc.transition_issue_status(
                                    db=db,
                                    issue_id=issue.issue_id,
                                    new_status=IssueStatus.IN_REPAIR.value,
                                    repair_task_id=primary_task,
                                )
                                log_step_info(
                                    logger,
                                    "ISSUE_IN_REPAIR",
                                    "FeedbackIssue %s transitioned to 'in_repair' (task=%s)",
                                    issue.issue_id,
                                    primary_task,
                                )

                        try:
                            from app.feedback.intent_matcher import clear_pending_feedback_cache
                            clear_pending_feedback_cache(suppress_prior_feedbacks=False)
                            get_feedback_cache().invalidate_issue(issue.issue_id)
                            get_issue_matcher().sync_open_issues(db)
                        except Exception as cache_err:
                            log_step_warning(logger, "ISSUE_CACHE_INVALIDATION", "Could not refresh feedback/issue caches after the repair: %s", cache_err)

            except Exception as issue_sync_err:
                log_step_warning(
                    logger,
                    "ISSUE_SYNC_WARNING",
                    "Could not link repair result to FeedbackIssue for response_id=%s: %s",
                    record.response_id,
                    issue_sync_err,
                )

        return result
    
    async def _sync_inprocess_engine(
        self,
        *,
        patch_id: str,
        entity_id: str,
        entity_name: Optional[str],
        attribute: str,
        canonical_value: Any,
        corrected_value: Any,
        confidence: float,
        provenance: Optional[Dict[str, Any]],
    ) -> None:
        """Ensure patch exists in the in-process amc_repair RepairEngine instance."""
        try:
            from app.adapters_config import get_repair_engine
            re_engine = get_repair_engine()
            existing_re = await re_engine.patch_layer.get_patch(patch_id)
            if not existing_re:
                await re_engine.add_correction(
                    entity_id=entity_id,
                    attribute=attribute,
                    canonical_value=canonical_value,
                    corrected_value=corrected_value,
                    confidence=confidence,
                    provenance=provenance or {},
                    approved=False,
                    patch_id=patch_id,
                    entity_name=entity_name,
                )
        except Exception as re_sync_err:
            log_step_warning(logger, "REPAIR_ENGINE_SYNC", "In-process repair engine did not record the patch: %s", re_sync_err)

    async def _create_patch_via_api(
        self,
        client: httpx.AsyncClient,
        claim: Dict[str, Any],
        response_id: str,
        approved: bool = False,
        provenance: Optional[Dict[str, Any]] = None,
        patch_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Create a single patch via HTTP API.
        
        Args:
            client: httpx AsyncClient
            claim: Correction claim from evidence
            response_id: Source response ID
            approved: Whether patch is pre-approved
            provenance: Optional patch provenance metadata
            patch_id: Optional explicit patch ID to preserve across stores
        
        Returns:
            API response dict or None on failure
        """
        url = f"{self.repair_service_url}/api/patches"
        
        prov = {
            "source": "unified_feedback_loop",
            "response_id": response_id,
            "entity_name": claim.get("entity_name"),
            "extraction_method": claim.get("source", "unknown"),
            **(provenance or {}),
        }
        prov.pop("_ms_synced", None)
        payload = {
            "entity_id": claim.get("entity_id") or claim.get("entity_name") or "unknown_entity",
            "entity_name": claim.get("entity_name") or claim.get("entity_id"),
            "attribute": claim.get("attribute") or "general",
            "canonical_value": claim.get("rejected_value") or "canonical",
            "corrected_value": claim.get("asserted_value") or claim.get("rejected_value") or "repair_flagged",
            "confidence": float(claim.get("confidence", 0.75)),
            "provenance": prov,
            "approved": approved
        }
        if patch_id:
            payload["patch_id"] = patch_id
        
        try:
            logger.debug(
                "📡 HTTP POST to repair engine: %s with entity_id=%s, attr=%s",
                url,
                payload["entity_id"],
                payload["attribute"]
            )
            
            from app.services.repair_service_auth import build_repair_service_headers
            headers = build_repair_service_headers(["patch_read", "patch_create"])
            response = await client.post(url, json=payload, headers=headers)
            
            if response.status_code in (200, 201):
                data = response.json()
                logger.debug("Repair engine response: %s", data)
                return data
            else:
                logger.warning(
                    "Repair engine HTTP %d: %s",
                    response.status_code,
                    response.text[:200]
                )
                return None
        
        except (httpx.TimeoutException, TimeoutError):
            logger.warning("Repair engine timeout (%.1f seconds)", self.timeout)
            return None
        except Exception as exc:
            log_step_warning(logger, "REPAIR_SERVICE_CALL", "Repair service call failed: %s", exc)
            return None
    
    async def get_patches_for_entities(
        self,
        entity_ids: List[str]
    ) -> List[Dict[str, Any]]:
        """
        Fetch applicable patches for entities (used during query retrieval).
        
        Args:
            entity_ids: List of entity IDs to get patches for
        
        Returns:
            List of patch dicts
        """
        if not self.repair_service_url or not entity_ids:
            return []
        
        try:
            entity_ids_str = ",".join(entity_ids)
            url = f"{self.repair_service_url}/api/patches/for-entities"
            
            from app.services.repair_service_auth import build_repair_service_headers
            headers = build_repair_service_headers(["patch_read"])
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.get(url, params={"entity_ids": entity_ids_str}, headers=headers)
                
                if response.status_code == 200:
                    data = response.json()
                    patches = data.get("patches", [])
                    if patches:
                        logger.debug("🔧 Retrieved %d patches for %d entities", len(patches), len(entity_ids))
                    return patches
                else:
                    logger.warning("Failed to fetch patches: HTTP %d", response.status_code)
                    return []
        
        except Exception as exc:
            logger.warning("Could not fetch patches: %s", exc)
            return []
    
    async def run_governance_batch(
        self,
        auto_approve_threshold: float = 0.95
    ) -> Optional[Dict[str, Any]]:
        """
        Trigger governance batch in repair engine.
        
        Args:
            auto_approve_threshold: Confidence threshold for auto-approval
        
        Returns:
            Governance batch result or None
        """
        if not self.repair_service_url:
            logger.debug("Repair service URL not configured, skipping governance batch")
            return None
        
        try:
            url = f"{self.repair_service_url}/api/governance/run-batch"
            payload = {"auto_approve_threshold": auto_approve_threshold}
            from app.services.repair_service_auth import build_repair_user_headers
            headers = build_repair_user_headers("auto_governance_batch", roles=["admin"])

            async with httpx.AsyncClient(timeout=60.0) as client:
                log_step_info(logger, "GOVERNANCE_START", "Starting governance batch with threshold=%.2f", auto_approve_threshold)

                response = await client.post(url, json=payload, headers=headers)
                
                if response.status_code == 200:
                    result = response.json()
                    log_step_info(
                        logger,
                        "GOVERNANCE_COMPLETE",
                        "Governance batch completed: evaluated=%d, approved=%d, deployed=%d",
                        result.get("total_evaluated", 0),
                        result.get("approved", 0),
                        result.get("deployed", 0)
                    )
                    return result
                else:
                    log_step_warning(logger, "GOVERNANCE_WARN", "Governance batch failed: HTTP %d", response.status_code)
                    return None
        
        except Exception as exc:
            log_step_error(logger, "GOVERNANCE_ERROR", "Governance batch error: %s", exc)
            return None

    async def promote_patch(self, patch_id: str) -> bool:
        """Trigger canonical promotion of patch on repair service.

        Args:
            patch_id (str): Unique identifier of the patch.

        Returns:
            bool: True if condition is met or operation succeeded, False otherwise.
        """
        if not self.repair_service_url:
            return False
        try:
            url = f"{self.repair_service_url}/api/governance/promote/{patch_id}"
            from app.services.repair_service_auth import build_repair_user_headers
            headers = build_repair_user_headers("hands_free_auto_repair", roles=["admin", "reviewer"])
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                res = await client.post(url, headers=headers)
                return res.status_code == 200
        except Exception as exc:
            log_step_warning(logger, "PROMOTE_PATCH_WARN", "Error calling promote_patch on repair engine: %s", exc)
            return False


# Singleton instance
_repair_integration: Optional[RepairEngineIntegration] = None


def get_repair_integration() -> RepairEngineIntegration:
    """Get or create repair integration singleton.

    Returns:
        RepairEngineIntegration: Resulting RepairEngineIntegration instance.
    """
    global _repair_integration
    if _repair_integration is None:
        _repair_integration = RepairEngineIntegration()
    return _repair_integration


async def _handle_canonical_source_resync(
    record: UnifiedEvaluationRecord,
    db: Optional[Session],
    remediation_plan: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Create a deduplicated canonical-source resync proposal + outbox job for stale passive turns."""
    is_resync = isinstance(remediation_plan, dict) and remediation_plan.get("action") == "canonical_source_resync"
    if not is_resync:
        raw_route = getattr(record, "entry_route", None)
        entry_route = str(raw_route.value if hasattr(raw_route, "value") else (raw_route or "")).lower()
        raw_det = getattr(record, "deterministic_results", None)
        det = raw_det if isinstance(raw_det, list) else []
        c02_failed = any(
            isinstance(r, dict)
            and str(r.get("rule_id") or "").upper() == "C02_SOURCE_CURRENCY"
            and str(r.get("verdict") or "").upper() == "FAIL"
            for r in det
        )
        if entry_route != "automatic" or not c02_failed:
            return None

    if db is None:
        return {"success": False, "reason": "db_session_required_for_source_resync"}

    from amc_publication.vector_bridge28 import verified_mode
    from app.evaluation.evidence_pack import build_evidence_pack_from_query_evidence
    from app.schemas.query_evidence_table import QueryEvidence
    from app.schemas.repair_proposals import RepairProposal
    from app.services.outbox_processor import create_outbox_event

    doc_ids: List[str] = list((remediation_plan or {}).get("affected_document_ids") or [])
    entities: List[str] = list((remediation_plan or {}).get("affected_entities") or [])
    tenant_id = "default"

    qe = db.query(QueryEvidence).filter(QueryEvidence.response_id == record.response_id).first()
    if qe:
        pack = build_evidence_pack_from_query_evidence(qe)
        if not doc_ids:
            doc_ids = list(pack.get("document_ids") or [])
        if not entities:
            for k in ("entity_id", "entity_name"):
                if pack.get(k):
                    entities.append(str(pack[k]))
        tenant_id = pack.get("tenant_id") or getattr(qe, "tenant_id", None) or "default"

    if not doc_ids:
        doc_ids = [f"doc_{record.response_id}"]

    doc_set = set(str(d) for d in doc_ids)
    # Deduplicate across open/queued vector proposals touching any of the same documents
    open_props = (
        db.query(RepairProposal)
        .filter(
            RepairProposal.proposal_type == "vector",
            RepairProposal.status.in_(["pending", "approved", "queued"]),
        )
        .all()
    )
    for existing in open_props:
        existing_docs = set(str(d) for d in (existing.document_ids or []))
        if existing.unified_record_ref == record.response_id or (doc_set and existing_docs and doc_set.issubset(existing_docs)):
            log_step_info(
                logger,
                "RESYNC_DEDUPLICATED",
                "Reusing existing source-resync proposal %s for response %s (docs=%s)",
                existing.proposal_id,
                record.response_id,
                sorted(doc_set),
            )
            return {
                "success": True,
                "response_id": record.response_id,
                "proposal_id": existing.proposal_id,
                "patches_created": [],
                "patches_failed": [],
                "errors": [],
                "deduplicated": True,
                "remediation_action": "canonical_source_resync",
            }

    can_auto_queue = verified_mode() == "off"
    proposal_id = f"prop_{uuid.uuid4().hex[:12]}"
    now_iso = datetime.now(timezone.utc).isoformat()
    proposal = RepairProposal(
        proposal_id=proposal_id,
        unified_record_ref=record.response_id,
        proposal_type="vector",
        entity_id=entities[0] if entities else None,
        attribute="source_currency",
        corrected_value="canonical_resync",
        document_ids=doc_ids,
        reindex_required=True,
        confidence=0.90,
        status="approved" if can_auto_queue else "pending",
        reviewed_at=now_iso if can_auto_queue else None,
        reviewed_by="passive_resync_policy" if can_auto_queue else None,
    )
    db.add(proposal)
    db.flush()

    event_id = None
    if can_auto_queue:
        evt = create_outbox_event(
            db=db,
            aggregate_type="repair_proposal",
            aggregate_id=proposal_id,
            event_type="SOURCE_RESYNC_REQUIRED",
            payload={
                "proposal_id": proposal_id,
                "response_id": record.response_id,
                "document_ids": doc_ids,
                "entity_ids": entities,
                "tenant_id": tenant_id,
                "dedup_key": (remediation_plan or {}).get("dedup_key"),
            },
        )
        event_id = evt.event_id

    db.commit()
    log_step_info(
        logger,
        "SOURCE_RESYNC_QUEUED",
        "Created canonical source-resync proposal %s (status=%s, docs=%s, outbox=%s)",
        proposal_id,
        proposal.status,
        doc_ids,
        event_id,
    )
    return {
        "success": True,
        "response_id": record.response_id,
        "proposal_id": proposal_id,
        "outbox_event_id": event_id,
        "document_ids": doc_ids,
        "patches_created": [],
        "patches_failed": [],
        "errors": [],
        "remediation_action": "canonical_source_resync",
    }


async def trigger_repair_on_feedback(
    record: UnifiedEvaluationRecord,
    db: Optional[Session] = None,
    remediation_plan: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Public API to trigger repair engine when feedback creates a unified record.

    Called from feedback.py after UnifiedEvaluationRecord is created.

    Args:
        record (UnifiedEvaluationRecord): The record.
        db (Optional[Session]): Database session instance.

    Returns:
        Dict[str, Any]: Dictionary containing result data or status.
    """
    log_step_info(
        logger,
        "REPAIR_INTEGRATION_INVOKED",
        "Repair integration called: response_id=%s, repair=%s, root_cause=%s",
        record.response_id,
        record.repair,
        record.root_cause
    )
    
    if not record.repair:
        logger.debug("Record doesn't require repair, skipping")
        return {"success": False, "reason": "repair_not_flagged"}

    resync_result = await _handle_canonical_source_resync(record, db, remediation_plan)
    if resync_result is not None:
        return resync_result

    integration = get_repair_integration()

    # Phase 1.1: Validate feedback correctness before triggering repair engine
    from app.validation.feedback_validator import validate_feedback_correctness

    validation_result = await validate_feedback_correctness(record=record, db=db)

    if not validation_result["is_valid"]:
        logger.warning(
            "FEEDBACK_VALIDATION_FAILED: response_id=%s, reason=%s",
            record.response_id,
            validation_result.get("rejection_reason"),
        )
        # Ensure any pre-registered provisional patch for this response carries FAILED provenance
        try:
            from app.graph.correction_patch_layer import get_correction_patch_layer

            p_layer = get_correction_patch_layer()
            for p in p_layer.get_all_patches():
                if (
                    not getattr(p, "approved", False)
                    and isinstance(getattr(p, "provenance", None), dict)
                    and p.provenance.get("response_id") == record.response_id
                ):
                    p.provenance["feedback_validation_status"] = "FAILED"
                    p.provenance["rejection_reason"] = validation_result.get("rejection_reason")
                    p.provenance["validation_details"] = validation_result.get("validation_details")
                    await p_layer._update_patch(p.patch_id, p)
        except Exception as prov_err:
            log_step_warning(logger, "VALIDATION_FAILED_SYNC", "Could not mark the provisional patch FAILED after validation rejected it: %s", prov_err)

        return {
            "success": False,
            "reason": "feedback_validation_failed",
            "details": validation_result,
        }

    if validation_result["requires_human_review"]:
        logger.info(
            "FEEDBACK_REQUIRES_HUMAN_REVIEW: response_id=%s, reason=%s",
            record.response_id,
            validation_result.get("review_reason"),
        )
        result = await integration.trigger_repair_engine(
            record,
            db,
            validation_result=validation_result,
        )
        result["auto_approval_blocked"] = True
        result["review_required_reason"] = validation_result.get("review_reason")
        return result

    result = await integration.trigger_repair_engine(
        record,
        db,
        validation_result=validation_result,
    )
    return result
