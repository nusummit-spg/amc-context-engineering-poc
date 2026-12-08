"""
FastAPI server for Repair Engine Service.
Standalone microservice for correction management and governance.
"""
import logging
import os
from typing import Dict, List, Optional, Any
from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException, Query, Depends
from pydantic import BaseModel

from . import RepairEngine, RepairConfig
from .adapters.cache import RedisAdapter, MemoryCacheAdapter, MemoryAdapter
from .adapters.graph import Neo4jAdapter, MemoryGraphAdapter
from .logging import (
    setup_repair_logging,
    get_repair_logger,
    log_step_info,
    log_step_warning,
    log_step_error,
    log_step_debug,
)
from .auth import (
    get_current_user,
    require_approver,
    require_promoter,
    RepairUser
)

# Configure logging
setup_repair_logging()
logger = get_repair_logger("server")

# Create FastAPI app
app = FastAPI(
    title="AMC Repair Engine Service",
    description="Microservice for correction patches and governance",
    version="0.1.0"
)

# Global repair engine instance
_repair_engine: Optional[RepairEngine] = None


def get_repair_engine() -> RepairEngine:
    """Get or create repair engine singleton.

    Returns:
        RepairEngine: Resulting RepairEngine instance.
    """
    global _repair_engine
    
    if _repair_engine is None:
        # Configure from environment
        config = RepairConfig(
            patch_ttl_days=int(os.getenv("PATCH_TTL_DAYS", "7")),
            use_redis=os.getenv("USE_REDIS", "false").lower() == "true",
            redis_host=os.getenv("REDIS_HOST", "localhost"),
            redis_port=int(os.getenv("REDIS_PORT", "6379")),
            enable_tier1_rules=True,
            governance_schedule=os.getenv("GOVERNANCE_SCHEDULE", "0 9 * * FRI"),
            auto_approve_enabled=os.getenv("REPAIR_AUTO_APPROVE_ENABLED", os.getenv("AUTO_APPROVE_ENABLED", "true")).lower() in ("1", "true", "yes"),
            auto_approve_confidence=float(os.getenv("REPAIR_CONFIDENCE_THRESHOLD", os.getenv("AUTO_APPROVE_THRESHOLD", "0.98"))),
            require_human_approval=os.getenv("REPAIR_REQUIRE_HUMAN_APPROVAL", "true").lower() in ("1", "true", "yes"),
            require_four_eyes=os.getenv("REPAIR_REQUIRE_FOUR_EYES", "true").lower() in ("1", "true", "yes"),
        )
        
        # Cache adapter
        if config.use_redis:
            try:
                cache_adapter = RedisAdapter(
                    host=config.redis_host,
                    port=config.redis_port
                )
                logger.info(f"Using Redis cache: {config.redis_host}:{config.redis_port}")
            except Exception as exc:
                logger.warning(f"Redis connection failed: {exc}, using in-memory")
                cache_adapter = MemoryCacheAdapter()
        else:
            cache_adapter = MemoryCacheAdapter()
            logger.info("Using in-memory cache")
        
        # Graph adapter
        neo4j_uri = os.getenv("NEO4J_URI", "bolt://localhost:7687")
        neo4j_user = os.getenv("NEO4J_USER", "neo4j")
        neo4j_password = os.getenv("NEO4J_PASSWORD", "password")
        
        graph_adapter = Neo4jAdapter(
            uri=neo4j_uri,
            user=neo4j_user,
            password=neo4j_password
        )
        
        _repair_engine = RepairEngine(
            config=config,
            cache_adapter=cache_adapter,
            graph_adapter=graph_adapter
        )
        
        logger.info("Repair engine initialized")
    
    return _repair_engine


# ── Request/Response Models ───────────────────────────────────

class CreatePatchRequest(BaseModel):
    patch_id: Optional[str] = None
    entity_id: Optional[str] = "unknown_entity"
    entity_name: Optional[str] = None
    attribute: Optional[str] = "general"
    canonical_value: Any = None
    corrected_value: Any = None
    confidence: float = 1.0
    provenance: Dict[str, Any] = {}
    approved: bool = False


class BatchApproveRequest(BaseModel):
    patch_ids: List[str]


class RejectPatchRequest(BaseModel):
    reason: Optional[str] = None


class GovernanceBatchRequest(BaseModel):
    auto_approve_threshold: Optional[float] = None


class ClearPatchesRequest(BaseModel):
    patch_ids: Optional[List[str]] = None
    username: Optional[str] = None


# ── API Endpoints ─────────────────────────────────────────────

