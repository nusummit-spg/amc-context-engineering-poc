# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
# 
# Author: NuSummit Developers
#
# ===========================================================================

"""
governance.py
=============
FastAPI router for Track 7: Human Governance Review Queue.
Allows compliance officers and administrators to:
  - Inspect pending correction patches in the shadow graph
  - Review evidence provenance and risk levels
  - Approve patches (promoting to canonical Neo4j knowledge graph and removing TTL)
  - Reject patches (purging from shadow graph)
  - Perform batch approvals/rejections during weekly review cycles
"""

from datetime import datetime, timezone
import json
import logging
from dataclasses import asdict
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from app.api.deps import CurrentUser  # SEC-02 FIX: Use JWT-verified role instead of header
from app.graph.correction_patch_layer import CorrectionPatch, get_correction_patch_layer
from app.core.database import get_db
from sqlalchemy.orm import Session
from app.schemas.repair_proposals import RepairProposal
from app.schemas.graph_mutations_table import GraphMutation
from app.services.promotion_service import PromotionService

logger = logging.getLogger("app.api.governance")

from app.core.logging import log_step_debug, log_step_error, log_step_info, log_step_warning  # noqa: E402


def _metric_notice(what: str) -> None:
    """Validation metrics are best-effort; a failure must still be visible when debugging."""
    logger.debug("Validation metrics notice (%s)", what, exc_info=True)


def _clear_serving_caches(patch_id: str, step: str) -> None:
    """Clear the answer caches after a patch goes live; each failure is logged (a stale cache = a stale answer)."""
    for name, fn in (
        ("semantic_cache", lambda: __import__("app.retrieval.cache", fromlist=["get_semantic_cache"]).get_semantic_cache().clear()),
        ("intent_cache", lambda: __import__("app.engine.intent_cache", fromlist=["clear_cache"]).clear_cache()),
        ("pending_feedback_cache", lambda: __import__("app.feedback.intent_matcher", fromlist=["clear_pending_feedback_cache"]).clear_pending_feedback_cache(suppress_prior_feedbacks=False)),
    ):
        try:
            fn()
        except Exception as exc:
            log_step_warning(logger, step, "Could not clear %s after patch %s went live (answers may be stale): %s",
                             name, patch_id, exc)
    log_step_info(logger, step, "Serving caches cleared after patch %s went live", patch_id)

router = APIRouter(prefix="/governance", tags=["governance"])


class CorrectionProposal(BaseModel):
    patch_id: str
    entity_id: str
    entity_name: str
    attribute: str
    current_value: str
    proposed_value: str
    confidence: float
    status: str = "PENDING"
    supporting_evidence: List[Dict[str, Any]] = Field(default_factory=list)
    created_at: str
    expires_at: Optional[str] = None
    feedback_count: int = 1
    risk_level: str = "LOW"  # LOW, MEDIUM, HIGH
    auto_approve_eligible: bool = False


class ApproveRejectIn(BaseModel):
    comment: Optional[str] = None
    reason: Optional[str] = None


class BatchApprovalIn(BaseModel):
    patch_ids: List[str] = Field(..., min_length=1)
    action: str = Field(..., pattern="^(approve|reject)$")
    comment: Optional[str] = None


def assess_risk_level(confidence: float, current_val: Any, proposed_val: Any) -> str:
    """Assess regulatory and data risk of a proposed fact change:
      - HIGH: low confidence (< 0.70), missing/placeholder value, OR > 20% relative numeric delta
      - MEDIUM: moderate confidence (0.70 - 0.85) OR 10-20% relative delta
      - LOW: high confidence (>= 0.85) AND <= 10% relative delta

    Args:
        confidence (float): The confidence.
        current_val (Any): The current val.
        proposed_val (Any): The proposed val.

    Returns:
        str: Resulting str instance.
    """
    if confidence < 0.70:
        return "HIGH"
    pval_str = "" if proposed_val is None else str(proposed_val).strip()
    if pval_str in ("", "repair_flagged") or pval_str.startswith(("Flagged ", "Pending repair")):
        return "HIGH"

    try:
        clean_c = float(str(current_val).replace("%", "").replace("₹", "").replace("Rs", "").replace(",", "").strip())
        clean_p = float(str(proposed_val).replace("%", "").replace("₹", "").replace("Rs", "").replace(",", "").strip())
        if clean_c != 0:
            rel_change = abs(clean_p - clean_c) / abs(clean_c)
            if rel_change > 0.20:
                return "HIGH"
            if rel_change > 0.10:
                return "MEDIUM"
        elif clean_p != 0:
            return "HIGH"
    except Exception:
        pass

    return "LOW" if confidence >= 0.85 else "MEDIUM"


def is_auto_approve_eligible(
    confidence: float,
    current_val: Any,
    proposed_val: Any,
    *,
    threshold: Optional[float] = None,
    source: Optional[str] = None,
    provenance: Optional[Dict[str, Any]] = None,
) -> tuple[bool, str, Dict[str, Any]]:
    """Determine if a feedback repair meets strict auto-approval gates.

    Requires repair_auto_approve_enabled=True, confidence strictly > max(0.95, threshold),
    LOW risk, a concrete non-placeholder non-synthetic value, and
    provenance["feedback_validation_status"] == "VALIDATED".
    """
    from app.config import get_settings

    settings = get_settings()
    risk = assess_risk_level(confidence, current_val, proposed_val)
    rejection_reasons: List[str] = []

    if not getattr(settings, "repair_auto_approve_enabled", False):
        rejection_reasons.append("auto_approval_disabled")

    floor = float(getattr(settings, "repair_confidence_threshold", 0.95))
    effective_threshold = max(0.95, float(threshold) if threshold is not None else floor, floor)

    if source == "unified_repair_synthesizer":
        rejection_reasons.append("synthetic_claim_source")

    pval_str = "" if proposed_val is None else str(proposed_val).strip()
    if pval_str in ("", "repair_flagged") or pval_str.startswith(("Flagged ", "Pending repair")):
        rejection_reasons.append("placeholder_value")

    if float(confidence) <= effective_threshold:
        rejection_reasons.append(
            f"confidence_below_threshold ({float(confidence):.3f} <= {effective_threshold:.3f})"
        )

    if risk != "LOW":
        rejection_reasons.append(f"risk_level_{risk}")

    prov = provenance if isinstance(provenance, dict) else {}
    feedback_validation = prov.get("feedback_validation_status")
    if feedback_validation == "FAILED":
        rejection_reasons.append("feedback_validation_failed")
    elif feedback_validation == "REQUIRES_HUMAN_REVIEW":
        rejection_reasons.append("feedback_requires_human_review")
    elif feedback_validation != "VALIDATED":
        rejection_reasons.append("feedback_validation_missing")

    if prov.get("requires_human_review"):
        rejection_reasons.append("requires_human_review")

    audit_enabled = bool(getattr(settings, "confidence_audit_enabled", True))
    audit = prov.get("confidence_audit")
    if audit is not None:
        if not isinstance(audit, dict) or not audit.get("confidence_reliable", False):
            rejection_reasons.append("confidence_unreliable")
    elif audit_enabled:
        rejection_reasons.append("confidence_audit_missing")

    eligible = (
        not rejection_reasons
        and float(confidence) > effective_threshold
        and risk == "LOW"
    )
    return eligible, risk, {"rejection_reasons": rejection_reasons}


async def _register_patch_on_microservice(
    client: Any,
    repair_url: str,
    patch: CorrectionPatch,
) -> bool:
    """Register a local CorrectionPatch on the repair microservice preserving its patch_id."""
    from app.services.repair_service_auth import build_repair_service_headers

    prov = dict(patch.provenance or {}) if isinstance(patch.provenance, dict) else {}
    prov.pop("_ms_synced", None)
    entity_name = prov.get("entity_name") or patch.entity_id
    prov.setdefault("entity_name", entity_name)
    payload = {
        "patch_id": patch.patch_id,
        "entity_id": patch.entity_id,
        "entity_name": entity_name,
        "attribute": patch.attribute,
        "canonical_value": patch.canonical_value,
        "corrected_value": patch.corrected_value,
        "confidence": float(getattr(patch, "confidence", 0.75) or 0.75),
        "provenance": prov,
        "approved": False,
    }
    svc_headers = build_repair_service_headers(["patch_read", "patch_create"])
    res = await client.post(f"{repair_url}/api/patches", json=payload, headers=svc_headers)
    return res.status_code in (200, 201)


async def _sync_approve_to_microservice(
    patch: CorrectionPatch,
    actor: str,
    *,
    tenant_id: Optional[str] = None,
    repair_service_url: Optional[str] = None,
    force_register: bool = False,
) -> bool:
    """Sync patch approval to the repair microservice, registering missing patches before approving."""
    try:
        import httpx
        from app.config import get_settings
        from app.services.repair_service_auth import build_repair_user_headers

        repair_url = repair_service_url if repair_service_url is not None else get_settings().repair_service_url
        if not repair_url:
            return False

        prov = patch.provenance if isinstance(patch.provenance, dict) else {}
        headers = build_repair_user_headers(actor, roles=["reviewer", "admin"], tenant_id=tenant_id)
        async with httpx.AsyncClient(timeout=3.0) as client:
            if force_register or not prov.get("_ms_synced"):
                await _register_patch_on_microservice(client, repair_url, patch)
            res = await client.post(f"{repair_url}/api/patches/{patch.patch_id}/approve", headers=headers)
            if res.status_code == 404:
                if await _register_patch_on_microservice(client, repair_url, patch):
                    res = await client.post(f"{repair_url}/api/patches/{patch.patch_id}/approve", headers=headers)
            if res.status_code == 200 and isinstance(patch.provenance, dict):
                patch.provenance["_ms_synced"] = True
                log_step_info(logger, "GOV_MS_APPROVE_SYNC", "Approval of %s synced to repair service by %s", patch.patch_id, actor)
                return True
            if res.status_code != 200:
                log_step_warning(logger, "GOV_MS_APPROVE_SYNC", "Repair service refused approval of %s: HTTP %s %s",
                                 patch.patch_id, res.status_code, res.text[:200])
            return res.status_code == 200
    except Exception as ms_exc:
        log_step_warning(logger, "GOV_MS_APPROVE_SYNC", "Could not sync approval of %s to repair service: %s",
                         patch.patch_id, ms_exc)
        return False


