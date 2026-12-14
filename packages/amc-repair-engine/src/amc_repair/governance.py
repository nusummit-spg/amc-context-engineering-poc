"""
Governance batch processor promoting validated patches into canonical graph database.
"""
from datetime import datetime, timezone
from typing import Any, Dict, List
from .config import RepairConfig
from .schemas import GovernanceBatchReport
from .patch_layer import CorrectionPatchLayer
from .adapters.base import GraphAdapter
from .logging import get_repair_logger, log_step_info, log_step_debug, log_step_warning

logger = get_repair_logger("governance")


def _is_low_risk_patch(patch: Any) -> bool:
    """Assess whether a patch has LOW data risk (<=10% relative numeric delta and concrete value)."""
    corrected = getattr(patch, "corrected_value", None)
    if corrected is None or str(corrected).strip() in ("", "repair_flagged"):
        return False
    if float(getattr(patch, "confidence", 0.0)) < 0.85:
        return False
    current = getattr(patch, "canonical_value", None)
    if current is None:
        current = getattr(patch, "original_value", None)
    try:
        clean_c = float(str(current).replace("%", "").replace("₹", "").replace("Rs", "").replace(",", "").strip())
        clean_p = float(str(corrected).replace("%", "").replace("₹", "").replace("Rs", "").replace(",", "").strip())
        if clean_c != 0:
            return abs(clean_p - clean_c) / abs(clean_c) <= 0.10
        return clean_p == 0
    except Exception:
        return True


class GovernanceBatch:
    def __init__(
        self,
        config: RepairConfig,
        patch_layer: CorrectionPatchLayer,
        graph_adapter: GraphAdapter
    ):
        """Initialize a new instance of GovernanceBatch.

        Args:
            config (RepairConfig): Configuration dictionary or settings object.
            patch_layer (CorrectionPatchLayer): The patch layer.
            graph_adapter (GraphAdapter): The graph adapter.
        """
        self.config = config
        self.patch_layer = patch_layer
        self.graph = graph_adapter

    async def run_batch(self, dry_run: bool = False) -> GovernanceBatchReport:
        """Run batch.

        Args:
            dry_run (bool): The dry run.

        Returns:
            GovernanceBatchReport: Resulting GovernanceBatchReport instance.
        """
        pending = await self.patch_layer.get_all_pending()
        report = GovernanceBatchReport(total_evaluated=len(pending))
        log_step_info(logger, "GOVERNANCE_BATCH_START", "Starting governance batch with %d pending patches (dry_run=%s)", len(pending), dry_run)

        threshold = max(0.98, float(self.config.auto_approve_confidence))
        actor = "auto_governance_batch"

        for patch in pending[:self.config.batch_size]:
            prov = patch.provenance if isinstance(getattr(patch, "provenance", None), dict) else {}
            audit = prov.get("confidence_audit")
            validated_ok = prov.get("feedback_validation_status") == "VALIDATED"
            audit_ok = isinstance(audit, dict) and bool(audit.get("confidence_reliable", False))
            four_eyes_ok = True
            if self.config.require_four_eyes:
                proposer = str(prov.get("proposer_username") or prov.get("actor_id") or "").strip().lower()
                validator = str(
                    prov.get("feedback_validated_by")
                    or prov.get("validator_username")
                    or prov.get("validated_by")
                    or ""
                ).strip().lower()
                if not proposer or proposer == actor or (validator and proposer == validator):
                    four_eyes_ok = False

            if (
                self.config.auto_approve_enabled
                and self.config.require_human_approval
                and patch.confidence > threshold
                and _is_low_risk_patch(patch)
                and validated_ok
                and audit_ok
                and four_eyes_ok
            ):
                log_step_info(
                    logger,
                    "PATCH_AUTO_APPROVED",
                    "Patch %s eligible for auto-approval (confidence=%.2f > %.2f, risk=LOW, dry_run=%s)",
                    patch.patch_id,
                    patch.confidence,
                    threshold,
                    dry_run,
                )
                if not dry_run:
                    approved = await self.patch_layer.approve_patch(patch.patch_id, actor=actor)
                    if approved:
                        report.approved += 1
                    staged = approved and await self.patch_layer.stage_patch(patch.patch_id, actor=actor)
                    graph_applied = False
                    if staged:
                        try:
                            graph_applied = await self.graph.apply_entity_patch(
                                entity_id=patch.entity_id,
                                attribute=patch.attribute,
                                value=patch.corrected_value,
                            )
                        except Exception:
                            graph_applied = False
                    receipt = {
                        "receipt_id": f"rcpt_{patch.patch_id}",
                        "status": "VERIFIED",
                        "promoted_by": actor,
                        "graph_applied": bool(graph_applied),
                        "verified_at": datetime.now(timezone.utc).isoformat(),
                    }
                    verified = staged and await self.patch_layer.verify_patch(patch.patch_id, receipt=receipt, actor=actor)
                    activated = verified and await self.patch_layer.activate_patch(patch.patch_id, receipt=receipt, actor=actor)
                    if activated:
                        report.deployed += 1
                        if graph_applied:
                            report.promoted_to_graph += 1
                            try:
                                await self.graph.delete_shadow_patch(patch.patch_id)
                            except Exception as shadow_exc:
                                log_step_warning(logger, "GOVERNANCE_BATCH", "Shadow patch cleanup failed for %s: %s",
                                                 patch.patch_id, shadow_exc)
            elif patch.confidence >= threshold:
                report.needs_review += 1
                log_step_info(logger, "PATCH_RECOMMENDED_APPROVAL", "Patch %s recommended for human approval (confidence=%.2f, auto_approve_enabled=%s)", patch.patch_id, patch.confidence, self.config.auto_approve_enabled)
            elif patch.confidence < 0.5:
                report.rejected += 1
                log_step_info(logger, "PATCH_REJECTED", "Patch %s rejected (confidence=%.2f < 0.5)", patch.patch_id, patch.confidence)
                if not dry_run:
                    await self.patch_layer.reject_patch(patch.patch_id)
            else:
                report.needs_review += 1
                log_step_info(logger, "PATCH_NEEDS_REVIEW", "Patch %s flagged for review (confidence=%.2f)", patch.patch_id, patch.confidence)

        log_step_info(
            logger,
            "GOVERNANCE_BATCH_COMPLETE",
            "Governance batch finished: evaluated=%d approved=%d promoted=%d rejected=%d review=%d",
            report.total_evaluated,
            report.approved,
            report.promoted_to_graph,
            report.rejected,
            report.needs_review,
        )
        return report