@app.get("/api/health")
async def health_check():
    """Health check endpoint.

    Returns:
        Result of the operation.
    """
    return {
        "status": "healthy",
        "service": "repair-engine",
        "version": "0.1.0",
        "timestamp": datetime.now(timezone.utc).isoformat()
    }


@app.on_event("startup")
async def startup_event():
    """Startup event.
    """
    log_step_info(logger, "SERVER_STARTUP", "AMC Repair Engine Service initialized on port %s", os.getenv("PORT", "8002"))


@app.post("/api/patches")
async def create_patch(
    request: CreatePatchRequest,
    user: RepairUser = Depends(get_current_user)
):
    """Create a correction patch.
    
    **Authentication Required**: Bearer JWT token with patch creation permissions.

    Args:
        request (CreatePatchRequest): FastAPI request instance.
        user (RepairUser): Authenticated user from JWT token.

    Returns:
        Result of the operation.
    """
    try:
        log_step_info(
            logger,
            "PATCH_CREATE_REQUEST",
            "Creating patch for entity=%s attr=%s corrected=%s (approved=%s) by user=%s (tenant=%s)",
            request.entity_id,
            request.attribute,
            request.corrected_value,
            request.approved,
            user.username,
            user.tenant_id or "default"
        )
        engine = get_repair_engine()
        
        # REP-01 / REP-03: Client cannot self-approve patches at creation time
        if request.approved:
            log_step_info(
                logger,
                "PATCH_AUTO_APPROVE_REJECTED",
                "User %s submitted approved=True for patch on entity %s; forcing approved=False per REP-01 policy",
                user.username,
                request.entity_id
            )

        # Add proposer identity to provenance (preserve human actor when submitted via trusted service)
        provenance = dict(request.provenance or {})
        human_proposer = provenance.get("proposer_username") or provenance.get("actor_id")
        if user.is_service:
            provenance["service_username"] = user.username
            provenance["proposer_username"] = human_proposer or user.username
            provenance["proposer_id"] = provenance.get("proposer_id") or human_proposer or user.user_id or user.username
        else:
            provenance["proposer_id"] = user.user_id or user.username
            provenance["proposer_username"] = user.username
        provenance["tenant_id"] = provenance.get("tenant_id") or user.tenant_id or "default"
        provenance["is_service"] = user.is_service

        if request.patch_id:
            existing = await engine.patch_layer.get_patch(request.patch_id)
            if existing:
                log_step_info(
                    logger,
                    "PATCH_CREATE_IDEMPOTENT",
                    "Patch %s already exists; returning existing record",
                    existing.patch_id,
                )
                return {
                    "status": "exists",
                    "patch_id": existing.patch_id,
                    "proposer": (existing.provenance or {}).get("proposer_username") or user.username,
                }

        patch_id = await engine.add_correction(
            entity_id=request.entity_id,
            attribute=request.attribute,
            canonical_value=request.canonical_value,
            corrected_value=request.corrected_value,
            confidence=request.confidence,
            provenance=provenance,
            approved=False,  # Always false on creation
            patch_id=request.patch_id,
            entity_name=request.entity_name or provenance.get("entity_name"),
        )
        
        log_step_info(
            logger,
            "PATCH_CREATED",
            "Patch %s created successfully for entity=%s by user=%s",
            patch_id,
            request.entity_id,
            user.username
        )
        
        return {
            "status": "created",
            "patch_id": patch_id,
            "proposer": user.username
        }
    
    except HTTPException:
        raise
    except Exception as exc:
        log_step_error(
            logger,
            "PATCH_CREATE_ERROR",
            "Create patch error for entity=%s by user=%s: %s",
            request.entity_id,
            user.username,
            exc
        )
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/patches/pending")
async def get_pending_patches(user: RepairUser = Depends(get_current_user)):
    """Get all pending (unapproved) patches.
    
    **Authentication Required**: Bearer JWT token.
    
    Returns patches filtered by tenant if user has tenant_id.

    Returns:
        The requested pending patches.
    """
    try:
        log_step_info(
            logger,
            "PATCH_PENDING_REQUEST",
            "Fetching pending correction patches for user=%s (tenant=%s)",
            user.username,
            user.tenant_id or "all"
        )
        engine = get_repair_engine()
        
        patches = await engine.get_pending_corrections()
        
        # Filter by tenant if user has tenant scope
        if user.tenant_id and not user.is_service:
            patches = [
                p for p in patches
                if p.provenance.get("tenant_id") == user.tenant_id
            ]
        
        log_step_info(
            logger,
            "PATCH_PENDING_RESPONSE",
            "Retrieved %d pending patches for user=%s",
            len(patches),
            user.username
        )
        
        return {
            "total": len(patches),
            "patches": [
                {
                    "patch_id": p.patch_id,
                    "entity_id": p.entity_id,
                    "entity_name": p.entity_name or (p.provenance.get("entity_name") if isinstance(p.provenance, dict) else None),
                    "attribute": p.attribute,
                    "canonical_value": p.canonical_value if p.canonical_value is not None else p.original_value,
                    "corrected_value": p.corrected_value,
                    "confidence": p.confidence,
                    "status": p.status.value if hasattr(p.status, "value") else str(p.status),
                    "provenance": p.provenance,
                    "created_at": p.created_at,
                    "expires_at": p.expires_at
                }
                for p in patches
            ]
        }
    
    except HTTPException:
        raise
    except Exception as exc:
        log_step_error(logger, "PATCH_PENDING_ERROR", "Get pending patches error: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/patches/approved")