async def _sync_promote_to_microservice(
    patch: CorrectionPatch,
    actor: str,
    *,
    tenant_id: Optional[str] = None,
    repair_service_url: Optional[str] = None,
) -> bool:
    """Sync patch promotion to the repair microservice, auto-repairing missing or unapproved state."""
    try:
        import httpx
        from app.config import get_settings
        from app.services.repair_service_auth import build_repair_user_headers

        repair_url = repair_service_url if repair_service_url is not None else get_settings().repair_service_url
        if not repair_url:
            return False

        headers = build_repair_user_headers(actor, roles=["admin", "reviewer"], tenant_id=tenant_id)
        url = f"{repair_url}/api/governance/promote/{patch.patch_id}"
        async with httpx.AsyncClient(timeout=4.0) as client:
            res = await client.post(url, headers=headers)
            if res.status_code == 404 or (res.status_code == 403 and "approval required" in res.text.lower()):
                prov = patch.provenance if isinstance(patch.provenance, dict) else {}
                approver_actor = prov.get("approver_username") or getattr(patch, "approved_by", None) or actor
                if await _sync_approve_to_microservice(
                    patch,
                    approver_actor,
                    tenant_id=tenant_id,
                    repair_service_url=repair_url,
                    force_register=(res.status_code == 404),
                ):
                    res = await client.post(url, headers=headers)
            if res.status_code == 200:
                log_step_info(logger, "GOV_MS_PROMOTE_SYNC", "Promotion of %s synced to repair service by %s", patch.patch_id, actor)
            else:
                log_step_warning(logger, "GOV_MS_PROMOTE_SYNC", "Repair service refused promotion of %s: HTTP %s %s",
                                 patch.patch_id, res.status_code, res.text[:200])
            return res.status_code == 200
    except Exception as ms_prom_exc:
        log_step_warning(logger, "GOV_MS_PROMOTE_SYNC", "Could not sync promotion of %s to repair service: %s",
                         patch.patch_id, ms_prom_exc)
        return False


