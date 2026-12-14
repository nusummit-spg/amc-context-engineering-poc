"""Business logic service for promotion service."""

import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.schemas.repair_proposals import RepairProposal
from app.schemas.graph_mutations_table import GraphMutation
from app.engine.graph_store import get_driver, config
from app.services.publication_metrics import get_publication_metrics

logger = logging.getLogger("app.services.promotion_service")

# B07: Initialize metrics
metrics = get_publication_metrics()


class PromotionService:
    """Apply approved repair proposals to canonical Neo4j graph and vector stores."""

    def __init__(self, db: Optional[Session] = None):
        """Initialize a new instance of PromotionService.

        Args:
            db (Optional[Session]): Database session instance.
        """
        self._db = db

    async def apply_approved_proposals(
        self,
        batch_id: Optional[str] = None,
        proposal_id: Optional[str] = None,
        db: Optional[Session] = None
    ) -> Dict[str, Any]:
        """Execute approved repair proposals.
        If proposal_id is specified, only that proposal is processed.
        Graph mutations are executed against canonical Neo4j in a transaction.

        Args:
            batch_id (Optional[str]): Unique identifier of the batch.
            proposal_id (Optional[str]): Unique identifier of the proposal.
            db (Optional[Session]): Database session instance.

        Returns:
            Dict[str, Any]: Dictionary containing result data or status.
        """
        managed_session = False
        if db is None:
            if self._db is not None:
                db = self._db
            else:
                db = SessionLocal()
                managed_session = True

        try:
            query = db.query(RepairProposal).filter(
                RepairProposal.status == "approved",
                RepairProposal.applied_at.is_(None)
            )
            if proposal_id:
                query = query.filter(RepairProposal.proposal_id == proposal_id)

            proposals = query.all()

            if not proposals:
                logger.info("No approved proposals to apply")
                return {
                    "applied_count": 0,
                    "applied_proposals": [],
                    "failed_count": 0,
                    "message": "No approved proposals pending application"
                }

            logger.info("Applying %d approved proposals", len(proposals))

            applied: List[str] = []
            failed: List[str] = []

            # Group or iterate proposals
            # For graph proposals, attempt Neo4j transaction
            driver = None
            try:
                driver = get_driver()
            except Exception as exc:
                logger.warning("Could not obtain Neo4j driver: %s", exc)

            for proposal in proposals:
                try:
                    # W18-05 FIX: Only create outbox events - no direct canonical execution
                    # The outbox worker will process these events atomically
                    
                    if proposal.proposal_type == "graph":
                        from app.services.outbox_processor import create_outbox_event
                        create_outbox_event(
                            db=db,
                            aggregate_type="repair_proposal",
                            aggregate_id=proposal.proposal_id,
                            event_type="GRAPH_MUTATION_REQUIRED",
                            payload={
                                "proposal_id": proposal.proposal_id,
                                "entity_id": proposal.entity_id,
                                "attribute": proposal.attribute,
                                "corrected_value": proposal.corrected_value
                            }
                        )
                        # Do NOT call _execute_graph_mutation directly
                        # Let the outbox worker handle this
                        
                    elif proposal.proposal_type == "vector":
                        from app.services.outbox_processor import create_outbox_event
                        create_outbox_event(
                            db=db,
                            aggregate_type="repair_proposal",
                            aggregate_id=proposal.proposal_id,
                            event_type="VECTOR_REINDEX_REQUIRED",
                            payload={
                                "proposal_id": proposal.proposal_id,
                                "document_ids": proposal.document_ids
                            }
                        )
                        # Do NOT call _trigger_reindex directly
                        # Let the outbox worker handle this
                    else:
                        logger.warning("Unknown proposal type: %s", proposal.proposal_type)
                        failed.append(proposal.proposal_id)
                        continue
                    
                    # Mark proposal as queued for processing by outbox worker
                    proposal.status = "queued"
                    proposal.applied_at = datetime.now(timezone.utc).isoformat()
                    applied.append(proposal.proposal_id)

                except Exception as exc:
                    logger.error("Failed to apply proposal %s: %s", proposal.proposal_id, exc)
                    # W1.1-12: Do NOT mark as applied on failure
                    # Proposal remains in 'approved' status, can be retried
                    db.rollback()
                    failed.append(proposal.proposal_id)
                    # Could set proposal.status = "failed" here if desired

            db.commit()
            logger.info("Promotion complete: %d applied, %d failed", len(applied), len(failed))

            return {
                "applied_count": len(applied),
                "applied_proposals": applied,
                "failed_count": len(failed),
                "failed_proposals": failed,
                "message": f"Successfully applied {len(applied)} proposals"
            }

        finally:
            if managed_session:
                db.close()

    def _execute_graph_mutation(self, driver, proposal: RepairProposal, db: Session) -> None:
        """Execute a graph mutation in Neo4j and record in audit log.
        
        W1.1-12 / G10-T10 / GOV-06: Fail closed on driver unavailability.
        Raises PromotionFailedError to prevent phantom APPLIED status.

        Args:
            driver: Database driver instance.
            proposal (RepairProposal): The proposal.
            db (Session): Database session instance.
            
        Raises:
            PromotionFailedError: If driver unavailable or mutation cannot be executed
            PromotionVerificationError: If postcondition verification fails
        """
        from app.exceptions import PromotionFailedError, PromotionVerificationError
        
        if not driver:
            error_msg = "Neo4j driver unavailable"
            logger.error("PROMOTION_BLOCKED: %s for proposal %s", error_msg, proposal.proposal_id)
            self._log_mutation(proposal, db, success=False, error=error_msg)
            # G10-T10 / W1.1-12: MUST raise exception to prevent APPLIED status
            raise PromotionFailedError(
                f"Cannot apply proposal {proposal.proposal_id}: {error_msg}. "
                "Graph database connection required for canonical mutations."
            )

        if not proposal.mutation_cypher or not proposal.mutation_cypher.strip():
            error_msg = f"Proposal {proposal.proposal_id} has no mutation_cypher. Cannot apply empty mutation."
            logger.error("PROMOTION_BLOCKED: %s", error_msg)
            self._log_mutation(proposal, db, success=False, error=error_msg)
            raise PromotionFailedError(error_msg)

        with driver.session(database=config.NEO4J_DATABASE) as session:
            preimage_value = None
            has_preimage = False
            if proposal.entity_id and proposal.attribute:
                try:
                    pre_rec = session.run(
                        "MATCH (n) WHERE n.id = $entity_id OR n.isin = $entity_id OR n.name = $entity_id "
                        "RETURN n[$attribute] AS prev_val LIMIT 1",
                        entity_id=proposal.entity_id,
                        attribute=proposal.attribute,
                    ).single()
                    if pre_rec is not None:
                        preimage_value = pre_rec["prev_val"]
                        has_preimage = True
                except Exception as pre_exc:
                    logger.debug("Could not read preimage for %s.%s: %s", proposal.entity_id, proposal.attribute, pre_exc)

            tx = session.begin_transaction()
            try:
                logger.info("Executing Cypher mutation for proposal %s", proposal.proposal_id)
                # Parameters for parameterized Cypher
                params = {}
                if proposal.entity_id:
                    params["entity_id"] = proposal.entity_id
                if proposal.attribute:
                    params["attribute"] = proposal.attribute

                # Execute mutation
                tx.run(proposal.mutation_cypher, **params)
                tx.commit()
                
                # B03 / G10-T11 / W1.1-12: Verify committed effect via read-back with EXACT value comparison
                if proposal.entity_id and proposal.attribute:
                    verification_result = session.run(
                        "MATCH (n {id: $entity_id}) RETURN n[$attribute] as value",
                        entity_id=proposal.entity_id,
                        attribute=proposal.attribute
                    ).single()
                    
                    if not verification_result:
                        error_msg = f"B03 verification failed: entity {proposal.entity_id} not found after commit"
                        logger.error("VERIFICATION_FAILED: %s", error_msg)
                        self._log_mutation(proposal, db, success=False, error=error_msg)
                        metrics.record_verification_result("graph", "node_not_found")  # B07
                        raise PromotionVerificationError(error_msg)
                    
                    # B03: Verify EXACT value match (C-11 integrity)
                    actual_value = verification_result["value"]
                    expected_value = proposal.corrected_value
                    
                    # Type-aware comparison for numeric values
                    if expected_value is not None:
                        # Normalize for comparison (handle string vs numeric, decimal precision)
                        actual_str = str(actual_value) if actual_value is not None else None
                        expected_str = str(expected_value)
                        
                        # B03: Try numeric comparison first for decimal precision issues
                        values_match = False
                        if actual_str == expected_str:
                            values_match = True
                        else:
                            # Try comparing as floats for numeric values
                            try:
                                actual_float = float(actual_value) if actual_value is not None else None
                                expected_float = float(expected_value)
                                # Use small epsilon for float comparison
                                if actual_float is not None and abs(actual_float - expected_float) < 1e-9:
                                    values_match = True
                            except (ValueError, TypeError):
                                # Not numeric, stick with string comparison
                                pass
                        
                        if not values_match:
                            error_msg = (
                                f"B03 value mismatch: entity {proposal.entity_id}.{proposal.attribute} "
                                f"expected '{expected_value}' but read back '{actual_value}'"
                            )
                            logger.error("VERIFICATION_FAILED: %s", error_msg)
                            self._log_mutation(proposal, db, success=False, error=error_msg)
                            metrics.record_verification_result("graph", "value_mismatch")  # B07
                            raise PromotionVerificationError(error_msg)
                    
                    # B07: Record successful verification
                    metrics.record_verification_result("graph", "success")
                    
                    # B03: Create immutable verification receipt (with preimage for deterministic rollback)
                    verification_receipt = {
                        "entity_id": proposal.entity_id,
                        "attribute": proposal.attribute,
                        "expected_value": expected_value,
                        "verified_value": actual_value,
                        "previous_value": preimage_value,
                        "has_preimage": has_preimage,
                        "verified_at": datetime.now(timezone.utc).isoformat(),
                        "mutation_id": f"mut_{uuid.uuid4().hex[:12]}",
                        "proposal_id": proposal.proposal_id
                    }
                
                self._log_mutation(
                    proposal, 
                    db, 
                    success=True,
                    verification_receipt=verification_receipt if proposal.entity_id and proposal.attribute else None
                )
                logger.info("B03: Successfully applied and verified proposal %s", proposal.proposal_id)
                
            except PromotionVerificationError:
                # Already logged, re-raise
                raise
            except Exception as exc:
                tx.rollback()
                error_msg = f"Graph mutation failed: {exc}"
                logger.error("MUTATION_ERROR: %s for proposal %s", exc, proposal.proposal_id)
                self._log_mutation(proposal, db, success=False, error=error_msg)
                raise PromotionFailedError(error_msg) from exc

    def _log_mutation(
        self,
        proposal: RepairProposal,
        db: Session,
        success: bool = True,
        error: Optional[str] = None,
        verification_receipt: Optional[Dict[str, Any]] = None
    ) -> None:
        """Log graph mutation to graph_mutations audit table.
        
        B03: Now includes verification receipt for integrity proof.

        Args:
            proposal (RepairProposal): The proposal.
            db (Session): Database session instance.
            success (bool): The success.
            error (Optional[str]): The error.
            verification_receipt (Optional[Dict[str, Any]]): B03 verification receipt with exact value proof
        """
        mutation = GraphMutation(
            mutation_id=verification_receipt.get("mutation_id") if verification_receipt else f"mut_{uuid.uuid4().hex[:12]}",
            proposal_id=proposal.proposal_id,
            mutation_cypher=proposal.mutation_cypher,
            affected_nodes=proposal.affected_nodes,
            applied_at=datetime.now(timezone.utc).isoformat(),
            applied_by="promotion_service",
            success=success,
            error=error,
            # B03 fields
            verified_value=str(verification_receipt.get("verified_value")) if verification_receipt else None,
            verification_timestamp=verification_receipt.get("verified_at") if verification_receipt else None,
            verification_receipt=verification_receipt
        )
        db.add(mutation)

    async def _trigger_reindex(self, proposal: RepairProposal, db: Session) -> Dict[str, Any]:
        """Trigger real vector store reindex for affected documents and verify completion.

        Respects W29 verified serving boundaries, re-embeds matching documents inside
        VectorStore with atomic persistence, runs a similarity search verification probe,
        invalidates the semantic cache, and records a ReindexJob receipt.
        """
        from amc_publication.vector_bridge28 import verified_mode
        from app.exceptions import PromotionVerificationError
        from app.schemas.reindex_jobs_table import ReindexJob
        from app.vector.client import get_base_vector_store

        logger.info(
            "B04: Triggering vector store reindex for proposal %s, document_ids=%s",
            proposal.proposal_id,
            proposal.document_ids,
        )

        if verified_mode() == "enforce":
            error_msg = "B04: Direct legacy vector reindex forbidden in verified mode; queue FaissGenerationStore publication."
            logger.error(error_msg)
            raise PromotionVerificationError(error_msg)

        try:
            vstore = get_base_vector_store()
            if vstore is None or getattr(vstore, "_index", None) is None:
                raise PromotionVerificationError("B04: Vector store index not initialized")
        except PromotionVerificationError:
            raise
        except Exception as exc:
            error_msg = f"B04: Failed to acquire VectorStore: {exc}"
            logger.error(error_msg)
            raise PromotionVerificationError(error_msg) from exc

        job_id = f"reindex_{uuid.uuid4().hex[:12]}"
        started_at = datetime.now(timezone.utc).isoformat()
        doc_ids = list(proposal.document_ids or [])
        document_count = len(doc_ids)

        try:
            probe_q = str(getattr(proposal, "corrected_value", None) or getattr(proposal, "entity_id", None) or "")
            reindex_stats = await vstore.reindex_documents(
                document_ids=doc_ids,
                probe_query=probe_q if probe_q and probe_q != "canonical_resync" else None,
            )
            if not reindex_stats.get("probe_verified", False):
                raise PromotionVerificationError("B04: Reindex post-write verification probe failed")

            try:
                from app.retrieval.cache import get_semantic_cache
                get_semantic_cache().clear()
            except Exception as cache_exc:
                logger.debug("Cache clear notice during reindex: %s", cache_exc)

            completed_at = datetime.now(timezone.utc).isoformat()
            receipt = {
                "job_id": job_id,
                "proposal_id": proposal.proposal_id,
                "document_ids": proposal.document_ids,
                "document_count": document_count,
                "started_at": started_at,
                "completed_at": completed_at,
                "status": "completed",
                "verified": True,
                "index_version": f"v1_{job_id}",
                "source_hash": reindex_stats.get("index_hash") or "verified",
                "reindexed_chunks": reindex_stats.get("reindexed_chunks", 0),
                "matched_document_ids": reindex_stats.get("matched_document_ids", []),
                "missing_document_ids": reindex_stats.get("missing_document_ids", []),
                "index_ntotal": reindex_stats.get("index_ntotal", 0),
                "probe_hits": reindex_stats.get("probe_hits", 0),
            }

            reindex_job = ReindexJob(
                job_id=job_id,
                proposal_id=proposal.proposal_id,
                document_ids=proposal.document_ids,
                document_count=document_count,
                status="completed",
                started_at=started_at,
                completed_at=completed_at,
                verified=True,
                verification_receipt=receipt,
            )
            db.add(reindex_job)

            logger.info(
                "B04: Reindex verified for proposal %s (job=%s, docs=%d, reindexed_chunks=%d)",
                proposal.proposal_id,
                job_id,
                document_count,
                receipt["reindexed_chunks"],
            )
            metrics.record_verification_result("reindex", "completed")
            return receipt

        except PromotionVerificationError:
            metrics.record_verification_result("reindex", "failed")
            raise
        except Exception as exc:
            error_msg = f"B04: Reindex verification failed for proposal {proposal.proposal_id}: {exc}"
            logger.error(error_msg)
            metrics.record_verification_result("reindex", "failed")
            failed_job = ReindexJob(
                job_id=job_id,
                proposal_id=proposal.proposal_id,
                document_ids=proposal.document_ids,
                document_count=document_count,
                status="failed",
                started_at=started_at,
                completed_at=datetime.now(timezone.utc).isoformat(),
                verified=False,
                error=error_msg,
            )
            db.add(failed_job)
            raise PromotionVerificationError(error_msg) from exc