async def get_approved_patches(user: RepairUser = Depends(get_current_user)):
    """Get all APPROVED/STAGED/VERIFIED patches awaiting final activation."""
    try:
        engine = get_repair_engine()
        patches = await engine.patch_layer.get_all_approved()
        if user.tenant_id and not user.is_service:
            patches = [
                p for p in patches
                if p.provenance.get("tenant_id") == user.tenant_id
            ]
        return {
            "total": len(patches),
            "patches": [
                {
                    "patch_id": p.patch_id,
                    "entity_id": p.entity_id,
                    "entity_name": p.entity_name or (p.provenance.get("entity_name") if isinstance(p.provenance, dict) else None),
                    "attribute": p.attribute,
                    "canonical_value": p.canonical_value if p.canonical_value is not None else p.original_value,
                    "corrected_value": p.corrected_value,
                    "confidence": p.confidence,
                    "status": p.status.value if hasattr(p.status, "value") else str(p.status),
                    "provenance": p.provenance,
                    "created_at": p.created_at,
                    "approved_at": p.approved_at,
                    "approved_by": p.approved_by,
                }
                for p in patches
            ]
        }
    except Exception as exc:
        log_step_error(logger, "PATCH_APPROVED_LIST_ERROR", "Get approved patches error: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/patches/for-entities")
async def get_patches_for_entities(
    entity_ids: str = "",
    query: Optional[str] = None,
    user: RepairUser = Depends(get_current_user)
):
    """Get patches for specified entities (comma-separated IDs).
    
    **Authentication Required**: Bearer JWT token with patch_read scope.
    **A02 FIX**: Closes unauthenticated read access (C-03).
    **Tenant Isolation**: Filters to user's tenant unless service with explicit authority.
    
    NOTE: This endpoint is for REVIEWER access to examine patches under review.
    The serving/answer path should use a separate filtered endpoint that only
    returns ACTIVE patches with verified publication receipts.

    Args:
        entity_ids (str): Collection or list of entity ids.
        user (RepairUser): Authenticated user from JWT token.

    Returns:
        The requested patches for entities (filtered by tenant and permissions).
        
    Raises:
        HTTPException(401): If unauthenticated
        HTTPException(403): If wrong scope or cross-tenant access
    """
    try:
        log_step_info(
            logger,
            "ENTITY_PATCHES_QUERY",
            "Querying patches for entities: %s by user=%s (tenant=%s)",
            entity_ids,
            user.username,
            user.tenant_id or "all"
        )
        
        # Verify user has read permission
        if not user.is_service and not user.has_role("reviewer") and not user.has_role("admin"):
            raise HTTPException(
                status_code=403,
                detail="Patch read access requires reviewer or admin role"
            )
        
        engine = get_repair_engine()
        
        entity_id_list = [eid.strip() for eid in entity_ids.split(",") if eid.strip()]
        all_patches = []
        
        for entity_id in (entity_id_list or ([""] if query else [])):
            patches = await engine.patch_layer.get_patches_for_entity(entity_id, query_text=query)
            all_patches.extend(patches)
        
        seen_ids = set()
        unique_patches = []
        for p in all_patches:
            if p.patch_id not in seen_ids:
                seen_ids.add(p.patch_id)
                unique_patches.append(p)
        
        # A02: Tenant filtering - service tokens require explicit tenant authority
        if user.tenant_id and not (user.is_service and "tenant:all" in user.roles):
            unique_patches = [
                p for p in unique_patches
                if p.provenance.get("tenant_id") == user.tenant_id
            ]

        log_step_info(
            logger,
            "ENTITY_PATCHES_RESPONSE",
            "Found %d unique patches for entities (after tenant filter) for user=%s",
            len(unique_patches),
            user.username
        )
        return {
            "patches": [
                {
                    "patch_id": p.patch_id,
                    "entity_id": p.entity_id,
                    "entity_name": p.entity_name or (p.provenance.get("entity_name") if isinstance(p.provenance, dict) else None),
                    "attribute": p.attribute,
                    "canonical_value": p.canonical_value if p.canonical_value is not None else p.original_value,
                    "corrected_value": p.corrected_value,
                    "confidence": p.confidence,
                    "status": p.status.value if hasattr(p.status, "value") else str(p.status),
                    "approved": p.approved,
                    "verified_at": p.verified_at,
                    "activated_at": p.activated_at,
                    "publication_receipt": p.publication_receipt,
                    "can_serve": p.can_serve(),
                    "provenance": p.provenance,
                }
                for p in unique_patches
            ]
        }
    
    except HTTPException:
        raise
    except Exception as exc:
        log_step_error(logger, "ENTITY_PATCHES_ERROR", "Get patches for entities error: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/patches/{patch_id}")