async def apply_auto_approval_to_patch(
    patch_layer: Any,
    patch: CorrectionPatch,
    *,
    actor: str = "hands_free_auto_repair",
    receipt_mode: str = "hands_free_auto_approval",
    repair_service_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Transition an eligible PENDING patch to APPROVED and activate it per serving mode."""
    import os
    import uuid as _uuid
    from types import SimpleNamespace
    from amc_publication.vector_bridge28 import verified_mode
    from app.config import get_settings
    from app.graph.correction_patch_layer import PatchStatus

    settings = get_settings()
    if getattr(settings, "repair_require_four_eyes", False):
        prov = patch.provenance if isinstance(patch.provenance, dict) else {}
        proposer_username = prov.get("proposer_username") or prov.get("actor_id")
        proposer_id = prov.get("proposer_id") or prov.get("user_id")

        if not proposer_username and not proposer_id:
            logger.warning("FOUR_EYES_PROPOSER_UNKNOWN: patch=%s", patch.patch_id)
            try:
                from app.validation.metrics import get_validation_metrics
                get_validation_metrics().record_four_eyes_proposer_unknown()
            except Exception:
                _metric_notice("validation metrics")

        if (proposer_username and proposer_username == actor) or (proposer_id and proposer_id == actor):
            logger.warning(
                "FOUR_EYES_AUTO_APPROVAL_BLOCKED: patch=%s proposer=%s",
                patch.patch_id,
                proposer_username or proposer_id,
            )
            try:
                from app.validation.metrics import get_validation_metrics
                metrics = get_validation_metrics()
                metrics.record_four_eyes_violation()
                metrics.record_auto_approval_blocked(["four_eyes_policy_violation"])
            except Exception:
                _metric_notice("validation metrics")
            return {"approved": False, "activated": False, "reason": "four_eyes_policy_violation"}

        # TODO(phase2.1): populate feedback_validated_by when an independent human validator identity is tracked
        validator_identity = (
            prov.get("feedback_validated_by")
            or prov.get("validator_username")
            or prov.get("validated_by")
        )
        if validator_identity and (
            (proposer_username and proposer_username == validator_identity)
            or (proposer_id and proposer_id == validator_identity)
        ):
            logger.warning(
                "FOUR_EYES_AUTO_APPROVAL_BLOCKED: patch=%s proposer=%s",
                patch.patch_id,
                proposer_username or proposer_id,
            )
            try:
                from app.validation.metrics import get_validation_metrics
                metrics = get_validation_metrics()
                metrics.record_four_eyes_violation()
                metrics.record_auto_approval_blocked(["four_eyes_policy_violation"])
            except Exception:
                _metric_notice("validation metrics")
            return {"approved": False, "activated": False, "reason": "four_eyes_policy_violation"}

        if prov.get("feedback_validation_status") != "VALIDATED":
            logger.warning(
                "AUTO_APPROVAL_BLOCKED: patch=%s reason=missing_independent_validation",
                patch.patch_id,
            )
            try:
                from app.validation.metrics import get_validation_metrics
                get_validation_metrics().record_auto_approval_blocked(["missing_independent_validation"])
            except Exception:
                _metric_notice("validation metrics")
            return {"approved": False, "activated": False, "reason": "missing_independent_validation"}

    current_status = patch.status if hasattr(patch, "status") else PatchStatus.PENDING
    if isinstance(current_status, str):
        current_status = PatchStatus(current_status)
    if current_status != PatchStatus.PENDING:
        log_step_info(logger, "GOV_AUTO_APPROVE", "Skipped %s: status is %s, not PENDING", patch.patch_id, current_status.value)
        return {"approved": False, "activated": False, "reason": f"status_{current_status.value}"}
    log_step_info(logger, "GOV_AUTO_APPROVE", "Auto-approving %s (%s.%s -> %s, confidence=%s) as %s",
                  patch.patch_id, patch.entity_id, patch.attribute, patch.corrected_value,
                  getattr(patch, "confidence", None), actor)

    now_iso = datetime.now(timezone.utc).isoformat()
    base_prov = patch.provenance if isinstance(patch.provenance, dict) else {}
    patch.provenance = {**base_prov, "approver_username": actor, "auto_approved": True}
    patch.status = PatchStatus.APPROVED
    patch.approved_at = now_iso
    patch.approved_by = actor
    patch.approved = True
    patch.expires_at = None
    await patch_layer._update_patch(patch.patch_id, patch)

    tenant_id = patch.provenance.get("tenant_id") if isinstance(patch.provenance, dict) else None

    # Sync approval to in-process RepairEngine
    re_engine = None
    try:
        from app.adapters_config import get_repair_engine
        re_engine = get_repair_engine()
        ms_patch = await re_engine.patch_layer.get_patch(patch.patch_id)
        if not ms_patch:
            await re_engine.add_correction(
                entity_id=patch.entity_id,
                attribute=patch.attribute,
                canonical_value=patch.canonical_value,
                corrected_value=patch.corrected_value,
                confidence=patch.confidence,
                provenance=patch.provenance or {},
                approved=False,
                patch_id=patch.patch_id,
                entity_name=(patch.provenance or {}).get("entity_name") if isinstance(patch.provenance, dict) else None,
            )
            ms_patch = await re_engine.patch_layer.get_patch(patch.patch_id)
        if ms_patch:
            ms_patch.provenance = {**(ms_patch.provenance or {}), "approver_username": actor, "auto_approved": True}
            await re_engine.patch_layer.cache.set(re_engine.patch_layer._key(patch.patch_id), ms_patch.to_dict())
            await re_engine.approve_correction(patch.patch_id, actor=actor)
    except Exception as re_exc:
        log_step_warning(logger, "GOV_AUTO_APPROVE", "In-process repair engine did not record approval of %s: %s",
                         patch.patch_id, re_exc)

    # Sync approval to repair microservice when configured
    if await _sync_approve_to_microservice(
        patch,
        actor,
        tenant_id=tenant_id,
        repair_service_url=repair_service_url,
    ):
        await patch_layer._update_patch(patch.patch_id, patch)

    mode = verified_mode()
    has_signed_corpus = bool(
        os.getenv("AMC_PUBLICATION_CORPUS_SNAPSHOT")
        and os.getenv("AMC_PUBLICATION_CORPUS_SIGNING_KEY")
        and os.getenv("AMC_PUBLICATION_SOURCE_CATALOG")
    )
    if mode == "enforce" or has_signed_corpus:
        work_id = None
        if has_signed_corpus:
            try:
                from app.core.database import SessionLocal
                from amc_publication.approval_catalog26 import queue_from_environment_26 as queue_from_environment
                work_id = queue_from_environment(
                    sessions=SessionLocal,
                    patch=patch,
                    actor=SimpleNamespace(username=actor),
                )
            except Exception as q_exc:
                logger.warning("Auto-approval queued-publication deferred for %s: %s", patch.patch_id, q_exc)
        log_governance_audit("AUTO_APPROVE", patch.patch_id, actor, {"mode": mode, "work_id": work_id})
        log_step_info(logger, "GOV_AUTO_APPROVE", "Approved %s; activation goes through publication (mode=%s, work_id=%s)",
                      patch.patch_id, mode, work_id)
        return {"approved": True, "activated": False, "work_id": work_id, "mode": mode}

    receipt = {
        "receipt_id": f"rcpt_{_uuid.uuid4().hex[:12]}",
        "patch_id": patch.patch_id,
        "approved_by": actor,
        "promoted_by": actor,
        "verified_at": now_iso,
        "status": "VERIFIED",
        "mode": receipt_mode,
    }
    staged = await patch_layer.stage_patch(patch.patch_id, receipt=receipt)
    verified = staged and await patch_layer.verify_patch(patch.patch_id, receipt=receipt)
    activated = verified and await patch_layer.activate_patch(patch.patch_id, receipt=receipt)
    if not activated:
        log_step_warning(logger, "GOV_AUTO_APPROVE", "Approved %s but activation stopped (staged=%s verified=%s activated=%s)",
                         patch.patch_id, staged, verified, activated)
        return {"approved": True, "activated": False, "mode": mode}

    if re_engine is not None:
        try:
            await re_engine.promote_patch(patch.patch_id, actor=actor, receipt=receipt)
        except Exception as re_prom_exc:
            log_step_warning(logger, "GOV_AUTO_APPROVE", "In-process repair engine did not record promotion of %s: %s",
                             patch.patch_id, re_prom_exc)

    await _sync_promote_to_microservice(
        patch,
        actor,
        tenant_id=tenant_id,
        repair_service_url=repair_service_url,
    )

    _clear_serving_caches(patch.patch_id, "GOV_AUTO_APPROVE")

    log_governance_audit("AUTO_APPROVE_ACTIVE", patch.patch_id, actor, receipt)
    log_step_info(logger, "GOV_AUTO_APPROVE", "Patch %s approved and ACTIVE (receipt=%s)", patch.patch_id, receipt["receipt_id"])
    return {"approved": True, "activated": True, "receipt": receipt, "mode": mode}


def log_governance_audit(action: str, patch_id: str, actor: str, details: Optional[Dict[str, Any]] = None):
    """Log governance audit.

    Args:
        action (str): The action.
        patch_id (str): Unique identifier of the patch.
        actor (str): The actor.
        details (Optional[Dict[str, Any]]): Collection or list of details.
    """
    log_dir = Path(__file__).resolve().parent.parent.parent.parent / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    audit_file = log_dir / "governance_audit.jsonl"
    entry = {
        "timestamp": datetime.utcnow().isoformat() + "Z",
        "action": action,
        "patch_id": patch_id,
        "actor": actor,
        "details": details or {}
    }
    try:
        with open(audit_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception as exc:
        logger.error("Failed writing to governance audit log: %s", exc)


def _normalize_role(role: str | None) -> str:
    r = (role or "").lower().strip().replace(" ", "_").replace("&", "_")
    while "__" in r:
        r = r.replace("__", "_")
    if "admin" in r:
        return "admin"
    if "compliance" in r:
        return "compliance_officer"
    if "review" in r:
        return "reviewer"
    if "analyst" in r:
        return "analyst"
    if "view" in r:
        return "viewer"
    return r


def require_governance_role(current_user: CurrentUser) -> None:
    """Check if user has governance privileges (compliance_officer, admin, or reviewer).
    
    SEC-02 FIX: Server-authoritative role checking from JWT, not headers.
    
    Args:
        current_user: Authenticated user from JWT
    
    Raises:
        HTTPException(403): If user lacks governance privileges
    """
    norm = _normalize_role(current_user.role)
    allowed_roles = ["compliance_officer", "admin", "reviewer"]
    if norm not in allowed_roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Governance access requires one of: {allowed_roles}. Your role: {current_user.role}"
        )


def require_approval_role(current_user: CurrentUser) -> None:
    """Check if user has approval privileges (compliance_officer or admin only).
    
    SEC-02 FIX: Server-authoritative role checking from JWT, not headers.
    
    Args:
        current_user: Authenticated user from JWT
    
    Raises:
        HTTPException(403): If user lacks approval privileges
    """
    norm = _normalize_role(current_user.role)
    allowed_roles = ["compliance_officer", "admin"]
    if norm not in allowed_roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Approval actions require one of: {allowed_roles}. Your role: {current_user.role}"
        )


@router.get("/pending-corrections", response_model=List[CorrectionProposal])
async def get_pending_corrections(
    current_user: CurrentUser,
) -> List[CorrectionProposal]:
    """Retrieve all pending (unapproved) fact corrections in the shadow graph.

    SEC-02 FIX: Uses JWT-verified role from CurrentUser instead of X-User-Role header.

    Args:
        current_user: Authenticated user from JWT

    Returns:
        List[CorrectionProposal]: List of resulting items or records.
    """
    require_governance_role(current_user)
    patch_layer = get_correction_patch_layer()
    pending_patches = list(patch_layer.get_all_pending())

    # Synchronize pending patches from repair engine microservice if available
    try:
        import httpx
        from app.config import get_settings
        repair_url = get_settings().repair_service_url
        if repair_url:
            from app.services.repair_service_auth import build_repair_service_headers
            async with httpx.AsyncClient(timeout=2.0) as client:
                resp = await client.get(
                    f"{repair_url}/api/patches/pending",
                    headers=build_repair_service_headers(["patch_read"]),
                )
                if resp.status_code == 200:
                    ms_patches = resp.json().get("patches", [])
                    local_ids = {p.patch_id for p in pending_patches}
                    for mp in ms_patches:
                        pid = mp.get("patch_id")
                        if pid and pid not in local_ids and not mp.get("approved"):
                            pending_patches.append(
                                CorrectionPatch(
                                    patch_id=pid,
                                    entity_id=mp.get("entity_id", "unknown"),
                                    attribute=mp.get("attribute", "general"),
                                    canonical_value=mp.get("canonical_value") or mp.get("original_value"),
                                    corrected_value=mp.get("corrected_value"),
                                    confidence=float(mp.get("confidence", 0.75)),
                                    provenance=mp.get("provenance", {}),
                                    approved=False,
                                    created_at=mp.get("created_at") or (datetime.utcnow().isoformat() + "Z"),
                                    expires_at=mp.get("expires_at"),
                                )
                            )
    except Exception as exc:
        log_step_warning(logger, "GOV_LIST", "Could not sync pending patches from repair service: %s", exc)

    # Load fund master for friendly entity name resolution
    fund_names_by_isin = {}
    try:
        from app.feedback.fund_name_matcher import get_fund_name_matcher
        matcher = get_fund_name_matcher()
        fund_names_by_isin = {f["isin"]: f["fund_name"] for f in matcher.fund_master}
    except Exception:
        logger.debug("Fund-name lookup for display failed", exc_info=True)

    proposals = []
    for patch in pending_patches:
        prov_ename = patch.provenance.get("entity_name") if isinstance(patch.provenance, dict) else None
        entity_name = fund_names_by_isin.get(patch.entity_id) or prov_ename or f"Fund {patch.entity_id}"
        risk = assess_risk_level(patch.confidence, patch.canonical_value, patch.corrected_value)

        evidence = []
        if patch.provenance:
            evidence.append({
                "feedback_id": patch.provenance.get("feedback_id", "manual"),
                "source": patch.provenance.get("source", "User Feedback"),
                "actor_id": patch.provenance.get("proposer_username") or patch.provenance.get("actor_id", "analyst"),
                "recorded_at": patch.created_at
            })

        src = patch.provenance.get("extraction_method") if isinstance(patch.provenance, dict) else None
        eligible, _, _ = is_auto_approve_eligible(
            patch.confidence,
            patch.canonical_value,
            patch.corrected_value,
            source=src,
            provenance=patch.provenance,
        )
        p_status = patch.status.value if hasattr(patch.status, "value") else str(getattr(patch, "status", "PENDING"))
        proposals.append(
            CorrectionProposal(
                patch_id=patch.patch_id,
                entity_id=patch.entity_id,
                entity_name=entity_name,
                attribute=patch.attribute,
                current_value=str(patch.canonical_value),
                proposed_value=str(patch.corrected_value),
                confidence=patch.confidence,
                status=p_status,
                supporting_evidence=evidence,
                created_at=patch.created_at,
                expires_at=patch.expires_at,
                feedback_count=len(evidence),
                risk_level=risk,
                auto_approve_eligible=eligible,
            )
        )

    return proposals


def _build_proposal_item(patch: CorrectionPatch, fund_names_by_isin: Dict[str, str]) -> CorrectionProposal:
    """Convert a CorrectionPatch into a CorrectionProposal response model."""
    prov_ename = patch.provenance.get("entity_name") if isinstance(patch.provenance, dict) else None
    entity_name = fund_names_by_isin.get(patch.entity_id) or prov_ename or f"Fund {patch.entity_id}"
    risk = assess_risk_level(patch.confidence, patch.canonical_value, patch.corrected_value)
    evidence = []
    if patch.provenance:
        evidence.append({
            "feedback_id": patch.provenance.get("feedback_id", "manual"),
            "source": patch.provenance.get("source", "User Feedback"),
            "actor_id": patch.provenance.get("proposer_username") or patch.provenance.get("actor_id", "analyst"),
            "recorded_at": patch.created_at,
        })
    p_status = patch.status.value if hasattr(patch.status, "value") else str(getattr(patch, "status", "PENDING"))
    return CorrectionProposal(
        patch_id=patch.patch_id,
        entity_id=patch.entity_id,
        entity_name=entity_name,
        attribute=patch.attribute,
        current_value=str(patch.canonical_value),
        proposed_value=str(patch.corrected_value),
        confidence=patch.confidence,
        status=p_status,
        supporting_evidence=evidence,
        created_at=patch.created_at,
        expires_at=patch.expires_at,
        feedback_count=len(evidence),
        risk_level=risk,
    )


async def _find_or_sync_patch(patch_id: str) -> Optional[CorrectionPatch]:
    """Locate a patch in local CorrectionPatchLayer, in-process RepairEngine, or repair microservice."""
    from app.graph.correction_patch_layer import PatchStatus
    patch_layer = get_correction_patch_layer()
    patch = patch_layer.get_patch_by_id(patch_id)
    if patch:
        return patch

    # Try in-process amc_repair RepairEngine
    try:
        from app.adapters_config import get_repair_engine
        ms_p = await get_repair_engine().patch_layer.get_patch(patch_id)
        if ms_p:
            p_status = PatchStatus(ms_p.status.value if hasattr(ms_p.status, "value") else str(ms_p.status))
            patch = CorrectionPatch(
                patch_id=ms_p.patch_id,
                entity_id=ms_p.entity_id,
                attribute=ms_p.attribute,
                canonical_value=ms_p.canonical_value if ms_p.canonical_value is not None else ms_p.original_value,
                corrected_value=ms_p.corrected_value,
                confidence=float(ms_p.confidence),
                provenance=ms_p.provenance or {},
                status=p_status,
                approved=bool(ms_p.approved),
                created_at=ms_p.created_at,
                expires_at=ms_p.expires_at,
            )
            await patch_layer._update_patch(patch_id, patch)
            return patch
    except Exception as exc:
        log_step_warning(logger, "GOV_LOOKUP", "In-process repair engine lookup failed for %s: %s", patch_id, exc)

    # Try repair microservice over HTTP
    try:
        import httpx
        from app.config import get_settings
        repair_url = get_settings().repair_service_url
        if repair_url:
            from app.services.repair_service_auth import build_repair_service_headers
            async with httpx.AsyncClient(timeout=3.0) as client:
                resp = await client.get(
                    f"{repair_url}/api/patches/{patch_id}",
                    headers=build_repair_service_headers(["patch_read"]),
                )
                if resp.status_code == 200:
                    mp = resp.json()
                    raw_status = mp.get("status") or ("APPROVED" if mp.get("approved") else "PENDING")
                    patch = CorrectionPatch(
                        patch_id=mp.get("patch_id", patch_id),
                        entity_id=mp.get("entity_id", "unknown"),
                        attribute=mp.get("attribute", "general"),
                        canonical_value=mp.get("canonical_value") or mp.get("original_value"),
                        corrected_value=mp.get("corrected_value"),
                        confidence=float(mp.get("confidence", 0.75)),
                        provenance=mp.get("provenance", {}),
                        status=PatchStatus(raw_status),
                        approved=bool(mp.get("approved", False)),
                        created_at=mp.get("created_at") or (datetime.utcnow().isoformat() + "Z"),
                        expires_at=mp.get("expires_at"),
                    )
                    await patch_layer._update_patch(patch_id, patch)
                    return patch
    except Exception as exc:
        log_step_warning(logger, "GOV_LOOKUP", "Repair service lookup failed for %s: %s", patch_id, exc)

    return None


@router.get("/approved-corrections", response_model=List[CorrectionProposal])
async def get_approved_corrections(
    current_user: CurrentUser,
) -> List[CorrectionProposal]:
    """Retrieve APPROVED/STAGED/VERIFIED patches awaiting final promotion & activation."""
    require_governance_role(current_user)
    from app.graph.correction_patch_layer import PatchStatus
    patch_layer = get_correction_patch_layer()
    approved_patches = [
        p for p in patch_layer.get_all_patches()
        if (p.status.value if hasattr(p.status, "value") else str(p.status))
        in (PatchStatus.APPROVED.value, PatchStatus.STAGED.value, PatchStatus.VERIFIED.value)
    ]

    try:
        import httpx
        from app.config import get_settings
        repair_url = get_settings().repair_service_url
        if repair_url:
            from app.services.repair_service_auth import build_repair_service_headers
            async with httpx.AsyncClient(timeout=2.0) as client:
                resp = await client.get(
                    f"{repair_url}/api/patches/approved",
                    headers=build_repair_service_headers(["patch_read"]),
                )
                if resp.status_code == 200:
                    ms_patches = resp.json().get("patches", [])
                    local_ids = {p.patch_id for p in approved_patches}
                    for mp in ms_patches:
                        pid = mp.get("patch_id")
                        if pid and pid not in local_ids:
                            raw_st = mp.get("status", "APPROVED")
                            approved_patches.append(
                                CorrectionPatch(
                                    patch_id=pid,
                                    entity_id=mp.get("entity_id", "unknown"),
                                    attribute=mp.get("attribute", "general"),
                                    canonical_value=mp.get("canonical_value") or mp.get("original_value"),
                                    corrected_value=mp.get("corrected_value"),
                                    confidence=float(mp.get("confidence", 0.75)),
                                    provenance=mp.get("provenance", {}),
                                    status=PatchStatus(raw_st),
                                    approved=True,
                                    created_at=mp.get("created_at") or (datetime.utcnow().isoformat() + "Z"),
                                    approved_at=mp.get("approved_at"),
                                )
                            )
    except Exception as exc:
        log_step_warning(logger, "GOV_LIST", "Could not sync approved patches from repair service: %s", exc)

    fund_names_by_isin = {}
    try:
        from app.feedback.fund_name_matcher import get_fund_name_matcher
        matcher = get_fund_name_matcher()
        fund_names_by_isin = {f["isin"]: f["fund_name"] for f in matcher.fund_master}
    except Exception:
        logger.debug("Fund-name lookup for display failed", exc_info=True)

    return [_build_proposal_item(p, fund_names_by_isin) for p in approved_patches]


@router.get("/correction/{patch_id}", response_model=CorrectionProposal)
def get_correction_detail(
    patch_id: str,
    current_user: CurrentUser,
) -> CorrectionProposal:
    """Retrieve detailed metadata and evidence for a specific patch.

    SEC-02 FIX: Uses JWT-verified role from CurrentUser instead of X-User-Role header.

    Args:
        patch_id (str): Unique identifier of the patch.
        current_user: Authenticated user from JWT

    Returns:
        CorrectionProposal: Resulting CorrectionProposal instance.
    """
    require_governance_role(current_user)
    patch_layer = get_correction_patch_layer()
    patch = patch_layer.get_patch_by_id(patch_id)
    if not patch:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Correction patch {patch_id} not found"
        )

    fund_name = f"Fund {patch.entity_id}"
    try:
        from app.feedback.fund_name_matcher import get_fund_name_matcher
        matcher = get_fund_name_matcher()
        if patch.entity_id in matcher.isin_to_fund:
            fund_name = matcher.isin_to_fund[patch.entity_id]["fund_name"]
    except Exception:
        logger.debug("Fund-name lookup for display failed", exc_info=True)

    risk = assess_risk_level(patch.confidence, patch.canonical_value, patch.corrected_value)
    evidence = []
    if patch.provenance:
        evidence.append({
            "feedback_id": patch.provenance.get("feedback_id", "manual"),
            "source": patch.provenance.get("source", "User Feedback"),
            "actor_id": patch.provenance.get("actor_id", "analyst"),
            "recorded_at": patch.created_at
        })

    return CorrectionProposal(
        patch_id=patch.patch_id,
        entity_id=patch.entity_id,
        entity_name=fund_name,
        attribute=patch.attribute,
        current_value=str(patch.canonical_value),
        proposed_value=str(patch.corrected_value),
        confidence=patch.confidence,
        supporting_evidence=evidence,
        created_at=patch.created_at,
        expires_at=patch.expires_at,
        feedback_count=len(evidence),
        risk_level=risk
    )


def _extract_four_eyes_violation(patch: Any, current_user: CurrentUser) -> Optional[str]:
    """Return offending proposer identity if manual approval violates four-eyes policy, else None."""
    prov = getattr(patch, "provenance", None)
    if not isinstance(prov, dict):
        return None
    proposer_username = prov.get("proposer_username") or prov.get("actor_id")
    proposer_id = prov.get("proposer_id") or prov.get("user_id")

    curr_uname_norm = (current_user.username or "").strip().lower()
    curr_uid_norm = str(getattr(current_user, "user_id", None) or current_user.username or "").strip().lower()

    if proposer_username and str(proposer_username).strip().lower() == curr_uname_norm:
        return str(proposer_username)
    if proposer_id and str(proposer_id).strip().lower() == curr_uid_norm:
        return str(proposer_username or proposer_id)
    return None


@router.post("/approve/{patch_id}", response_model=Dict[str, Any])
async def approve_correction(
    patch_id: str,
    current_user: CurrentUser,
    payload: Optional[ApproveRejectIn] = None,
) -> Dict[str, Any]:
    """Approve correction patch: transitions to APPROVED state (PENDING→APPROVED).
    
    B01 FIX (G06): Approval and promotion are separate actions.
    - Approval: PENDING→APPROVED state transition (this endpoint)
    - Promotion: APPROVED→STAGED→VERIFIED→ACTIVE (via /promote endpoint)
    
    Approval does NOT write to canonical Neo4j graph or remove TTL.
    Promotion requires explicit state machine transitions with durable receipts.
    
    SEC-02 FIX: Uses JWT-verified role from CurrentUser instead of X-User-Role header.
    A04 FIX (C-07): Four-eyes enforcement - approver must differ from proposer.

    Args:
        patch_id (str): Unique identifier of the patch.
        payload (Optional[ApproveRejectIn]): Request or event payload.
        current_user: Authenticated user from JWT

    Returns:
        Dict[str, Any]: Dictionary containing result data or status.
        
    Raises:
        HTTPException(403): If proposer attempts to approve their own patch
    """
    require_approval_role(current_user)
    log_step_info(logger, "GOV_APPROVE", "Approve requested for %s by %s", patch_id, current_user.username)
    patch_layer = get_correction_patch_layer()
    patch = await _find_or_sync_patch(patch_id)
    if not patch:
        log_step_warning(logger, "GOV_APPROVE", "Approve failed: patch %s not found in any patch store", patch_id)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Patch {patch_id} not found"
        )
    log_step_info(logger, "GOV_APPROVE", "Patch %s found: %s.%s -> %s (status=%s, confidence=%s)", patch_id,
                  patch.entity_id, patch.attribute, patch.corrected_value,
                  getattr(patch.status, "value", patch.status), getattr(patch, "confidence", None))
    
    # A04: Four-eyes enforcement - approver cannot be proposer
    violating_proposer = _extract_four_eyes_violation(patch, current_user)
    if violating_proposer:
        logger.warning(
            "FOUR_EYES_VIOLATION: User %s attempted to approve their own patch %s",
            current_user.username,
            patch_id,
        )
        try:
            from app.validation.metrics import get_validation_metrics
            get_validation_metrics().record_four_eyes_violation()
        except Exception:
            _metric_notice("validation metrics")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Four-eyes policy violation: Cannot approve your own patch (proposed by {violating_proposer})",
        )

    # Sync path: Transition to APPROVED state only
    from app.graph.correction_patch_layer import PatchStatus
    base_prov = patch.provenance if isinstance(patch.provenance, dict) else {}
    patch.provenance = {**base_prov, "approver_username": current_user.username}
    patch.status = PatchStatus.APPROVED
    patch.approved_at = datetime.now(timezone.utc).isoformat() + "Z"
    patch.approved_by = current_user.username
    patch.approved = True  # Backward compatibility
    patch.expires_at = None  # Approval removes TTL

    await patch_layer._update_patch(patch_id, patch)
    success = True
    logger.info("APPROVED: Patch %s transitioned to APPROVED by %s", patch_id, current_user.username)

    # Sync approval to in-process amc_repair RepairEngine and repair microservice
    try:
        from app.adapters_config import get_repair_engine
        re_engine = get_repair_engine()
        ms_patch = await re_engine.patch_layer.get_patch(patch_id)
        if ms_patch:
            ms_patch.provenance = {**(ms_patch.provenance or {}), "approver_username": current_user.username}
            await re_engine.patch_layer.cache.set(re_engine.patch_layer._key(patch_id), ms_patch.to_dict())
            await re_engine.approve_correction(patch_id, actor=current_user.username)
    except Exception as re_exc:
        log_step_warning(logger, "GOV_APPROVE", "In-process repair engine did not record approval of %s: %s", patch_id, re_exc)

    if await _sync_approve_to_microservice(
        patch,
        current_user.username,
        tenant_id=getattr(current_user, "tenant_id", None),
    ):
        await patch_layer._update_patch(patch_id, patch)

    # Update matching RepairProposal status in SQLite if linked via response_id
    try:
        resp_id = patch.provenance.get("response_id") if isinstance(patch.provenance, dict) else None
        if resp_id:
            from app.core.database import SessionLocal
            with SessionLocal() as db_sess:
                prop = db_sess.query(RepairProposal).filter(RepairProposal.unified_record_ref == resp_id).first()
                if prop and prop.status == "pending":
                    prop.status = "approved"
                    prop.reviewed_by = current_user.username
                    prop.reviewed_at = datetime.utcnow().isoformat() + "Z"
                    db_sess.commit()
                    log_step_info(logger, "GOV_APPROVE", "Repair proposal %s marked approved", prop.proposal_id)
                elif not prop:
                    log_step_info(logger, "GOV_APPROVE", "No repair proposal linked to response %s", resp_id)
    except Exception as db_exc:
        log_step_warning(logger, "GOV_APPROVE", "Could not mark the repair proposal for %s approved: %s", patch_id, db_exc)

    comment = payload.comment if payload else None
    log_governance_audit("APPROVE", patch_id, current_user.username, {"comment": comment})

    return {
        "status": "approved",
        "patch_id": patch_id,
        "approved_by": current_user.username,
        "approved_at": datetime.utcnow().isoformat() + "Z",
        "comment": comment,
        "note": "Patch state machine transitioned to APPROVED. Use /promote endpoint to stage/verify/activate."
    }


@router.post("/reject/{patch_id}", response_model=Dict[str, Any])
async def reject_correction(
    patch_id: str,
    current_user: CurrentUser,
    payload: Optional[ApproveRejectIn] = None,
) -> Dict[str, Any]:
    """Reject correction patch: deletes patch from shadow graph.

    SEC-02 FIX: Uses JWT-verified role from CurrentUser instead of X-User-Role header.

    Args:
        patch_id (str): Unique identifier of the patch.
        payload (Optional[ApproveRejectIn]): Request or event payload.
        current_user: Authenticated user from JWT

    Returns:
        Dict[str, Any]: Dictionary containing result data or status.
    """
    require_approval_role(current_user)
    
    patch_layer = get_correction_patch_layer()
    patch = await _find_or_sync_patch(patch_id)
    if not patch:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Patch {patch_id} not found"
        )

    log_step_info(logger, "GOV_REJECT", "Reject requested for %s (%s.%s) by %s", patch_id, patch.entity_id,
                  patch.attribute, current_user.username)
    deleted = patch_layer.delete_patch(patch_id)
    if not deleted:
        log_step_error(logger, "GOV_REJECT", "Could not delete patch %s", patch_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to delete patch {patch_id}"
        )

    try:
        from app.adapters_config import get_repair_engine
        await get_repair_engine().reject_correction(patch_id, actor=current_user.username)
    except Exception as re_exc:
        log_step_warning(logger, "GOV_REJECT", "In-process repair engine did not record rejection of %s: %s", patch_id, re_exc)

    reason = payload.reason if payload else (payload.comment if payload else "Rejected by compliance officer")
    try:
        import httpx
        from app.config import get_settings
        repair_url = get_settings().repair_service_url
        if repair_url:
            from app.services.repair_service_auth import build_repair_user_headers
            headers = build_repair_user_headers(
                current_user.username,
                roles=["reviewer", "admin"],
                tenant_id=getattr(current_user, "tenant_id", None),
            )
            async with httpx.AsyncClient(timeout=3.0) as client:
                ms_res = await client.post(
                    f"{repair_url}/api/patches/{patch_id}/reject",
                    json={"reason": reason},
                    headers=headers,
                )
            if ms_res.status_code >= 400:
                log_step_warning(logger, "GOV_REJECT", "Repair service refused rejection of %s: HTTP %s %s",
                                 patch_id, ms_res.status_code, ms_res.text[:200])
    except Exception as ms_exc:
        log_step_warning(logger, "GOV_REJECT", "Could not sync rejection of %s to repair service: %s", patch_id, ms_exc)

    log_governance_audit("REJECT", patch_id, current_user.username, {"reason": reason})
    log_step_info(logger, "GOV_REJECT", "Patch %s rejected by %s (reason=%s)", patch_id, current_user.username, reason)

    return {
        "status": "rejected",
        "patch_id": patch_id,
        "rejected_by": current_user.username,
        "rejected_at": datetime.utcnow().isoformat() + "Z",
        "reason": reason
    }


@router.post("/batch-approve", response_model=Dict[str, Any])
async def batch_approve_corrections(
    payload: BatchApprovalIn,
    current_user: CurrentUser,
) -> Dict[str, Any]:
    """Batch process (approve or reject) multiple correction patches at once.

    SEC-02 FIX: Uses JWT-verified role from CurrentUser instead of X-User-Role header.
    A04 FIX (C-07): Four-eyes enforcement applied to each patch individually.

    Args:
        payload (BatchApprovalIn): Request or event payload.
        current_user: Authenticated user from JWT

    Returns:
        Dict[str, Any]: Dictionary containing result data or status.
    """
    require_approval_role(current_user)
    patch_layer = get_correction_patch_layer()
    succeeded = []
    failed = []
    four_eyes_violations = []

    current_user_id = getattr(current_user, 'user_id', None) or current_user.username
    log_step_info(logger, "GOV_BATCH", "Batch %s of %d patch(es) requested by %s", payload.action,
                  len(payload.patch_ids), current_user.username)

    for pid in payload.patch_ids:
        try:
            # A04: Check four-eyes for each patch before action
            patch = await _find_or_sync_patch(pid)
            if not patch:
                log_step_warning(logger, "GOV_BATCH", "Batch %s: patch %s not found", payload.action, pid)
                failed.append({"patch_id": pid, "reason": "Patch not found"})
                continue
            
            if payload.action == "approve":
                # Four-eyes check for approval
                violating_proposer = _extract_four_eyes_violation(patch, current_user)
                if violating_proposer:
                    four_eyes_violations.append({
                        "patch_id": pid,
                        "proposer": violating_proposer,
                        "reason": "Cannot approve own patch"
                    })
                    logger.warning(
                        "BATCH_FOUR_EYES_VIOLATION: User %s attempted to approve their own patch %s",
                        current_user.username,
                        pid
                    )
                    try:
                        from app.validation.metrics import get_validation_metrics
                        get_validation_metrics().record_four_eyes_violation()
                    except Exception:
                        _metric_notice("validation metrics")
                    continue
                
                from app.graph.correction_patch_layer import PatchStatus
                base_prov = patch.provenance if isinstance(patch.provenance, dict) else {}
                patch.provenance = {**base_prov, "approver_username": current_user.username}
                patch.status = PatchStatus.APPROVED
                patch.approved_at = datetime.now(timezone.utc).isoformat() + "Z"
                patch.approved_by = current_user.username
                patch.approved = True
                patch.expires_at = None

                await patch_layer._update_patch(pid, patch)
                try:
                    from app.adapters_config import get_repair_engine
                    await get_repair_engine().approve_correction(pid, actor=current_user.username)
                except Exception as re_exc:
                    log_step_warning(logger, "GOV_BATCH", "In-process repair engine did not record approval of %s: %s", pid, re_exc)
                if await _sync_approve_to_microservice(
                    patch,
                    current_user.username,
                    tenant_id=getattr(current_user, "tenant_id", None),
                ):
                    await patch_layer._update_patch(pid, patch)

                succeeded.append(pid)
                log_governance_audit("APPROVE_BATCH", pid, current_user.username, {"comment": payload.comment})
            elif payload.action == "reject":
                ok = patch_layer.delete_patch(pid)
                try:
                    from app.adapters_config import get_repair_engine
                    await get_repair_engine().reject_correction(pid, actor=current_user.username)
                except Exception as re_exc:
                    log_step_warning(logger, "GOV_BATCH", "In-process repair engine did not record rejection of %s: %s", pid, re_exc)
                try:
                    import httpx
                    from app.config import get_settings
                    repair_url = get_settings().repair_service_url
                    if repair_url:
                        from app.services.repair_service_auth import build_repair_user_headers
                        headers = build_repair_user_headers(
                            current_user.username,
                            roles=["reviewer", "admin"],
                            tenant_id=getattr(current_user, "tenant_id", None),
                        )
                        async with httpx.AsyncClient(timeout=3.0) as client:
                            ms_res = await client.post(
                                f"{repair_url}/api/patches/{pid}/reject",
                                json={"reason": payload.comment or "Batch rejected"},
                                headers=headers,
                            )
                        if ms_res.status_code >= 400:
                            log_step_warning(logger, "GOV_BATCH", "Repair service refused rejection of %s: HTTP %s",
                                             pid, ms_res.status_code)
                except Exception as ms_exc:
                    log_step_warning(logger, "GOV_BATCH", "Could not sync rejection of %s to repair service: %s", pid, ms_exc)
                if ok:
                    succeeded.append(pid)
                    log_governance_audit("REJECT_BATCH", pid, current_user.username, {"comment": payload.comment})
                else:
                    failed.append({"patch_id": pid, "reason": "Deletion failed"})
        except Exception as exc:
            log_step_error(logger, "GOV_BATCH", "Batch %s failed on %s: %s", payload.action, pid, exc, exc_info=True)
            failed.append({"patch_id": pid, "reason": str(exc)})

    log_step_info(logger, "GOV_BATCH", "Batch %s done: %d succeeded, %d failed, %d four-eyes violations",
                  payload.action, len(succeeded), len(failed), len(four_eyes_violations))
    return {
        "action": payload.action,
        "total": len(payload.patch_ids),
        "succeeded_count": len(succeeded),
        "failed_count": len(failed),
        "four_eyes_violations_count": len(four_eyes_violations),
        "succeeded": succeeded,
        "failed": failed,
        "four_eyes_violations": four_eyes_violations
    }


class GovernanceBatchIn(BaseModel):
    auto_approve_threshold: float = Field(default=0.95, ge=0.0, le=1.0)
    max_risk_level: str = Field(default="LOW", pattern="^(LOW|MEDIUM|HIGH)$")
    dry_run: bool = False


@router.post("/run-batch", response_model=Dict[str, Any])
async def run_governance_batch(
    current_user: CurrentUser,
    payload: Optional[GovernanceBatchIn] = None,
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Run automated governance batch processor.

    When repair_auto_approve_enabled is True, auto-approves (and activates in off mode)
    pending patches with confidence > max(0.95, auto_approve_threshold) and LOW risk.
    All other patches remain flagged for explicit human review.
    """
    require_approval_role(current_user)
    from app.config import get_settings

    settings = get_settings()
    requested_threshold = payload.auto_approve_threshold if payload else settings.repair_confidence_threshold
    threshold = max(0.95, float(requested_threshold), float(settings.repair_confidence_threshold))
    max_risk = payload.max_risk_level if payload else "LOW"
    dry_run = payload.dry_run if payload else False
    auto_enabled = bool(getattr(settings, "repair_auto_approve_enabled", False))

    patch_layer = get_correction_patch_layer()
    pending = list(patch_layer.get_all_pending())

    # Synchronize any pending corrections from the repair microservice into local patch layer
    try:
        repair_url = getattr(settings, "repair_service_url", None)
        if repair_url:
            import httpx
            from app.services.repair_service_auth import build_repair_service_headers
            async with httpx.AsyncClient(timeout=2.0) as client:
                resp = await client.get(
                    f"{repair_url}/api/patches/pending",
                    headers=build_repair_service_headers(["patch_read"]),
                )
                if resp.status_code == 200:
                    m_patches = resp.json().get("patches", [])
                    for mp in m_patches:
                        pid = mp.get("patch_id")
                        if pid and not any(p.patch_id == pid for p in pending) and not mp.get("approved"):
                            cp = CorrectionPatch(
                                patch_id=pid,
                                entity_id=mp.get("entity_id", "unknown"),
                                attribute=mp.get("attribute", "general"),
                                canonical_value=mp.get("canonical_value") or mp.get("original_value"),
                                corrected_value=mp.get("corrected_value"),
                                confidence=float(mp.get("confidence", 0.75)),
                                provenance=mp.get("provenance", {}),
                                approved=False,
                                created_at=mp.get("created_at") or (datetime.now(timezone.utc).isoformat()),
                                expires_at=mp.get("expires_at"),
                            )
                            pending.append(cp)
                            if not patch_layer.get_patch_by_id(pid):
                                await patch_layer._update_patch(pid, cp)
    except Exception as exc:
        log_step_warning(logger, "GOV_RUN_BATCH", "Could not sync patches from repair service before the batch: %s", exc)

    total_evaluated = len(pending)
    if not auto_enabled:
        logger.warning(
            "REP-01 COMPLIANCE: run_governance_batch invoked while repair_auto_approve_enabled=False."
        )
        recommended_for_approval: List[str] = []
        recommended_for_rejection: List[str] = []
        requires_detailed_review: List[str] = []
        for patch in pending:
            risk = assess_risk_level(patch.confidence, patch.canonical_value, patch.corrected_value)
            risk_acceptable = (risk == "LOW") if max_risk == "LOW" else (risk in ("LOW", "MEDIUM"))
            if patch.confidence > threshold and risk_acceptable:
                recommended_for_approval.append(patch.patch_id)
            elif patch.confidence < 0.50:
                recommended_for_rejection.append(patch.patch_id)
            else:
                requires_detailed_review.append(patch.patch_id)
        return {
            "status": "review_categorization_completed",
            "message": "REP-01 COMPLIANCE: Auto-approval disabled. Use /batch-approve to approve recommended patches.",
            "total_evaluated": total_evaluated,
            "recommended_for_approval": len(recommended_for_approval),
            "recommended_for_rejection": len(recommended_for_rejection),
            "requires_detailed_review": len(requires_detailed_review),
            "recommended_approval_patches": recommended_for_approval,
            "recommended_rejection_patches": recommended_for_rejection,
            "detailed_review_patches": requires_detailed_review,
            "dry_run": dry_run,
            "threshold_used": threshold,
            "max_risk_level": max_risk,
            "categorized_by": current_user.username,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    approved_patches: List[str] = []
    activated_patches: List[str] = []
    recommended_for_rejection = []
    needs_review_patches: List[str] = []

    for patch in pending:
        src = patch.provenance.get("extraction_method") if isinstance(patch.provenance, dict) else None
        eligible, risk, gate_details = is_auto_approve_eligible(
            patch.confidence,
            patch.canonical_value,
            patch.corrected_value,
            threshold=threshold,
            source=src,
            provenance=patch.provenance,
        )
        if not eligible:
            logger.info(
                "AUTO_APPROVAL_BLOCKED: patch_id=%s, reasons=%s",
                patch.patch_id,
                gate_details["rejection_reasons"],
            )
            try:
                from app.validation.metrics import get_validation_metrics
                get_validation_metrics().record_auto_approval_blocked(
                    gate_details["rejection_reasons"]
                )
            except Exception:
                _metric_notice("validation metrics")
        if eligible:
            if dry_run:
                approved_patches.append(patch.patch_id)
                continue
            outcome = await apply_auto_approval_to_patch(
                patch_layer,
                patch,
                actor="auto_governance_batch",
                receipt_mode="governance_auto_batch",
            )
            if outcome.get("approved"):
                approved_patches.append(patch.patch_id)
                if outcome.get("activated"):
                    activated_patches.append(patch.patch_id)
                resp_id = patch.provenance.get("response_id") if isinstance(patch.provenance, dict) else None
                if resp_id and db is not None:
                    try:
                        prop = db.query(RepairProposal).filter(
                            RepairProposal.unified_record_ref == resp_id
                        ).first()
                        if prop and getattr(prop, "status", None) == "pending":
                            now_iso = datetime.now(timezone.utc).isoformat()
                            prop.status = "applied" if outcome.get("activated") else "approved"
                            prop.reviewed_by = "auto_governance_batch"
                            prop.reviewed_at = now_iso
                            if outcome.get("activated"):
                                prop.applied_at = now_iso
                            db.commit()
                    except Exception as db_exc:
                        log_step_warning(logger, "GOV_RUN_BATCH", "Could not mark the repair proposal approved during the batch: %s", db_exc)
            else:
                needs_review_patches.append(patch.patch_id)
        else:
            needs_review_patches.append(patch.patch_id)
            if patch.confidence < 0.50:
                recommended_for_rejection.append(patch.patch_id)

    return {
        "status": "completed",
        "message": (
            f"Auto-approved {len(approved_patches)} patch(es) with confidence > {threshold:.2f} and LOW risk; "
            f"{len(needs_review_patches)} require manual review."
        ),
        "total_evaluated": total_evaluated,
        "approved": len(approved_patches),
        "activated": len(activated_patches),
        "needs_review": len(needs_review_patches),
        "approved_patches": approved_patches,
        "activated_patches": activated_patches,
        "needs_review_patches": needs_review_patches,
        "recommended_for_rejection": len(recommended_for_rejection),
        "recommended_rejection_patches": recommended_for_rejection,
        "dry_run": dry_run,
        "threshold_used": threshold,
        "max_risk_level": "LOW",
        "processed_by": current_user.username,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


class ProposalReviewIn(BaseModel):
    action: str = Field(..., pattern="^(approve|reject)$")
    comment: Optional[str] = None


@router.post("/promote", response_model=Dict[str, Any])
async def promote_approved_proposals(
    current_user: CurrentUser,
    batch_id: Optional[str] = None,
    proposal_id: Optional[str] = None,
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Apply approved repair proposals to canonical Neo4j graph and vector stores.

    SEC-02 FIX: Uses JWT-verified role instead of X-User-Role header.
    A02 FIX: Made async and properly awaits PromotionService.apply_approved_proposals().

    Args:
        batch_id (Optional[str]): Unique identifier of the batch.
        proposal_id (Optional[str]): Unique identifier of the proposal.
        current_user: Authenticated user from JWT
        db (Session): Database session instance.

    Returns:
        Dict[str, Any]: Dictionary containing result data or status.
    """
    require_approval_role(current_user)
    # W31_DISABLE_LEGACY_DIRECT_PROMOTE: direct Neo4j promotion has no v2
    # durable journal or active-receipt binding and must be unreachable.
    from amc_publication.vector_bridge28 import verified_mode
    if verified_mode() == 'enforce':
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail='Legacy direct promotion disabled; use reviewed v2 publication',
        )
    service = PromotionService(db=db)
    try:
        result = await service.apply_approved_proposals(batch_id=batch_id, proposal_id=proposal_id, db=db)
        return {"status": "success", "result": result}
    except Exception as exc:
        logger.error("Promotion failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Promotion failed: {str(exc)}"
        )


@router.post("/promote/{patch_id}", response_model=Dict[str, Any])
async def promote_patch_direct(
    patch_id: str,
    current_user: CurrentUser,
    payload: Optional[ApproveRejectIn] = None,
) -> Dict[str, Any]:
    """Directly promote a single patch using state machine (PENDING→APPROVED→STAGED→VERIFIED→ACTIVE).

    R06 FIX: Uses state machine transitions instead of direct promote_to_permanent bypass.
    Approval must be done separately via /governance/approve/{patch_id} first.

    Args:
        patch_id (str): Unique identifier of the patch.
        payload (Optional[ApproveRejectIn]): Request or event payload.
        current_user: Authenticated user from JWT

    Returns:
        Dict[str, Any]: Dictionary containing result data or status.
        
    Raises:
        HTTPException(403): If patch not yet approved or self-promotion attempted
    """
    require_approval_role(current_user)
    log_step_info(logger, "GOV_PROMOTE", "Promote requested for %s by %s", patch_id, current_user.username)
    patch_layer = get_correction_patch_layer()
    
    patch = await _find_or_sync_patch(patch_id)
    if not patch:
        log_step_warning(logger, "GOV_PROMOTE", "Promote failed: patch %s not found in any patch store", patch_id)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Patch {patch_id} not found"
        )
    
    # R06 FIX: Validate state machine transitions
    # Must be at least APPROVED before promotion
    current_status = patch.status if hasattr(patch, 'status') else 'APPROVED'
    if isinstance(current_status, str):
        from app.graph.correction_patch_layer import PatchStatus
        current_status = PatchStatus(current_status)
    
    # R06: Only allow promotion from APPROVED, STAGED, or VERIFIED states
    if current_status not in [PatchStatus.APPROVED, PatchStatus.STAGED, PatchStatus.VERIFIED]:
        log_step_warning(logger, "GOV_PROMOTE", "Promote refused for %s: status is %s (needs APPROVED, STAGED or VERIFIED)",
                         patch_id, getattr(current_status, "value", current_status))
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot promote patch in {current_status} status. Must be APPROVED, STAGED, or VERIFIED first."
        )
    log_step_info(logger, "GOV_PROMOTE", "Patch %s: %s.%s -> %s, status=%s, approved by %s", patch_id, patch.entity_id,
                  patch.attribute, patch.corrected_value, current_status.value,
                  (patch.provenance or {}).get("approver_username") if isinstance(patch.provenance, dict) else None)
    
    # A04: Four-eyes for promotion - verify approver differs from promoter
    if hasattr(patch, 'provenance') and patch.provenance:
        approver_username = patch.provenance.get("approver_username")
        proposer_username = patch.provenance.get("proposer_username") or patch.provenance.get("actor_id")
        
        if proposer_username and proposer_username == current_user.username:
            logger.warning(
                "PROMOTION_FOUR_EYES: User %s promoting their own proposed patch %s (approved by %s)",
                current_user.username,
                patch_id,
                approver_username or "unknown"
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Four-eyes policy violation: Promoter cannot be the original proposer"
            )

    import os
    from amc_publication.vector_bridge28 import verified_mode
    has_signed_corpus = bool(
        os.getenv("AMC_PUBLICATION_CORPUS_SNAPSHOT")
        and os.getenv("AMC_PUBLICATION_CORPUS_SIGNING_KEY")
        and os.getenv("AMC_PUBLICATION_SOURCE_CATALOG")
    )

    if verified_mode() == "enforce" or has_signed_corpus:
        # W25_TRUSTED_APPROVAL_ADAPTER: existing journal + reviewed signed corpus.
        try:
            from app.core.database import SessionLocal
            from amc_publication.approval_catalog26 import queue_from_environment_26 as queue_from_environment
            work_id = queue_from_environment(sessions=SessionLocal, patch=patch, actor=current_user)
        except Exception as exc:
            logger.error("Publication prerequisites failed for %s: %s", patch_id, exc)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Verified publication prerequisites unavailable; no job queued",
            ) from exc

        log_governance_audit("PROMOTE_QUEUED", patch_id, current_user.username,
                             {"work_id": work_id})
        log_step_info(logger, "GOV_PROMOTE", "Patch %s queued for verified publication (work_id=%s)", patch_id, work_id)

        from fastapi.responses import JSONResponse
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content={
                "message": "Publication intent queued. Worker will verify graph/vector effects.",
                "work_id": work_id,
                "status_url": f"/api/publication/status/{work_id}",
            },
        )

    # Local/development promotion path (AMC_VERIFIED_SERVING_MODE=off, no signed corpus snapshot)
    # Execute full state machine lifecycle: APPROVED -> STAGED -> VERIFIED -> ACTIVE
    import uuid as _uuid
    now_iso = datetime.now(timezone.utc).isoformat()
    receipt = {
        "receipt_id": f"rcpt_{_uuid.uuid4().hex[:12]}",
        "patch_id": patch_id,
        "promoted_by": current_user.username,
        "approved_by": (patch.provenance or {}).get("approver_username") or getattr(patch, "approved_by", None),
        "verified_at": now_iso,
        "status": "VERIFIED",
        "mode": "governance_local_promotion",
    }

    from app.graph.correction_patch_layer import PatchStatus
    if current_status == PatchStatus.APPROVED:
        if not await patch_layer.stage_patch(patch_id, receipt=receipt):
            log_step_error(logger, "GOV_PROMOTE", "Could not stage patch %s", patch_id)
            raise HTTPException(status_code=500, detail=f"Failed to stage patch {patch_id}")
        current_status = PatchStatus.STAGED
    if current_status == PatchStatus.STAGED:
        if not await patch_layer.verify_patch(patch_id, receipt=receipt):
            log_step_error(logger, "GOV_PROMOTE", "Could not verify patch %s", patch_id)
            raise HTTPException(status_code=500, detail=f"Failed to verify patch {patch_id}")
        current_status = PatchStatus.VERIFIED
    if current_status == PatchStatus.VERIFIED:
        if not await patch_layer.activate_patch(patch_id, receipt=receipt):
            log_step_error(logger, "GOV_PROMOTE", "Could not activate patch %s", patch_id)
            raise HTTPException(status_code=500, detail=f"Failed to activate patch {patch_id}")
    log_step_info(logger, "GOV_PROMOTE", "Patch %s is ACTIVE (receipt=%s)", patch_id, receipt["receipt_id"])

    # Sync promotion through in-process amc_repair RepairEngine
    try:
        from app.adapters_config import get_repair_engine
        re_engine = get_repair_engine()
        ms_p = await re_engine.patch_layer.get_patch(patch_id)
        if not ms_p:
            await re_engine.add_correction(
                entity_id=patch.entity_id,
                attribute=patch.attribute,
                canonical_value=patch.canonical_value,
                corrected_value=patch.corrected_value,
                confidence=patch.confidence,
                provenance=patch.provenance or {},
                approved=False,
                patch_id=patch_id,
                entity_name=(patch.provenance or {}).get("entity_name"),
            )
            await re_engine.approve_correction(patch_id, actor=(patch.provenance or {}).get("approver_username") or current_user.username)
        await re_engine.promote_patch(patch_id, actor=current_user.username, receipt=receipt)
        log_step_info(logger, "GOV_PROMOTE", "In-process repair engine recorded promotion of %s", patch_id)
    except Exception as re_exc:
        log_step_warning(logger, "GOV_PROMOTE", "In-process repair engine did not record promotion of %s: %s", patch_id, re_exc)

    # Sync promotion to repair microservice (port 8002)
    await _sync_promote_to_microservice(
        patch,
        current_user.username,
        tenant_id=getattr(current_user, "tenant_id", None),
    )

    # Update DB records (RepairProposal, UnifiedEvaluationRecord, FeedbackIssue)
    resolved_issue_id = None
    try:
        from app.core.database import SessionLocal
        from app.schemas.response_feedback_table import ResponseFeedback
        from app.schemas.unified_evaluation_records_table import UnifiedEvaluationRecord
        from app.schemas.feedback_issues_table import IssueStatus
        from app.feedback.repair_linkage import RepairLinkageService
        from app.feedback.intent_matcher import clear_pending_feedback_cache
        from app.feedback.feedback_cache import get_feedback_cache
        from app.feedback.issue_matcher import get_issue_matcher

        resp_id = patch.provenance.get("response_id") if isinstance(patch.provenance, dict) else None
        fb_id = patch.provenance.get("feedback_id") if isinstance(patch.provenance, dict) else None
        with SessionLocal() as db_sess:
            if resp_id:
                prop = db_sess.query(RepairProposal).filter(RepairProposal.unified_record_ref == resp_id).first()
                if prop:
                    prop.status = "applied"
                    prop.applied_at = now_iso
                    if not prop.reviewed_by:
                        prop.reviewed_by = current_user.username
                        prop.reviewed_at = now_iso
                    log_step_info(logger, "GOV_PROMOTE", "Repair proposal %s marked applied", prop.proposal_id)
                else:
                    log_step_info(logger, "GOV_PROMOTE", "No repair proposal linked to response %s", resp_id)
                uer = db_sess.query(UnifiedEvaluationRecord).filter(UnifiedEvaluationRecord.response_id == resp_id).first()
                if uer:
                    uer.lifecycle_status = "resolved"
                    uer.updated_at = now_iso

            fb_row = None
            if fb_id and fb_id != "manual":
                fb_row = db_sess.query(ResponseFeedback).filter(ResponseFeedback.feedback_id == fb_id).first()
            if not fb_row and resp_id:
                fb_row = db_sess.query(ResponseFeedback).filter(ResponseFeedback.response_id == resp_id).first()

            if fb_row and fb_row.issue_id:
                resolved_issue_id = fb_row.issue_id
                RepairLinkageService().transition_issue_status(
                    db=db_sess,
                    issue_id=resolved_issue_id,
                    new_status=IssueStatus.RESOLVED.value,
                    resolution_notes=f"Promoted and activated patch {patch_id} ({patch.entity_id}.{patch.attribute} = {patch.corrected_value}).",
                    actor_id=current_user.username,
                    repair_task_id=patch_id,
                )
                get_feedback_cache().invalidate_issue(resolved_issue_id)
                get_issue_matcher().sync_open_issues(db_sess)
                log_step_info(logger, "GOV_PROMOTE", "Feedback issue %s marked RESOLVED by patch %s", resolved_issue_id, patch_id)
            else:
                log_step_info(logger, "GOV_PROMOTE", "No feedback issue linked to patch %s (feedback_id=%s, response_id=%s)",
                              patch_id, fb_id, resp_id)
            db_sess.commit()
    except Exception as db_exc:
        log_step_error(logger, "GOV_PROMOTE", "Patch %s is ACTIVE but the proposal/issue records were not updated: %s",
                       patch_id, db_exc, exc_info=True)

    # Clear all retrieval/feedback caches so the very next query uses the ACTIVE patch
    _clear_serving_caches(patch_id, "GOV_PROMOTE")

    log_governance_audit("PROMOTE_ACTIVE", patch_id, current_user.username, receipt)
    log_step_info(logger, "GOV_PROMOTE", "Promotion of %s complete; issue resolved=%s", patch_id, resolved_issue_id)

    return {
        "status": "active",
        "promoted": True,
        "patch_id": patch_id,
        "promoted_by": current_user.username,
        "activated_at": now_iso,
        "receipt": receipt,
        "issue_resolved": resolved_issue_id,
        "message": f"Patch {patch_id} promoted and activated. Subsequent queries will reflect this correction.",
    }


async def _execute_graph_mutation_with_verification(patch_id: str, neo4j_session: Any) -> Dict[str, Any]:
    """Execute graph mutation and verify with readback.
    
    R06: Returns receipt with preimage, postimage, and verification status.
    """
    patch_layer = get_correction_patch_layer()
    patch = await patch_layer.get_patch(patch_id)
    if not patch:
        raise ValueError(f"Patch {patch_id} not found for graph mutation")
    
    preimage = {
        "entity_id": patch.entity_id,
        "attribute": patch.attribute,
        "original_value": str(patch.canonical_value) if hasattr(patch, 'canonical_value') else None
    }
    
    # Execute actual Neo4j mutation if session available
    if neo4j_session:
        try:
            # Execute the mutation
            neo4j_session.run(
                """
                MATCH (e) WHERE (e.dedup_key = $entity_id OR e.isin = $entity_id OR e.id = $entity_id)
                SET e.{attribute} = $new_value
                """.format(attribute=patch.attribute.replace(".", "\\.")),
                parameters={
                    "entity_id": patch.entity_id,
                    "new_value": str(patch.corrected_value)
                }
            )
            
            # Read back to verify
            result = neo4j_session.run(
                """
                MATCH (e) WHERE (e.dedup_key = $entity_id OR e.isin = $entity_id OR e.id = $entity_id)
                RETURN e.{attribute} as value
                """.format(attribute=patch.attribute.replace(".", "\\.")),
                parameters={"entity_id": patch.entity_id}
            )
            record = result.single()
            postimage_value = str(record["value"]) if record else None
            
            postimage = {
                "entity_id": patch.entity_id,
                "attribute": patch.attribute,
                "new_value": postimage_value
            }
            
            # Verify match
            if postimage_value != str(patch.corrected_value):
                raise ValueError(f"Readback verification failed: expected {patch.corrected_value}, got {postimage_value}")
            
            return {
                "type": "graph_mutation",
                "patch_id": patch_id,
                "preimage": preimage,
                "postimage": postimage,
                "verified": True,
                "timestamp": datetime.now(timezone.utc).isoformat()
            }
        except Exception as exc:
            logger.error("Graph mutation or verification failed: %s", exc)
            raise
    else:
        # No Neo4j session - fail closed
        raise ValueError("Neo4j session not available for graph mutation verification")


@router.get("/proposals", response_model=List[Dict[str, Any]])
def list_repair_proposals(
    current_user: CurrentUser,
    status_filter: Optional[str] = None,
    proposal_type: Optional[str] = None,
    limit: int = 50,
    db: Session = Depends(get_db),
) -> List[Dict[str, Any]]:
    """List repair proposals from the repair proposal queue.

    SEC-02 FIX: Uses JWT-verified role instead of X-User-Role header.

    Args:
        status_filter (Optional[str]): The status filter.
        proposal_type (Optional[str]): The proposal type.
        limit (int): Maximum number of records to return.
        current_user: Authenticated user from JWT
        db (Session): Database session instance.

    Returns:
        List[Dict[str, Any]]: List of resulting items or records.
    """
    require_governance_role(current_user)
    query = db.query(RepairProposal)
    if status_filter:
        query = query.filter(RepairProposal.status == status_filter)
    if proposal_type:
        query = query.filter(RepairProposal.proposal_type == proposal_type)
    proposals = query.order_by(RepairProposal.created_at.desc()).limit(limit).all()
    return [
        {
            "proposal_id": p.proposal_id,
            "unified_record_ref": p.unified_record_ref,
            "proposal_type": p.proposal_type,
            "entity_id": p.entity_id,
            "attribute": p.attribute,
            "mutation_cypher": p.mutation_cypher,
            "affected_nodes": p.affected_nodes,
            "document_ids": p.document_ids,
            "reindex_required": p.reindex_required,
            "confidence": p.confidence,
            "status": p.status,
            "created_at": p.created_at,
            "reviewed_at": p.reviewed_at,
            "reviewed_by": p.reviewed_by,
            "applied_at": p.applied_at,
            "regression_score": p.regression_score,
        }
        for p in proposals
    ]


@router.post("/proposals/{proposal_id}/review", response_model=Dict[str, Any])
def review_repair_proposal(
    proposal_id: str,
    payload: ProposalReviewIn,
    current_user: CurrentUser,
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """Review, approve, or reject a repair proposal.

    SEC-02 FIX: Uses JWT-verified role instead of X-User-Role header.
    A07 FIX: Four-eyes enforcement - proposer and reviewer/approver must be different users.
    A07 FIX: Does NOT directly promote to permanent status - approval is separate from promotion.
    R03 FIX: Use separate review fields instead of invalid 'reviewed_approved' status.

    Args:
        proposal_id (str): Unique identifier of the proposal.
        payload (ProposalReviewIn): Request or event payload.
        current_user: Authenticated user from JWT
        db (Session): Database session instance.

    Returns:
        Dict[str, Any]: Dictionary containing result data or status.
    """
    require_approval_role(current_user)
    proposal = db.query(RepairProposal).filter(RepairProposal.proposal_id == proposal_id).first()
    if not proposal:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Proposal {proposal_id} not found"
        )
    
    # A07: Four-eyes enforcement - reviewer cannot be proposer
    proposer_username = getattr(proposal, 'created_by', None) or getattr(proposal, 'proposed_by', None)
    current_user_id = getattr(current_user, 'user_id', None) or current_user.username
    
    if proposer_username and proposer_username == current_user.username:
        logger.warning(
            "FOUR_EYES_VIOLATION: User %s attempted to review their own proposal %s",
            current_user.username,
            proposal_id
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Four-eyes policy violation: Cannot review your own proposal (proposed by {proposer_username})"
        )
    
    # R03 FIX: Use separate review fields instead of invalid 'reviewed_approved' status
    # The status field must remain one of: 'pending', 'approved', 'rejected', 'applied', 'rolled_back'
    # Review tracking is stored in: reviewed_at, reviewed_by, review_action
    
    if payload.action == "approve":
        proposal.status = "approved"
        logger.info(
            "APPROVED: Proposal %s marked as approved by %s",
            proposal_id, current_user.username
        )
    else:
        proposal.status = "rejected"
        logger.info(
            "Proposal %s marked as rejected by %s",
            proposal_id, current_user.username
        )
    
    proposal.reviewed_at = datetime.utcnow().isoformat() + "Z"
    proposal.reviewed_by = current_user.username
    db.commit()
    return {
        "status": proposal.status,
        "proposal_id": proposal_id,
        "reviewed_by": proposal.reviewed_by,
        "reviewed_at": proposal.reviewed_at,
        "note": "Review recorded. Proposal status updated. Promotion via /promote endpoint."
    }


@router.get("/mutations", response_model=List[Dict[str, Any]])
def list_graph_mutations(
    current_user: CurrentUser,
    limit: int = 50,
    db: Session = Depends(get_db),
) -> List[Dict[str, Any]]:
    """List historical graph mutations applied to Neo4j.

    SEC-02 FIX: Uses JWT-verified role instead of X-User-Role header.

    Args:
        limit (int): Maximum number of records to return.
        current_user: Authenticated user from JWT
        db (Session): Database session instance.

    Returns:
        List[Dict[str, Any]]: List of resulting items or records.
    """
    require_governance_role(current_user)
    mutations = db.query(GraphMutation).order_by(GraphMutation.applied_at.desc()).limit(limit).all()
    return [
        {
            "mutation_id": m.mutation_id,
            "proposal_id": m.proposal_id,
            "mutation_cypher": m.mutation_cypher,
            "affected_nodes": m.affected_nodes,
            "applied_at": m.applied_at,
            "applied_by": m.applied_by,
            "success": m.success,
            "error": m.error,
        }
        for m in mutations
    ]
