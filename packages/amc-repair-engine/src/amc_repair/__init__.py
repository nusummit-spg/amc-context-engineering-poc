"""
AMC Repair Engine - Self-correcting repair and governance framework.
"""
from typing import Any, Dict, List, Optional
from .config import RepairConfig
from .schemas import CorrectionPatch, EvaluationResult, GovernanceBatchReport
from .patch_layer import CorrectionPatchLayer
from .evaluator import TieredEvaluator
from .governance import GovernanceBatch
from .conflict_resolver import PatchConflictResolver
from .adapters.base import CacheAdapter, GraphAdapter
from .adapters.cache import MemoryCacheAdapter, MemoryAdapter, SQLiteCacheAdapter
from .adapters.graph import MemoryGraphAdapter, Neo4jAdapter

from .logging import (
    setup_repair_logging,
    get_repair_logger,
    log_step,
    log_step_info,
    log_step_warning,
    log_step_error,
    log_step_debug,
    ensure_log_directory,
)

__version__ = "0.1.0"
__all__ = [
    "RepairConfig",
    "RepairEngine",
    "CorrectionPatch",
    "EvaluationResult",
    "GovernanceBatchReport",
    "CorrectionPatchLayer",
    "TieredEvaluator",
    "GovernanceBatch",
    "PatchConflictResolver",
    "CacheAdapter",
    "GraphAdapter",
    "MemoryCacheAdapter",
    "MemoryAdapter",
    "SQLiteCacheAdapter",
    "MemoryGraphAdapter",
    "Neo4jAdapter",
    "setup_repair_logging",
    "get_repair_logger",
    "log_step",
    "log_step_info",
    "log_step_warning",
    "log_step_error",
    "log_step_debug",
    "ensure_log_directory",
]


_engine_logger = get_repair_logger("engine")