async def get_patch_by_id(
    patch_id: str,
    user: RepairUser = Depends(get_current_user)
):
    """Get details of a specific patch by ID.
    
    **Authentication Required**: Bearer JWT token with patch_read scope.
    **A02 FIX**: Closes unauthenticated read access (C-03).
    **Tenant Isolation**: Only returns patch if user has access to its tenant.
    
    NOTE: This endpoint exposes full patch details including provenance.
    It should only be used by reviewers. The serving path should filter
    to ACTIVE patches only and redact sensitive reviewer metadata.

    Args:
        patch_id (str): Unique identifier of the patch.
        user (RepairUser): Authenticated user from JWT token.

    Returns:
        The requested patch by id (if authorized).
        
    Raises:
        HTTPException(401): If unauthenticated
        HTTPException(403): If cross-tenant access
        HTTPException(404): If patch not found or not accessible
    """
    try:
        log_step_info(
            logger,
            "PATCH_GET_REQUEST",
            "Fetching patch details for %s by user=%s (tenant=%s)",
            patch_id,
            user.username,
            user.tenant_id or "all"
        )
        
        # Verify user has read permission
        if not user.is_service and not user.has_role("reviewer") and not user.has_role("admin"):
            raise HTTPException(
                status_code=403,
                detail="Patch read access requires reviewer or admin role"
            )
        
        engine = get_repair_engine()
        
        patch = await engine.patch_layer.get_patch(patch_id)
        
        if not patch:
            log_step_warning(
                logger,
                "PATCH_GET_NOT_FOUND",
                "Patch %s not found for user=%s",
                patch_id,
                user.username
            )
            raise HTTPException(status_code=404, detail=f"Patch {patch_id} not found")
        
        # A02: Tenant isolation - verify access
        patch_tenant = patch.provenance.get("tenant_id", "default")
        if user.tenant_id and user.tenant_id != patch_tenant:
            if not (user.is_service and "tenant:all" in user.roles):
                log_step_warning(
                    logger,
                    "PATCH_GET_CROSS_TENANT_DENIED",
                    "User %s (tenant=%s) denied access to patch %s (tenant=%s)",
                    user.username,
                    user.tenant_id,
                    patch_id,
                    patch_tenant
                )
                raise HTTPException(
                    status_code=404,
                    detail=f"Patch {patch_id} not found"
                )
        
        log_step_info(
            logger,
            "PATCH_GET_SUCCESS",
            "Retrieved patch %s for entity %s by user=%s",
            patch_id,
            patch.entity_id,
            user.username
        )
        return {
            "patch_id": patch.patch_id,
            "entity_id": patch.entity_id,
            "attribute": patch.attribute,
            "canonical_value": patch.canonical_value if patch.canonical_value is not None else patch.original_value,
            "corrected_value": patch.corrected_value,
            "confidence": patch.confidence,
            "provenance": patch.provenance,
            "approved": patch.approved,
            "created_at": patch.created_at,
            "expires_at": patch.expires_at,
            "version": getattr(patch, "version", 1),
            "supersedes_patch_id": getattr(patch, "supersedes_patch_id", None),
            "superseded_by_patch_id": getattr(patch, "superseded_by_patch_id", None),
            "conflict_resolution_reason": getattr(patch, "conflict_resolution_reason", None),
            "source_type": getattr(patch, "source_type", "user_feedback"),
        }
    
    except HTTPException:
        raise
    except Exception as exc:
        log_step_error(logger, "PATCH_GET_ERROR", "Get patch by ID error for user=%s: %s", user.username, exc)
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/patches/{patch_id}/approve")
async def approve_patch(
    patch_id: str,
    approver: RepairUser = Depends(require_approver)
):
    """Approve a correction patch and create shadow graph overlay.
    
    **Authentication Required**: Bearer JWT with approval permissions (reviewer or admin role).
    **Four-Eyes Enforcement**: Approver must be different from proposer (REP-11).

    Args:
        patch_id (str): Unique identifier of the patch.
        approver (RepairUser): Authenticated user with approval permissions.

    Returns:
        Result of the operation.
    """
    try:
        log_step_info(
            logger,
            "PATCH_APPROVE_REQUEST",
            "Approving patch %s by user=%s",
            patch_id,
            approver.username
        )
        engine = get_repair_engine()
        
        # Get patch to check proposer
        patch = await engine.patch_layer.get_patch(patch_id)
        
        if not patch:
            log_step_warning(
                logger,
                "PATCH_APPROVE_NOT_FOUND",
                "Patch %s not found for approval by user=%s",
                patch_id,
                approver.username
            )
            raise HTTPException(status_code=404, detail="Patch not found")
        
        # REP-11: Four-eyes enforcement - approver != proposer
        proposer_id = patch.provenance.get("proposer_id")
        proposer_username = patch.provenance.get("proposer_username")
        approver_id = approver.user_id or approver.username
        
        if proposer_id and proposer_id == approver_id:
            log_step_error(
                logger,
                "FOUR_EYES_VIOLATION",
                "Four-eyes violation: user %s (id=%s) cannot approve their own patch %s",
                approver.username,
                approver_id,
                patch_id
            )
            raise HTTPException(
                status_code=403,
                detail=f"Four-eyes policy violation: Proposer ({proposer_username}) cannot approve their own patch"
            )
        
        if proposer_username and proposer_username == approver.username:
            log_step_error(
                logger,
                "FOUR_EYES_VIOLATION",
                "Four-eyes violation: user %s cannot approve their own patch %s",
                approver.username,
                patch_id
            )
            raise HTTPException(
                status_code=403,
                detail=f"Four-eyes policy violation: You cannot approve your own patch"
            )
        
        # Tenant isolation check (unless service token)
        if approver.tenant_id and not approver.is_service:
            patch_tenant = patch.provenance.get("tenant_id", "default")
            if patch_tenant != approver.tenant_id:
                log_step_error(
                    logger,
                    "TENANT_ISOLATION_VIOLATION",
                    "User %s (tenant=%s) attempted to approve patch %s from tenant=%s",
                    approver.username,
                    approver.tenant_id,
                    patch_id,
                    patch_tenant
                )
                raise HTTPException(
                    status_code=403,
                    detail="Cannot approve patches from different tenant"
                )
        
        # Add approver to provenance and persist before state transition
        if not hasattr(patch, 'provenance') or patch.provenance is None:
            patch.provenance = {}
        patch.provenance["approver_id"] = approver_id
        patch.provenance["approver_username"] = approver.username
        patch.provenance["approved_at"] = datetime.now(timezone.utc).isoformat()
        patch.provenance["approver_roles"] = approver.roles
        await engine.patch_layer.cache.set(
            engine.patch_layer._key(patch_id),
            patch.to_dict(),
        )
        
        success = await engine.approve_correction(patch_id, actor=approver.username)
        
        if not success:
            log_step_warning(
                logger,
                "PATCH_APPROVE_FAILED",
                "Failed to approve patch %s by user=%s",
                patch_id,
                approver.username
            )
            raise HTTPException(status_code=500, detail="Approval failed")
        
        # Create shadow graph overlay
        try:
            await engine.graph.create_shadow_patch(
                entity_id=patch.entity_id,
                patch_id=patch.patch_id,
                attribute=patch.attribute,
                value=patch.corrected_value,
            )
            log_step_info(
                logger,
                "SHADOW_GRAPH_LINK",
                "Shadow graph linked for patch %s on %s",
                patch_id,
                patch.entity_id
            )
        except Exception as shadow_exc:
            log_step_debug(
                logger,
                "SHADOW_GRAPH_NOTICE",
                "Shadow patch link notice: %s",
                shadow_exc
            )

        log_step_info(
            logger,
            "PATCH_APPROVED",
            "Patch %s approved successfully by user=%s (proposer was %s)",
            patch_id,
            approver.username,
            proposer_username or "unknown"
        )
        
        return {
            "status": "approved",
            "patch_id": patch_id,
            "approver": approver.username,
            "proposer": proposer_username or "unknown"
        }
    
    except HTTPException:
        raise
    except Exception as exc:
        log_step_error(
            logger,
            "PATCH_APPROVE_ERROR",
            "Approve patch error for %s by user=%s: %s",
            patch_id,
            approver.username,
            exc
        )
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/patches/{patch_id}/reject")
async def reject_patch(
    patch_id: str,
    request: Optional[RejectPatchRequest] = None,
    reviewer: RepairUser = Depends(require_approver)
):
    """Reject a correction patch and cleanup shadow graph overlay.
    
    **Authentication Required**: Bearer JWT with approval/review permissions.

    Args:
        patch_id (str): Unique identifier of the patch.
        request (Optional[RejectPatchRequest]): FastAPI request instance.
        reviewer (RepairUser): Authenticated user with review permissions.

    Returns:
        Result of the operation.
    """
    try:
        log_step_info(
            logger,
            "PATCH_REJECT_REQUEST",
            "Rejecting patch %s by user=%s",
            patch_id,
            reviewer.username
        )
        engine = get_repair_engine()
        
        # Verify patch exists and check tenant
        patch = await engine.patch_layer.get_patch(patch_id)
        if not patch:
            log_step_warning(
                logger,
                "PATCH_REJECT_NOT_FOUND",
                "Patch %s not found for rejection by user=%s",
                patch_id,
                reviewer.username
            )
            raise HTTPException(status_code=404, detail="Patch not found")
        
        # Tenant isolation check
        if reviewer.tenant_id and not reviewer.is_service:
            patch_tenant = patch.provenance.get("tenant_id", "default")
            if patch_tenant != reviewer.tenant_id:
                raise HTTPException(
                    status_code=403,
                    detail="Cannot reject patches from different tenant"
                )
        
        try:
            await engine.graph.delete_shadow_patch(patch_id)
        except Exception as shadow_exc:
            log_step_warning(logger, "PATCH_REJECT", "Shadow patch cleanup failed for %s: %s", patch_id, shadow_exc)

        success = await engine.reject_correction(patch_id)
        
        if not success:
            log_step_warning(
                logger,
                "PATCH_REJECT_FAILED",
                "Patch %s rejection failed by user=%s",
                patch_id,
                reviewer.username
            )
            raise HTTPException(status_code=404, detail="Patch not found or already rejected")
        
        log_step_info(
            logger,
            "PATCH_REJECTED",
            "Patch %s rejected successfully by user=%s",
            patch_id,
            reviewer.username
        )
        
        return {
            "status": "rejected",
            "patch_id": patch_id,
            "rejected_by": reviewer.username,
            "reason": request.reason if request else None
        }
    
    except HTTPException:
        raise
    except Exception as exc:
        log_step_error(
            logger,
            "PATCH_REJECT_ERROR",
            "Reject patch error for %s by user=%s: %s",
            patch_id,
            reviewer.username,
            exc
        )
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/patches/batch-approve")
async def batch_approve(
    request: BatchApproveRequest,
    approver: RepairUser = Depends(require_approver)
):
    """Batch approve multiple patches.
    
    **Authentication Required**: Bearer JWT with approval permissions.
    **Four-Eyes Enforcement**: Applied to each patch individually.

    Args:
        request (BatchApproveRequest): FastAPI request instance.
        approver (RepairUser): Authenticated user with approval permissions.

    Returns:
        Result of the operation.
    """
    try:
        log_step_info(
            logger,
            "BATCH_APPROVE_REQUEST",
            "Batch approving %d patches by user=%s",
            len(request.patch_ids),
            approver.username
        )
        engine = get_repair_engine()
        
        results = {
            "approved": [],
            "failed": [],
            "four_eyes_violations": []
        }
        
        for patch_id in request.patch_ids:
            # Get patch to check proposer
            patch = await engine.patch_layer.get_patch(patch_id)
            
            if not patch:
                results["failed"].append({
                    "patch_id": patch_id,
                    "reason": "Patch not found"
                })
                continue
            
            # Four-eyes check
            proposer_id = patch.provenance.get("proposer_id")
            proposer_username = patch.provenance.get("proposer_username")
            approver_id = approver.user_id or approver.username
            
            if (proposer_id and proposer_id == approver_id) or \
               (proposer_username and proposer_username == approver.username):
                results["four_eyes_violations"].append({
                    "patch_id": patch_id,
                    "proposer": proposer_username or proposer_id,
                    "reason": "Cannot approve own patch"
                })
                log_step_warning(
                    logger,
                    "BATCH_FOUR_EYES_VIOLATION",
                    "Skipping patch %s: user %s cannot approve their own patch",
                    patch_id,
                    approver.username
                )
                continue
            
            # Tenant isolation check
            if approver.tenant_id and not approver.is_service:
                patch_tenant = patch.provenance.get("tenant_id", "default")
                if patch_tenant != approver.tenant_id:
                    results["failed"].append({
                        "patch_id": patch_id,
                        "reason": "Cross-tenant approval not allowed"
                    })
                    continue
            
            # Add approver to provenance
            if not hasattr(patch, 'provenance'):
                patch.provenance = {}
            patch.provenance["approver_id"] = approver_id
            patch.provenance["approver_username"] = approver.username
            patch.provenance["approved_at"] = datetime.now(timezone.utc).isoformat()
            
            success = await engine.approve_correction(patch_id)
            if success:
                results["approved"].append({
                    "patch_id": patch_id,
                    "proposer": proposer_username or "unknown"
                })
            else:
                results["failed"].append({
                    "patch_id": patch_id,
                    "reason": "Approval operation failed"
                })
        
        log_step_info(
            logger,
            "BATCH_APPROVE_COMPLETE",
            "Batch approve by user=%s: %d approved, %d failed, %d four-eyes violations",
            approver.username,
            len(results["approved"]),
            len(results["failed"]),
            len(results["four_eyes_violations"])
        )
        
        return results
    
    except HTTPException:
        raise
    except Exception as exc:
        log_step_error(logger, "BATCH_APPROVE_ERROR", "Batch approve error: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/governance/run-batch")