class RepairEngine:
    """
    Main interface coordinating repair engine capabilities.
    """

    def __init__(
        self,
        config: Optional[RepairConfig] = None,
        cache_adapter: Optional[CacheAdapter] = None,
        graph_adapter: Optional[GraphAdapter] = None,
    ):
        """Initialize a new instance of RepairEngine.

        Args:
            config (Optional[RepairConfig]): Configuration dictionary or settings object.
            cache_adapter (Optional[CacheAdapter]): The cache adapter.
            graph_adapter (Optional[GraphAdapter]): The graph adapter.
        """
        self.config = config or RepairConfig()
        self.cache = cache_adapter or MemoryCacheAdapter()
        self.graph = graph_adapter or MemoryGraphAdapter()

        self.patch_layer = CorrectionPatchLayer(self.config, self.cache)
        self.evaluator = TieredEvaluator(self.config)
        self.governance = GovernanceBatch(self.config, self.patch_layer, self.graph)
        self.conflict_resolver = PatchConflictResolver()

    async def add_correction(
        self,
        entity_id: str,
        attribute: str,
        canonical_value: Any,
        corrected_value: Any,
        confidence: float = 1.0,
        provenance: Optional[Dict[str, Any]] = None,
        approved: bool = False,
        patch_id: Optional[str] = None,
        entity_name: Optional[str] = None,
    ) -> str:
        """Create a correction patch and return patch_id.

        Args:
            entity_id (str): Unique identifier of the entity.
            attribute (str): The attribute.
            canonical_value (Any): The canonical value.
            corrected_value (Any): The corrected value.
            confidence (float): The confidence.
            provenance (Optional[Dict[str, Any]]): The provenance.
            approved (bool): The approved.
            patch_id (Optional[str]): Optional explicit patch identifier.
            entity_name (Optional[str]): Optional human-readable entity name.

        Returns:
            str: Resulting str instance.
        """
        patch = await self.patch_layer.create_patch(
            entity_id=entity_id,
            attribute=attribute,
            corrected_value=corrected_value,
            canonical_value=canonical_value,
            confidence=confidence,
            source=provenance.get("source", "feedback") if provenance else "feedback",
            auto_approve=approved,
            provenance=provenance,
            patch_id=patch_id,
            entity_name=entity_name,
        )
        return patch.patch_id

    async def get_pending_corrections(self) -> List[CorrectionPatch]:
        """Get all unapproved patches.

        Returns:
            List[CorrectionPatch]: List of resulting items or records.
        """
        return await self.patch_layer.get_all_pending()

    async def approve_correction(self, patch_id: str, actor: Optional[str] = None) -> bool:
        """Approve a correction patch.

        Args:
            patch_id (str): Unique identifier of the patch.
            actor (Optional[str]): Actor approving the patch.

        Returns:
            bool: True if condition is met or operation succeeded, False otherwise.
        """
        return await self.patch_layer.approve_patch(patch_id, actor=actor)

    async def reject_correction(self, patch_id: str, actor: Optional[str] = None) -> bool:
        """Reject and remove a correction patch.

        Args:
            patch_id (str): Unique identifier of the patch.
            actor (Optional[str]): Actor rejecting the patch.

        Returns:
            bool: True if condition is met or operation succeeded, False otherwise.
        """
        return await self.patch_layer.reject_patch(patch_id, actor=actor)

    async def promote_patch(
        self,
        patch_id: str,
        actor: Optional[str] = None,
        receipt: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Promote an approved patch through STAGED -> VERIFIED -> ACTIVE and apply to graph.

        Args:
            patch_id (str): Unique identifier of the patch.
            actor (Optional[str]): Actor promoting the patch.
            receipt (Optional[Dict[str, Any]]): Optional publication receipt.

        Returns:
            bool: True if patch reached ACTIVE serving state, False otherwise.
        """
        from datetime import datetime, timezone
        from .schemas import PatchStatus

        patch = await self.patch_layer.get_patch(patch_id)
        if not patch:
            log_step_warning(_engine_logger, "ENGINE_PROMOTE", "Promote of %s skipped: patch not in the repair-engine store", patch_id)
            return False

        if patch.status == PatchStatus.PENDING:
            log_step_warning(_engine_logger, "ENGINE_PROMOTE", "Promote of %s refused: still PENDING (approve first)", patch_id)
            return False
        if patch.status == PatchStatus.ACTIVE and patch.can_serve():
            log_step_info(_engine_logger, "ENGINE_PROMOTE", "Patch %s already ACTIVE", patch_id)
            return True
        log_step_info(_engine_logger, "ENGINE_PROMOTE", "Promoting %s (%s.%s -> %s) from %s by %s", patch_id,
                      patch.entity_id, patch.attribute, patch.corrected_value,
                      getattr(patch.status, "value", patch.status), actor or "system")

        if patch.status == PatchStatus.APPROVED:
            staged = await self.patch_layer.stage_patch(patch_id, actor=actor)
            if not staged:
                log_step_warning(_engine_logger, "ENGINE_PROMOTE", "Could not stage %s", patch_id)
                return False
            patch = await self.patch_layer.get_patch(patch_id)

        graph_applied = False
        try:
            graph_applied = await self.graph.apply_entity_patch(
                entity_id=patch.entity_id,
                attribute=patch.attribute,
                value=patch.corrected_value,
            )
        except Exception as graph_exc:
            graph_applied = False
            log_step_warning(_engine_logger, "ENGINE_PROMOTE", "Graph write for %s failed; serving from the patch layer only: %s",
                             patch_id, graph_exc)

        effective_receipt = receipt or {
            "receipt_id": f"rcpt_{patch_id}",
            "status": "VERIFIED",
            "promoted_by": actor or "system",
            "graph_applied": bool(graph_applied),
            "verified_at": datetime.now(timezone.utc).isoformat(),
        }

        if patch.status == PatchStatus.STAGED:
            verified = await self.patch_layer.verify_patch(patch_id, receipt=effective_receipt, actor=actor)
            if not verified:
                log_step_warning(_engine_logger, "ENGINE_PROMOTE", "Could not verify %s", patch_id)
                return False
            patch = await self.patch_layer.get_patch(patch_id)

        if patch.status == PatchStatus.VERIFIED:
            activated = await self.patch_layer.activate_patch(patch_id, receipt=effective_receipt, actor=actor)
            if not activated:
                log_step_warning(_engine_logger, "ENGINE_PROMOTE", "Could not activate %s", patch_id)
                return False

        if graph_applied:
            try:
                await self.graph.delete_shadow_patch(patch_id)
            except Exception as shadow_exc:
                log_step_warning(_engine_logger, "ENGINE_PROMOTE", "Shadow patch cleanup failed for %s: %s", patch_id, shadow_exc)
        log_step_info(_engine_logger, "ENGINE_PROMOTE", "Patch %s ACTIVE (graph_applied=%s, receipt=%s)", patch_id,
                      bool(graph_applied), effective_receipt.get("receipt_id"))
        return True

    async def run_governance_batch(
        self,
        auto_approve_threshold: Optional[float] = None,
        dry_run: bool = False
    ) -> GovernanceBatchReport:
        """Run scheduled governance batch promotion.

        Args:
            auto_approve_threshold (Optional[float]): The auto approve threshold.
            dry_run (bool): The dry run.

        Returns:
            GovernanceBatchReport: Resulting GovernanceBatchReport instance.
        """
        if auto_approve_threshold is not None:
            self.config.auto_approve_confidence = auto_approve_threshold
        return await self.governance.run_batch(dry_run=dry_run)

    async def close(self):
        """Close operation.
        """
        await self.cache.close()
        await self.graph.close()