async def run_governance_batch(
    request: GovernanceBatchRequest = GovernanceBatchRequest(),
    promoter: RepairUser = Depends(require_promoter)
):
    """Run governance batch to promote approved corrections.
    
    **Authentication Required**: Bearer JWT with admin permissions.

    Args:
        request (GovernanceBatchRequest): FastAPI request instance.
        promoter (RepairUser): Authenticated user with promotion permissions.

    Returns:
        Result of the operation.
    """
    try:
        log_step_info(
            logger,
            "GOVERNANCE_RUN_START",
            "Running governance batch promotion cycle by user=%s...",
            promoter.username
        )
        engine = get_repair_engine()
        
        report = await engine.run_governance_batch(
            auto_approve_threshold=request.auto_approve_threshold
        )
        
        log_step_info(
            logger,
            "GOVERNANCE_RUN_COMPLETE",
            "Governance batch by user=%s complete: total=%d approved=%d promoted=%d rejected=%d review=%d",
            promoter.username,
            report.total_evaluated,
            report.approved,
            report.deployed if report.deployed > 0 else report.promoted_to_graph,
            report.rejected,
            report.needs_review,
        )
        
        return {
            "status": "completed",
            "total_evaluated": report.total_evaluated,
            "approved": report.approved,
            "rejected": report.rejected,
            "needs_review": report.needs_review,
            "deployed": report.deployed if report.deployed > 0 else report.promoted_to_graph,
            "timestamp": report.timestamp.isoformat(),
            "initiated_by": promoter.username
        }
    
    except HTTPException:
        raise
    except Exception as exc:
        log_step_error(
            logger,
            "GOVERNANCE_RUN_ERROR",
            "Governance batch error for user=%s: %s",
            promoter.username,
            exc
        )
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/governance/promote/{patch_id}")
async def promote_patch_to_graph(
    patch_id: str,
    promoter: RepairUser = Depends(require_promoter)
):
    """Promote a specific patch directly to canonical Neo4j graph and retire shadow patch.
    
    **Authentication Required**: Bearer JWT with admin or patch_promotion permissions.

    Args:
        patch_id (str): Unique identifier of the patch.
        promoter (RepairUser): Authenticated user with promotion permissions.

    Returns:
        Result of the operation.
    """
    try:
        log_step_info(
            logger,
            "GOVERNANCE_PROMOTE_REQUEST",
            "Promoting patch %s to canonical graph by user=%s",
            patch_id,
            promoter.username
        )
        engine = get_repair_engine()
        
        # Verify patch exists and is approved
        patch = await engine.patch_layer.get_patch(patch_id)
        if not patch:
            raise HTTPException(status_code=404, detail="Patch not found")
        
        if not patch.approved:
            log_step_error(
                logger,
                "GOVERNANCE_PROMOTE_UNAPPROVED",
                "User %s attempted to promote unapproved patch %s",
                promoter.username,
                patch_id
            )
            raise HTTPException(
                status_code=403,
                detail="Cannot promote unapproved patch. Approval required first."
            )

        # REP-11: Four-eyes enforcement - promoter cannot be proposer
        proposer_username = patch.provenance.get("proposer_username") if isinstance(patch.provenance, dict) else None
        if proposer_username and proposer_username == promoter.username:
            raise HTTPException(
                status_code=403,
                detail=f"Four-eyes policy violation: Proposer ({proposer_username}) cannot promote their own patch"
            )
        
        # Tenant isolation check
        if promoter.tenant_id and not promoter.is_service:
            patch_tenant = patch.provenance.get("tenant_id", "default")
            if patch_tenant != promoter.tenant_id:
                raise HTTPException(
                    status_code=403,
                    detail="Cannot promote patches from different tenant"
                )
        
        success = await engine.promote_patch(patch_id, actor=promoter.username)
        if not success:
            log_step_warning(
                logger,
                "GOVERNANCE_PROMOTE_FAILED",
                "Patch %s failed to promote by user=%s",
                patch_id,
                promoter.username
            )
            raise HTTPException(status_code=404, detail="Patch not found or failed to promote")
        
        log_step_info(
            logger,
            "GOVERNANCE_PROMOTED",
            "Patch %s canonically promoted and activated by user=%s",
            patch_id,
            promoter.username
        )
        return {
            "status": "active",
            "promoted": True,
            "patch_id": patch_id,
            "promoter": promoter.username,
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
    except HTTPException:
        raise
    except Exception as exc:
        log_step_error(
            logger,
            "GOVERNANCE_PROMOTE_ERROR",
            "Promote patch error for %s by user=%s: %s",
            patch_id,
            promoter.username,
            exc
        )
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/patches/clear")
async def clear_patches(
    request: Optional[ClearPatchesRequest] = None,
    promoter: RepairUser = Depends(require_promoter),
):
    """Clear correction patches and shadow overlays from the Repair Engine.

    Supports full clearing (default) or scoped clearing by `patch_ids` / `username`.
    Requires Bearer JWT with `admin` role or `patch_promote` service scope.
    """
    try:
        engine = get_repair_engine()
        prefix = engine.patch_layer._prefix
        keys = await engine.patch_layer.cache.get_keys_by_pattern(f"{prefix}*")

        target_patch_ids = {p for p in (request.patch_ids or []) if p} if request else set()
        target_username = (request.username or "").strip().lower() if request and request.username else ""

        patches_cleared = 0
        removed_ids: List[str] = []

        if not target_patch_ids and not target_username:
            patches_cleared = len(keys)
            for k in keys:
                data = await engine.patch_layer.cache.get(k)
                if isinstance(data, dict) and data.get("patch_id"):
                    removed_ids.append(data["patch_id"])
            await engine.patch_layer.clear_all()
        else:
            for k in keys:
                data = await engine.patch_layer.cache.get(k)
                if not isinstance(data, dict):
                    continue
                pid = str(data.get("patch_id") or "")
                prov = data.get("provenance") if isinstance(data.get("provenance"), dict) else {}
                actors = {
                    str(v).strip().lower()
                    for v in (
                        prov.get("proposer_username"),
                        prov.get("actor_id"),
                        prov.get("proposer_id"),
                        prov.get("approver_username"),
                        data.get("approved_by"),
                    )
                    if v
                }
                if (target_patch_ids and pid in target_patch_ids) or (target_username and target_username in actors):
                    if await engine.patch_layer.cache.delete(k):
                        patches_cleared += 1
                        if pid:
                            removed_ids.append(pid)

        shadow_cleared = 0
        try:
            if not target_patch_ids and not target_username:
                if hasattr(engine.graph, "_get_driver"):
                    driver = engine.graph._get_driver()
                    if driver is not None:
                        with driver.session(database=getattr(engine.graph, "database", "neo4j")) as session:
                            res = session.run("MATCH (p:ShadowPatch) DETACH DELETE p RETURN count(p) AS deleted")
                            rec = res.single()
                            shadow_cleared = int(rec["deleted"]) if rec else 0
                elif hasattr(engine.graph, "shadow_patches") and isinstance(engine.graph.shadow_patches, dict):
                    shadow_cleared = len(engine.graph.shadow_patches)
                    engine.graph.shadow_patches.clear()
            else:
                for pid in removed_ids:
                    if await engine.graph.delete_shadow_patch(pid):
                        shadow_cleared += 1
        except Exception as graph_exc:
            log_step_debug(logger, "PATCH_CLEAR_SHADOW_NOTICE", "Shadow patch cleanup notice: %s", graph_exc)

        log_step_info(
            logger,
            "PATCHES_CLEARED",
            "Cleared %d patch(es) and %d shadow patch(es) by user=%s (username_filter=%s)",
            patches_cleared,
            shadow_cleared,
            promoter.username,
            target_username or "all",
        )
        return {
            "status": "cleared",
            "patches_cleared": patches_cleared,
            "shadow_patches_cleared": shadow_cleared,
            "removed_patch_ids": removed_ids,
            "cleared_by": promoter.username,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    except HTTPException:
        raise
    except Exception as exc:
        log_step_error(logger, "PATCHES_CLEAR_ERROR", "Failed clearing patches: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc))


@app.on_event("shutdown")
async def shutdown():
    """Cleanup on shutdown."""
    global _repair_engine
    if _repair_engine:
        await _repair_engine.close()
        log_step_info(logger, "SERVER_SHUTDOWN", "Repair engine closed successfully")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8002)
