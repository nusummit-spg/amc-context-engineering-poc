# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
# 
# Author: NuSummit Developers
#
# ===========================================================================

"""
correction_patch_layer.py
=========================
Shadow correction layer providing immediate, reversible overrides to canonical facts.
Ensures user feedback corrections are immediately visible in retrieval context (<50ms)
before weekly governance review promotes them to the canonical Neo4j knowledge graph.
Backed by Redis with an in-memory fallback.
"""

import json
import logging
import os
import re
import threading
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Dict, List, Optional
import warnings
from app.monitoring.patch_metrics import get_patch_metrics  # GAP 2: Metrics

logger = logging.getLogger("app.graph.correction_patch_layer")


class PatchStatus(str, Enum):
    """
    B01: Authoritative patch lifecycle states.
    
    Normal flow:
    PENDING -> APPROVED -> STAGED -> VERIFIED -> ACTIVE
    
    Terminal states:
    REJECTED - Declined by reviewer
    FAILED - Technical failure during promotion
    ROLLED_BACK - Reverted after deployment
    SUPERSEDED - Replaced by newer version
    """
    # Initial state
    PENDING = "PENDING"              # Created, awaiting approval
    
    # Approval states  
    APPROVED = "APPROVED"            # Human approved, not yet published
    
    # Publication states
    STAGED = "STAGED"                # Queued for publication
    VERIFIED = "VERIFIED"            # Published and verified
    ACTIVE = "ACTIVE"                # Serving in answers (requires VERIFIED + receipt)
    
    # Terminal/failure states
    REJECTED = "REJECTED"            # Declined by reviewer
    FAILED = "FAILED"                # Technical failure
    ROLLED_BACK = "ROLLED_BACK"     # Reverted after deployment
    SUPERSEDED = "SUPERSEDED"        # Replaced by newer version


# B01: Allowed state transitions
ALLOWED_TRANSITIONS = {
    PatchStatus.PENDING: [PatchStatus.APPROVED, PatchStatus.REJECTED],
    PatchStatus.APPROVED: [PatchStatus.STAGED, PatchStatus.REJECTED],
    PatchStatus.STAGED: [PatchStatus.VERIFIED, PatchStatus.FAILED],
    PatchStatus.VERIFIED: [PatchStatus.ACTIVE, PatchStatus.FAILED],
    PatchStatus.ACTIVE: [PatchStatus.ROLLED_BACK, PatchStatus.SUPERSEDED],
    # Terminal states have no valid transitions
    PatchStatus.REJECTED: [],
    PatchStatus.FAILED: [],
    PatchStatus.ROLLED_BACK: [],
    PatchStatus.SUPERSEDED: [],
}


class StateTransitionError(Exception):
    """B01: Raised when invalid state transition attempted."""
    pass


@dataclass
class CorrectionPatch:
    """
    Represents a single fact correction patch with B01 state machine.
    
    Normal lifecycle:
    PENDING -> APPROVED -> STAGED -> VERIFIED -> ACTIVE
    
    Terminal states:
    REJECTED, FAILED, ROLLED_BACK, SUPERSEDED
    """
    patch_id: str
    entity_id: str
    attribute: str
    canonical_value: Any
    corrected_value: Any
    confidence: float
    provenance: Dict[str, Any]
    
    # B01: State machine (replaces simple approved boolean)
    status: PatchStatus = PatchStatus.PENDING
    
    # B01: Backward compatibility - computed from status
    approved: bool = False  # Computed property
    
    # B01: Timestamps for state transitions
    approved_at: Optional[str] = None
    staged_at: Optional[str] = None
    verified_at: Optional[str] = None
    activated_at: Optional[str] = None
    
    # B01: Publication receipts
    publication_receipt: Optional[Dict[str, Any]] = None
    active_dataset_version: Optional[str] = None
    active_corpus_version: Optional[str] = None
    
    # Versioning fields for conflict resolution
    version: int = 1  # Monotonic version counter
    supersedes_patch_id: Optional[str] = None  # Tracks patch lineage
    superseded_by_patch_id: Optional[str] = None  # Bidirectional link
    conflict_resolution_reason: Optional[str] = None  # Audit trail for auto-resolution
    source_type: str = "user_feedback"  # "user_feedback" or "regulatory"
    
    created_at: str = ""
    expires_at: Optional[str] = None
    
    def __post_init__(self):
        """Set created_at if not provided and sync approved from status."""
        if not self.created_at:
            self.created_at = datetime.now(timezone.utc).isoformat() + "Z"
        # Sync approved from status for backward compatibility
        self.approved = self.status in [
            PatchStatus.APPROVED,
            PatchStatus.STAGED,
            PatchStatus.VERIFIED,
            PatchStatus.ACTIVE
        ]
    
    def can_serve(self) -> bool:
        """B01: Check if patch can serve in answers.
        
        Only ACTIVE patches with verified publication can serve.
        """
        return (
            self.status == PatchStatus.ACTIVE and
            self.publication_receipt is not None and
            self.verified_at is not None
        )
    
    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for storage."""
        return {
            "patch_id": self.patch_id,
            "entity_id": self.entity_id,
            "attribute": self.attribute,
            "canonical_value": self.canonical_value,
            "corrected_value": self.corrected_value,
            "confidence": self.confidence,
            "provenance": self.provenance,
            "status": self.status.value if hasattr(self.status, 'value') else str(self.status),
            "approved": self.approved,
            "approved_at": self.approved_at,
            "staged_at": self.staged_at,
            "verified_at": self.verified_at,
            "activated_at": self.activated_at,
            "publication_receipt": self.publication_receipt,
            "active_dataset_version": self.active_dataset_version,
            "active_corpus_version": self.active_corpus_version,
            "version": self.version,
            "supersedes_patch_id": self.supersedes_patch_id,
            "superseded_by_patch_id": self.superseded_by_patch_id,
            "conflict_resolution_reason": self.conflict_resolution_reason,
            "source_type": self.source_type,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
        }


class CorrectionPatchLayer:
    """
    Shadow correction layer storing temporary and approved fact corrections.
    """
    DEFAULT_TTL_DAYS = 7

    CHECKABLE_ATTRIBUTES = [
        "TER", "NAV", "AUM", "5yr_return", "3yr_return", "1yr_return",
        "expense_ratio", "exit_load", "minimum_investment", "sharpe_ratio",
        "alpha", "beta", "risk_grade", "fund_manager", "benchmark"
    ]

    def __init__(self, redis_client: Any = None, ttl_days: int = DEFAULT_TTL_DAYS, session_factory: Any = None):
        """Initialize a new instance of CorrectionPatchLayer.

        Args:
            redis_client (Any): The redis client.
            ttl_days (int): Collection or list of ttl days.
            session_factory (Any): SQLAlchemy session factory for the durable patch table
                (defaults to app.core.database.SessionLocal).
        """
        self.redis = redis_client
        self.ttl_days = ttl_days
        self.ttl_seconds = ttl_days * 86400
        self._lock = threading.Lock()
        # In-memory storage fallback when Redis is absent
        self._mem_store: Dict[str, Dict[str, Any]] = {}
        self._session_factory = session_factory

    # ── Durable store (correction_patches table) ───────────────────────────
    # Memory and Redis are caches. The table is what survives a restart and what every worker reads, so a
    # promoted patch keeps serving after a reload and a rollback in one worker stops it everywhere.

    def _sessions(self):
        if self._session_factory is None:
            from app.core.database import SessionLocal
            self._session_factory = SessionLocal
        return self._session_factory

    def _db_save(self, patch_dict: Dict[str, Any]) -> None:
        try:
            from app.schemas.correction_patches_table import CorrectionPatchRecord
            status = patch_dict.get("status")
            status = status.value if hasattr(status, "value") else str(status or PatchStatus.PENDING.value)
            with self._sessions()() as db:
                row = db.get(CorrectionPatchRecord, patch_dict["patch_id"])
                if row is None:
                    row = CorrectionPatchRecord(patch_id=patch_dict["patch_id"])
                    db.add(row)
                row.entity_id = str(patch_dict.get("entity_id") or "")[:256]
                row.attribute = str(patch_dict.get("attribute") or "")[:64]
                row.status = status
                row.payload_json = json.dumps(patch_dict, default=str)
                row.updated_at = datetime.now(timezone.utc).isoformat()
                db.commit()
            logger.info("PATCH_PERSISTED: %s status=%s (%s.%s)", patch_dict["patch_id"], status,
                        patch_dict.get("entity_id"), patch_dict.get("attribute"))
        except Exception as exc:
            logger.warning("Durable patch write failed for %s (serving continues from memory/Redis): %s",
                           patch_dict.get("patch_id"), exc)

    def _db_delete(self, patch_id: Optional[str] = None) -> None:
        try:
            from app.schemas.correction_patches_table import CorrectionPatchRecord
            with self._sessions()() as db:
                q = db.query(CorrectionPatchRecord)
                if patch_id is not None:
                    q = q.filter(CorrectionPatchRecord.patch_id == patch_id)
                q.delete(synchronize_session=False)
                db.commit()
        except Exception as exc:
            logger.warning("Durable patch delete failed for %s: %s", patch_id or "<all>", exc)

    def _db_load_all(self) -> Optional[List[Dict[str, Any]]]:
        """Every durable patch, or None when the table cannot be read (callers then use memory/Redis only)."""
        try:
            from app.schemas.correction_patches_table import CorrectionPatchRecord
            with self._sessions()() as db:
                return [json.loads(r.payload_json) for r in db.query(CorrectionPatchRecord).all()]
        except Exception as exc:
            logger.warning("Durable patch store unreadable; serving from memory/Redis only (a restart will lose ACTIVE patches): %s", exc)
            return None

    def patch_generation(self) -> str:
        """Changes whenever any patch is created, transitioned or deleted, in any worker."""
        try:
            from sqlalchemy import func
            from app.schemas.correction_patches_table import CorrectionPatchRecord
            with self._sessions()() as db:
                count, latest = db.query(func.count(CorrectionPatchRecord.patch_id),
                                         func.max(CorrectionPatchRecord.updated_at)).one()
            return f"{count}:{latest or ''}"
        except Exception as exc:
            logger.warning("Could not read the patch generation; cached answers are not tied to patch changes this request: %s", exc)
            return "unavailable"

    @staticmethod
    def _from_dict(data: Dict[str, Any]) -> "CorrectionPatch":
        data = dict(data)
        try:
            data["status"] = PatchStatus(data.get("status") or PatchStatus.PENDING.value)
        except ValueError:
            pass
        return CorrectionPatch(**data)
    
    def _key(self, patch_id: str) -> str:
        """Key.

        Args:
            patch_id (str): Unique identifier of the patch.

        Returns:
            str: Resulting str instance.
        """
        return f"patch:{patch_id}"

    def _make_key(self, entity_id: str, attribute: str) -> str:
        """Make key.

        Args:
            entity_id (str): Unique identifier of the entity.
            attribute (str): The attribute.

        Returns:
            str: Resulting str instance.
        """
        return f"patch:{entity_id.strip()}:{attribute.strip()}"

    def _is_expired(self, patch: CorrectionPatch) -> bool:
        """Check whether expired.

        Args:
            patch (CorrectionPatch): The patch.

        Returns:
            bool: True if condition is met or operation succeeded, False otherwise.
        """
        if patch.approved or not patch.expires_at:
            return False
        try:
            exp_dt = datetime.fromisoformat(patch.expires_at.replace("Z", ""))
            return datetime.utcnow() > exp_dt
        except Exception:
            return False

    def add_correction(
        self,
        entity_id: str,
        attribute: str,
        canonical_value: Any,
        corrected_value: Any,
        confidence: float,
        provenance: Optional[Dict[str, Any]] = None,
        approved: bool = False,
        source_type: str = "user_feedback",  # NEW: For conflict resolution
    ) -> dict:  # Changed return type from str to dict (GAP 1)
        """Add or update a correction patch with conflict detection.

        Returns dict with keys: patch_id, conflict_detected, conflict_report, resolution, status

        Args:
            entity_id (str): Unique identifier of the entity.
            attribute (str): The attribute.
            canonical_value (Any): The canonical value.
            corrected_value (Any): The corrected value.
            confidence (float): The confidence.
            provenance (Optional[Dict[str, Any]]): The provenance.
            approved (bool): The approved.
            source_type (str): The source type.

        Returns:
            dict: Dictionary containing result data or status.
        """
        # Step 0: Deduplication check - if identical patch already exists, reuse it
        existing_patch = self.get_correction(entity_id, attribute)
        if existing_patch and existing_patch.corrected_value == corrected_value:
            logger.info(
                "Exact duplicate patch found for %s.%s (%s), reusing existing patch %s",
                entity_id, attribute, corrected_value, existing_patch.patch_id
            )
            return {
                "patch_id": existing_patch.patch_id,
                "conflict_detected": False,
                "conflict_report": None,
                "resolution": None,
                "status": "reused"
            }

        # Step 1: Detect conflicts (GAP 1). Defaults first: if the resolver is unavailable or raises early, the
        # patch is still created as version 1 instead of failing with UnboundLocalError below.
        version = 1
        supersedes_patch_id = None
        conflict_resolution_reason = None
        try:
            from amc_repair.conflict_resolver import get_conflict_resolver
            conflict_resolver = get_conflict_resolver()
            
            new_patch_dict = {
                "entity_id": entity_id,
                "attribute": attribute,
                "canonical_value": canonical_value,
                "corrected_value": corrected_value,
                "confidence": confidence,
                "source_type": source_type,
                "provenance": provenance or {},
            }
            
            import inspect
            raw_conflict = conflict_resolver.detect_conflict(self, new_patch_dict)
            if inspect.iscoroutine(raw_conflict):
                import asyncio
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    loop = None
                if loop and loop.is_running():
                    raw_conflict.close()
                    conflict = None
                else:
                    conflict = asyncio.run(raw_conflict)
            else:
                conflict = raw_conflict
            
            # Step 2: Resolve conflict (if detected)
            resolution = None
            version = 1
            supersedes_patch_id = None
            conflict_resolution_reason = None
            
            if conflict:
                import asyncio
                resolution = asyncio.run(conflict_resolver.resolve_conflict(self, conflict))
                
                if resolution["resolution"] == "pending_human_review":
                    logger.warning("❓ Conflict escalated to human review: %s", resolution["conflict_id"])
                    return {
                        "patch_id": None,
                        "conflict_detected": True,
                        "conflict_report": conflict,
                        "resolution": resolution,
                        "status": "pending_human_review"
                    }
                
                if resolution["resolution"] == "rejected":
                    logger.info("❌ New patch rejected due to conflict: %s", resolution["reason"])
                    return {
                        "patch_id": None,
                        "conflict_detected": True,
                        "conflict_report": conflict,
                        "resolution": resolution,
                        "status": "rejected"
                    }
                
                # Auto-resolved: update versioning
                version = resolution.get("new_version", 1)
                supersedes_patch_id = resolution.get("superseded_patch_id")
                conflict_resolution_reason = conflict.recommended_action
                
        except Exception as e:
            logger.debug("Conflict detection disabled or error: %s", e)
            conflict = None
            resolution = None
        
        # Step 3: Create patch with versioning fields
        patch_id = f"patch_{uuid.uuid4().hex[:12]}"
        patch_key = self._make_key(entity_id, attribute)

        now = datetime.utcnow()
        expires_at = None if approved else (now + timedelta(days=self.ttl_days)).isoformat() + "Z"

        patch = CorrectionPatch(
            patch_id=patch_id,
            entity_id=entity_id.strip(),
            attribute=attribute.strip(),
            canonical_value=canonical_value,
            corrected_value=corrected_value,
            confidence=round(float(confidence), 3),
            provenance=provenance or {},
            status=PatchStatus.APPROVED if approved else PatchStatus.PENDING,
            approved=approved,
            created_at=now.isoformat() + "Z",
            expires_at=expires_at,
            version=version,  # NEW
            supersedes_patch_id=supersedes_patch_id,  # NEW
            superseded_by_patch_id=None,  # NEW
            conflict_resolution_reason=conflict_resolution_reason,  # NEW
            source_type=source_type,  # NEW
        )

        patch_dict = asdict(patch)
        patch_json = json.dumps(patch_dict)

        written_to_redis = False
        if self.redis is not None:
            try:
                self.redis.set(patch_key, patch_json)
                if not approved:
                    self.redis.expire(patch_key, self.ttl_seconds)
                written_to_redis = True
                logger.info("✅ Wrote patch %s v%d to Redis key %s (approved=%s)", 
                           patch_id, version, patch_key, approved)
            except Exception as exc:
                logger.warning("Redis set failed, falling back to memory: %s", exc)

        with self._lock:
            self._mem_store[patch_key] = patch_dict
        self._db_save(patch_dict)
        logger.info("PATCH_CREATED: %s for %s.%s -> %s (confidence=%.3f, status=%s, redis=%s, source=%s)",
                    patch_id, patch.entity_id, patch.attribute, patch.corrected_value, patch.confidence,
                    getattr(patch.status, "value", patch.status), written_to_redis, source_type)

        # GAP 2: Track patch confidence
        metrics = get_patch_metrics()
        metrics.record_patch_confidence(patch.confidence)
        
        # GAP 2: Track conflicts (if conflict resolver integrated)
        if conflict:
            metrics.record_patch_conflict(resolution["resolution"])

        return {
            "patch_id": patch_id,
            "conflict_detected": conflict is not None,
            "conflict_report": conflict,
            "resolution": resolution,
            "status": "created"
        }

    def get_correction(self, entity_id: str, attribute: str) -> Optional[CorrectionPatch]:
        """Retrieve correction.

        Args:
            entity_id (str): Unique identifier of the entity.
            attribute (str): The attribute.

        Returns:
            Optional[CorrectionPatch]: Matching object or record if found, None otherwise.
        """
        patch_key = self._make_key(entity_id, attribute)

        # 1. Try Redis
        if self.redis is not None:
            try:
                patch_json = self.redis.get(patch_key)
                if patch_json:
                    data = json.loads(patch_json)
                    patch = CorrectionPatch(**data)
                    if not self._is_expired(patch):
                        return patch
            except Exception as exc:
                logger.debug("Redis get notice: %s", exc)

        # 2. Fall back to in-memory store
        with self._lock:
            data = self._mem_store.get(patch_key)
            if data:
                patch = CorrectionPatch(**data)
                if not self._is_expired(patch):
                    return patch
                else:
                    del self._mem_store[patch_key]

        # 3. Durable store (after a restart memory is empty): the most recently created live patch
        e_key, a_key = entity_id.strip(), attribute.strip()
        candidates = [p for p in self.get_all_patches() if p.entity_id == e_key and p.attribute == a_key]
        if candidates:
            return max(candidates, key=lambda p: p.created_at or "")
        return None

    def get_patch_by_id(self, patch_id: str) -> Optional[CorrectionPatch]:
        """Retrieve patch by id.

        Args:
            patch_id (str): Unique identifier of the patch.

        Returns:
            Optional[CorrectionPatch]: Matching object or record if found, None otherwise.
        """
        for patch in self.get_all_patches():
            if patch.patch_id == patch_id:
                return patch
        return None

    def get_all_patches(self) -> List[CorrectionPatch]:
        """Retrieve all patches.

        Returns:
            List[CorrectionPatch]: List of resulting items or records.
        """
        patches: List[CorrectionPatch] = []
        seen_keys = set()
        seen_patch_ids = set()

        # Durable rows win: they carry the latest status written by ANY worker (memory may be stale or empty).
        for data in self._db_load_all() or []:
            try:
                p = self._from_dict(data)
            except Exception as exc:
                logger.warning("Skipping unreadable durable patch row: %s", exc)
                continue
            if p.patch_id in seen_patch_ids or self._is_expired(p):
                continue
            seen_patch_ids.add(p.patch_id)
            patches.append(p)

        if self.redis is not None:
            try:
                cursor = 0
                while True:
                    cursor, keys = self.redis.scan(cursor=cursor, match="patch:*", count=100)
                    for k in keys:
                        seen_keys.add(k)
                        val = self.redis.get(k)
                        if val:
                            try:
                                p = CorrectionPatch(**json.loads(val))
                                if not self._is_expired(p) and p.patch_id not in seen_patch_ids:
                                    seen_patch_ids.add(p.patch_id)
                                    patches.append(p)
                            except Exception:
                                pass
                    if cursor == 0:
                        break
            except Exception as exc:
                logger.warning("Redis scan failed; reading patches from the durable store and memory: %s", exc)

        with self._lock:
            for k, data in list(self._mem_store.items()):
                if k not in seen_keys:
                    p = CorrectionPatch(**data)
                    if not self._is_expired(p):
                        if p.patch_id not in seen_patch_ids:
                            seen_patch_ids.add(p.patch_id)
                            patches.append(p)
                    else:
                        del self._mem_store[k]

        return patches

    _ENTITY_WRAPPER_TOKENS = frozenset({
        "fund", "scheme", "etf", "plan", "company", "co", "ltd", "limited",
        "inc", "corp", "corporation", "services", "service", "pvt", "private",
        "the", "of", "and", "option", "growth", "direct", "regular", "idcw",
        "dividend", "payout", "reinvestment", "series", "class",
    })
    _GENERIC_ALIAS_BLOCKLIST = frozenset({
        "the", "a", "an", "of", "and", "in", "on", "for", "to",
        "icici", "hdfc", "kotak", "sbi", "axis", "uti", "tata", "nippon", "dsp", "absl", "mirae",
        "mid cap fund", "large cap fund", "small cap fund", "growth plan", "direct plan", "regular plan",
    })

    @staticmethod
    def _is_chunk_or_doc_id(val: str) -> bool:
        low = (val or "").strip().lower()
        return low.startswith("mutual_fund_data_chunk_") or low.endswith((".csv", ".txt", ".pdf"))

    @staticmethod
    def _normalize_query_text(text: Optional[str]) -> str:
        """Normalize query text for resilient patch provenance comparison."""
        return " ".join(re.sub(r"[^\w\s]|_", " ", (text or "").lower()).split())

    @classmethod
    def _core_entity_tokens(cls, text: Optional[str]) -> set[str]:
        """Extract distinctive core tokens after canonicalizing wrappers and AMC abbreviations."""
        norm = re.sub(r"\basset\s+management\b", "amc", (text or "").lower())
        words = re.sub(r"[^\w\s]|_", " ", norm).split()
        return {w for w in words if w and w not in cls._ENTITY_WRAPPER_TOKENS}

    @classmethod
    def _patch_matches(
        cls,
        patch: CorrectionPatch,
        entity_id: Optional[str] = None,
        query_text: Optional[str] = None,
    ) -> bool:
        """Match patch against entity IDs, provenance aliases, core entity tokens, or query text."""
        prov = patch.provenance if isinstance(patch.provenance, dict) else {}
        if query_text and prov.get("query_text"):
            if cls._normalize_query_text(query_text) == cls._normalize_query_text(str(prov.get("query_text"))):
                return True

        target = (entity_id or "").strip().lower()
        if not target:
            return False
        if cls._is_chunk_or_doc_id(target) and not cls._is_chunk_or_doc_id(patch.entity_id or ""):
            return False

        aliases = prov.get("entity_aliases") or []
        p_ename = str(prov.get("entity_name") or "").strip()
        primary_names = {str(patch.entity_id or "").strip().lower(), p_ename.lower()}
        candidates = [patch.entity_id or "", p_ename, *(str(a) for a in aliases if a)]
        t_core = cls._core_entity_tokens(target)

        for raw in candidates:
            c = raw.strip().lower()
            if not c:
                continue
            if c not in primary_names and (c in cls._GENERIC_ALIAS_BLOCKLIST or cls._is_chunk_or_doc_id(c)):
                continue
            if c == target:
                return True
            c_core = cls._core_entity_tokens(c)
            if t_core and c_core:
                if t_core == c_core:
                    return True
                # Only match partial name if the extra tokens are pure corporate/plan wrappers (never a different fund sub-category like 'fmcg' vs 'large mid cap')
                if (c in primary_names or len(c_core) >= 2) and (t_core < c_core or c_core < t_core):
                    # Ensure strict subset only differs on plan/corporate wrappers (handled above via _ENTITY_WRAPPER_TOKENS)
                    # Wait: t_core already excludes _ENTITY_WRAPPER_TOKENS, so different sub-strategies won't be subsets!
                    if min(len(t_core), len(c_core)) >= 2 and (len(t_core) == 1 or len(c_core) == 1 or abs(len(t_core) - len(c_core)) <= 1):
                        smaller, larger = (t_core, c_core) if len(t_core) < len(c_core) else (c_core, t_core)
                        if smaller >= {"icici", "prudential"} and len(smaller) == 2 and len(larger) >= 4:
                            continue
                        return True
        return False

    def get_patches_for_entity(
        self,
        entity_id: str,
        query_text: Optional[str] = None,
    ) -> List[CorrectionPatch]:
        """Retrieve patches matching entity_id, aliases, core tokens, or original query_text."""
        target = (entity_id or "").strip()
        if not target and not (query_text and query_text.strip()):
            return []
        all_p = self.get_all_patches()
        return [p for p in all_p if self._patch_matches(p, target, query_text=query_text)]

    def get_patches_for_query(
        self,
        entity_ids: Optional[List[str]] = None,
        query_text: Optional[str] = None,
    ) -> List[CorrectionPatch]:
        """Retrieve unique patches matching any entity key or the original query text."""
        all_p = self.get_all_patches()
        matched: List[CorrectionPatch] = []
        seen_ids: set[str] = set()
        keys = [e for e in (entity_ids or []) if e and str(e).strip()] or [None]
        for eid in keys:
            for p in all_p:
                if p.patch_id not in seen_ids and self._patch_matches(p, eid, query_text=query_text):
                    seen_ids.add(p.patch_id)
                    matched.append(p)
        return matched

    def get_all_pending(self) -> List[CorrectionPatch]:
        """Retrieve all pending.

        Returns:
            List[CorrectionPatch]: List of resulting items or records.
        """
        return [p for p in self.get_all_patches() if not p.approved]

    def apply_patches_to_context(
        self,
        entities: List[str],
        retrieval_context: str,
        query: Optional[str] = None,
    ) -> str:
        """Convert apply patches into context.

        Args:
            entities (List[str]): List of entity identifiers or objects.
            retrieval_context (str): The retrieval context.
            query (Optional[str]): Optional user query text for query-level patch matching.

        Returns:
            str: Resulting str instance.
        """
        if (not entities and not query) or not retrieval_context:
            return retrieval_context

        correction_blocks = []
        found_patches = set()

        for patch in self.get_patches_for_query(entity_ids=entities, query_text=query):
            if patch.patch_id in found_patches:
                continue
            # W18-04 FIX: Use is_serving_eligible instead of patch.approved
            # This ensures patch is ACTIVE + has verified receipt + not revoked
            if not is_serving_eligible(patch, tenant="default"):
                continue
            found_patches.add(patch.patch_id)
            orig_note = (
                f"; replaces previous value {patch.canonical_value}"
                if patch.canonical_value not in (None, "", "canonical", "None")
                else ""
            )
            block = (
                f"\n[CORRECTION PATCH APPLIED: {patch.attribute} = {patch.corrected_value} "
                f"(supersedes prior context{orig_note})]\n"
                f"[CORRECTION - {patch.attribute}]\n"
                f"Entity: {patch.entity_id}\n"
                f"Corrected Value: {patch.corrected_value}\n"
                f"Original Value: {patch.canonical_value}\n"
                f"Confidence: {patch.confidence:.2f}\n"
                f"Approved: Yes\n"
                f"Source: {patch.provenance.get('source', 'Governance Review')}\n"
                f"Created: {patch.created_at}\n"
            )
            correction_blocks.append(block)

        if not correction_blocks:
            return retrieval_context

        header = (
            "\n═══════════════════════════════════════════\n"
            "🔧 ACTIVE CORRECTIONS (Priority Override)\n"
            "═══════════════════════════════════════════\n"
        )
        return header + "\n".join(correction_blocks) + "\n\n" + retrieval_context

    def promote_to_permanent(
        self,
        patch_id: str,
        neo4j_session: Any = None
    ) -> bool:
        """Convert promote into permanent.

        Args:
            patch_id (str): Unique identifier of the patch.
            neo4j_session (Any): The neo4j session.

        Returns:
            bool: True if condition is met or operation succeeded, False otherwise.
        """
        warnings.warn(
            "promote_to_permanent performs direct Neo4j writes outside the "
            "Journal/PublicationWorker pipeline and is deprecated (W21-06). "
            "Use governance.py + Journal instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        target_patch = self.get_patch_by_id(patch_id)
        if not target_patch:
            logger.error("Cannot promote: Patch %s not found", patch_id)
            return False

        if target_patch.approved:
            logger.info("Patch %s is already approved and permanent; skipping promotion", patch_id)
            return True

        patch_key = self._make_key(target_patch.entity_id, target_patch.attribute)

        # 1. Update canonical Neo4j graph if session provided
        if neo4j_session is not None:
            try:
                neo4j_session.run(
                    """
                    MATCH (e:Entity)
                    WHERE (e.dedup_key = $entity_id OR e.isin = $entity_id OR e.text = $entity_id)
                    MATCH (e)-[:HAS_FACT]->(f:Fact {attribute: $attribute})
                    SET f.value = $new_value,
                        f.updated_at = datetime(),
                        f.updated_by = 'governance_approval',
                        f.source = $source
                    """,
                    parameters={
                        "entity_id": target_patch.entity_id,
                        "attribute": target_patch.attribute,
                        "new_value": str(target_patch.corrected_value),
                        "source": target_patch.provenance.get("source", "Feedback correction")
                    }
                )
                # Direct property mutation on node (Scheme/Fund)
                neo4j_session.run(
                    f"""
                    MATCH (e) WHERE (e.dedup_key = $entity_id OR e.isin = $entity_id OR e.id = $entity_id OR e.name = $entity_id)
                    SET e.{target_patch.attribute} = $new_value,
                        e.{target_patch.attribute}_updated_at = datetime()
                    """,
                    parameters={
                        "entity_id": target_patch.entity_id,
                        "new_value": str(target_patch.corrected_value)
                    }
                )
                # Cleanup virtual shadow patch overlay now that canonical node is mutated
                neo4j_session.run(
                    """
                    MATCH (p:ShadowPatch {patch_id: $patch_id})
                    DETACH DELETE p
                    """,
                    parameters={"patch_id": patch_id}
                )
                logger.info("Promoted patch %s to canonical Neo4j graph for %s.%s",
                            patch_id, target_patch.entity_id, target_patch.attribute)
            except Exception as exc:
                logger.warning("Neo4j canonical write notice: %s", exc)

        # 2. Update status in stores
        target_patch.approved = True
        target_patch.expires_at = None
        updated_dict = asdict(target_patch)
        updated_json = json.dumps(updated_dict)

        if self.redis is not None:
            try:
                self.redis.set(patch_key, updated_json)
                self.redis.persist(patch_key)
            except Exception as exc:
                logger.warning("Redis persist failed (memory copy kept): %s", exc)

        with self._lock:
            self._mem_store[patch_key] = updated_dict
            self._mem_store[patch_id] = updated_dict
        self._db_save(target_patch.to_dict())

        # GAP 2: Track promotion
        try:
            metrics = get_patch_metrics()
            raw_created = target_patch.created_at.replace("Z", "+00:00")
            created_dt = datetime.fromisoformat(raw_created)
            now_dt = datetime.now(timezone.utc)
            if created_dt.tzinfo is None:
                created_dt = created_dt.replace(tzinfo=timezone.utc)
            time_to_promote_seconds = max(0.0, (now_dt - created_dt).total_seconds())
            metrics.record_patch_promotion(
                entity_id=target_patch.entity_id,
                attribute=target_patch.attribute,
                time_to_promote_seconds=time_to_promote_seconds
            )
        except Exception as m_exc:
            logger.debug("Metrics promotion recording notice: %s", m_exc)

        logger.info("🎯 Patch %s promoted to permanent (v%d)", patch_id, target_patch.version)
        return True

    def delete_patch(self, patch_id: str) -> bool:
        """Delete patch.

        Args:
            patch_id (str): Unique identifier of the patch.

        Returns:
            bool: True if condition is met or operation succeeded, False otherwise.
        """
        target_patch = self.get_patch_by_id(patch_id)
        if not target_patch:
            return False

        patch_key = self._make_key(target_patch.entity_id, target_patch.attribute)
        if self.redis is not None:
            try:
                self.redis.delete(patch_key)
            except Exception as exc:
                logger.warning("Redis delete failed: %s", exc)

        with self._lock:
            for k, v in list(self._mem_store.items()):
                if k == patch_key or k == patch_id or (isinstance(v, dict) and v.get("patch_id") == patch_id):
                    self._mem_store.pop(k, None)
        self._db_delete(patch_id)

        logger.info("Deleted patch %s (%s)", patch_id, patch_key)
        return True

    def clear_all(self) -> None:
        """Clears all patches from memory, Redis and the durable table (useful for test isolation)."""
        with self._lock:
            self._mem_store.clear()
        self._db_delete()
        if self.redis is not None:
            try:
                for k in self.redis.scan_iter("patch:*"):
                    self.redis.delete(k)
            except Exception as exc:
                logger.warning("Redis clear failed: %s", exc)

    def approve_patch(self, patch_id: str, neo4j_session: Any = None) -> bool:
        # """Alias for promote_to_permanent.

        # Args:
        #     patch_id (str): Unique identifier of the patch.
        #     neo4j_session (Any): The neo4j session.

        # Returns:
        #     bool: True if condition is met or operation succeeded, False otherwise.
        # """
        # return self.promote_to_permanent(patch_id, neo4j_session=neo4j_session)
        """DISABLED — W21-06 / PUB04: This was an alias for promote_to_permanent
        which performs direct Neo4j writes outside the Journal/PublicationWorker pipeline.

        All canonical graph writes must go through:
            Journal.submit() → PublicationWorker.run_once()

        Use POST /governance/approve/{patch_id} to record approval, then
        POST /governance/promote/{patch_id} to enqueue the v2 publication job.
        """
        raise RuntimeError(
            "CorrectionPatchLayer.approve_patch is disabled (W21-06). "
            "Use the governance API + Journal pipeline for all canonical writes."
        )

    def get_active_patches(self, entity_id: Optional[str] = None) -> List[CorrectionPatch]:
        """Returns all non-expired, approved patches, optionally filtered by entity_id.

        Args:
            entity_id (Optional[str]): Unique identifier of the entity.

        Returns:
            List[CorrectionPatch]: List of resulting items or records.
        """
        patches = [p for p in self.get_all_patches() if p.approved]
        if entity_id:
            patches = [p for p in patches if p.entity_id == entity_id.strip()]
        return patches

    # B01: State machine methods
    async def transition_patch(
        self,
        patch_id: str,
        new_status: PatchStatus,
        actor: Optional[str] = None,
        receipt: Optional[Dict[str, Any]] = None
    ) -> bool:
        """B01: Transition patch to new status with validation.
        
        Validates that the transition is allowed and updates timestamps.
        
        Args:
            patch_id: Patch ID to transition
            new_status: Target status
            actor: Username/identity performing transition
            receipt: Publication receipt (for VERIFIED/ACTIVE transitions)
        
        Returns:
            True if transition successful
            
        Raises:
            StateTransitionError: If transition not allowed
        """
        target_patch = self.get_patch_by_id(patch_id)
        if not target_patch:
            logger.error("PATCH_TRANSITION_MISS: Patch %s not found", patch_id)
            return False
        
        # B01: Validate transition
        current_status = target_patch.status if hasattr(target_patch, 'status') else PatchStatus.APPROVED
        if isinstance(current_status, str):
            current_status = PatchStatus(current_status)
        
        allowed = ALLOWED_TRANSITIONS.get(current_status, [])
        if new_status not in allowed:
            raise StateTransitionError(
                f"Invalid transition from {current_status} to {new_status}. "
                f"Allowed transitions: {allowed}"
            )
        
        # Update status
        old_status = current_status
        target_patch.status = new_status
        
        # B01: Update transition timestamps
        now = datetime.now(timezone.utc).isoformat() + "Z"
        if new_status == PatchStatus.APPROVED:
            target_patch.approved_at = now
            target_patch.approved_by = actor
        elif new_status == PatchStatus.STAGED:
            target_patch.staged_at = now
        elif new_status == PatchStatus.VERIFIED:
            target_patch.verified_at = now
            if receipt:
                target_patch.publication_receipt = receipt
        elif new_status == PatchStatus.ACTIVE:
            target_patch.activated_at = now
            if receipt:
                target_patch.publication_receipt = receipt
        
        # Update store
        await self._update_patch(patch_id, target_patch)
        
        logger.info(
            "PATCH_TRANSITION: Patch %s: %s → %s (actor=%s)",
            patch_id, old_status, new_status, actor or "system"
        )
        return True
    
    async def approve_patch(self, patch_id: str, actor: Optional[str] = None) -> bool:
        """B01: Approve patch (PENDING → APPROVED).
        
        Args:
            patch_id: Unique identifier of the patch.
            actor: Username performing approval

        Returns:
            bool: True if transition successful
        """
        try:
            return await self.transition_patch(patch_id, PatchStatus.APPROVED, actor=actor)
        except StateTransitionError as e:
            logger.error("PATCH_APPROVE_INVALID: Cannot approve %s: %s", patch_id, e)
            return False
    
    async def reject_patch(self, patch_id: str, actor: Optional[str] = None) -> bool:
        """B01: Reject patch (PENDING/APPROVED → REJECTED).
        
        Args:
            patch_id: Unique identifier of the patch.
            actor: Username performing rejection

        Returns:
            bool: True if transition successful
        """
        try:
            success = await self.transition_patch(patch_id, PatchStatus.REJECTED, actor=actor)
            if success:
                await self.delete_patch(patch_id)
                logger.info("PATCH_REJECTED: Patch %s rejected and removed", patch_id)
            return success
        except StateTransitionError as e:
            logger.error("PATCH_REJECT_INVALID: Cannot reject %s: %s", patch_id, e)
            return False
    
    async def stage_patch(self, patch_id: str, receipt: Optional[Dict[str, Any]] = None) -> bool:
        """B01: Stage patch (APPROVED → STAGED).
        
        Args:
            patch_id: Unique identifier of the patch.
            receipt: Staging receipt (optional)

        Returns:
            bool: True if transition successful
        """
        try:
            return await self.transition_patch(patch_id, PatchStatus.STAGED, receipt=receipt)
        except StateTransitionError as e:
            logger.error("PATCH_STAGE_INVALID: Cannot stage %s: %s", patch_id, e)
            return False
    
    async def verify_patch(self, patch_id: str, receipt: Dict[str, Any]) -> bool:
        """B01: Verify patch (STAGED → VERIFIED).
        
        Args:
            patch_id: Unique identifier of the patch.
            receipt: Verification receipt (required)

        Returns:
            bool: True if transition successful
        """
        try:
            return await self.transition_patch(patch_id, PatchStatus.VERIFIED, receipt=receipt)
        except StateTransitionError as e:
            logger.error("PATCH_VERIFY_INVALID: Cannot verify %s: %s", patch_id, e)
            return False
    
    async def activate_patch(self, patch_id: str, receipt: Dict[str, Any]) -> bool:
        """B01: Activate patch (VERIFIED → ACTIVE).
        
        Args:
            patch_id: Unique identifier of the patch.
            receipt: Activation receipt (required)

        Returns:
            bool: True if transition successful
        """
        try:
            return await self.transition_patch(patch_id, PatchStatus.ACTIVE, receipt=receipt)
        except StateTransitionError as e:
            logger.error("PATCH_ACTIVATE_INVALID: Cannot activate %s: %s", patch_id, e)
            return False
    
    async def rollback_patch(self, patch_id: str, actor: Optional[str] = None) -> bool:
        """B01: Rollback patch (ACTIVE → ROLLED_BACK).
        
        Args:
            patch_id: Unique identifier of the patch.
            actor: Username performing rollback

        Returns:
            bool: True if transition successful
        """
        try:
            return await self.transition_patch(patch_id, PatchStatus.ROLLED_BACK, actor=actor)
        except StateTransitionError as e:
            logger.error("PATCH_ROLLBACK_INVALID: Cannot rollback %s: %s", patch_id, e)
            return False
    
    async def _update_patch(self, patch_id: str, patch: CorrectionPatch) -> None:
        """B01: Update patch in stores.
        
        Args:
            patch_id: Unique identifier of the patch.
            patch: The updated patch object.
        """
        patch_key = self._key(patch_id)
        entity_attr_key = self._make_key(patch.entity_id, patch.attribute)
        
        patch_dict = patch.to_dict() if hasattr(patch, 'to_dict') else asdict(patch)
        patch_json = json.dumps(patch_dict)
        
        if self.redis is not None:
            try:
                self.redis.set(patch_key, patch_json)
                self.redis.set(entity_attr_key, patch_json)
            except Exception as exc:
                logger.warning("Redis update failed (memory and durable copies kept): %s", exc)
        
        with self._lock:
            for k, v in list(self._mem_store.items()):
                if isinstance(v, dict) and v.get("patch_id") == patch_id:
                    self._mem_store[k] = patch_dict
            self._mem_store[entity_attr_key] = patch_dict
            self._mem_store[patch_key] = patch_dict
            self._mem_store[patch_id] = patch_dict
        self._db_save(patch_dict)


_global_patch_layer: Optional[CorrectionPatchLayer] = None
_layer_lock = threading.Lock()


def get_correction_patch_layer() -> CorrectionPatchLayer:
    """Retrieve correction patch layer.

    Returns:
        CorrectionPatchLayer: Resulting CorrectionPatchLayer instance.
    """
    global _global_patch_layer
    with _layer_lock:
        if _global_patch_layer is None:
            redis_client = None
            try:
                import redis
                from app.config import get_settings
                settings = get_settings()
                redis_url = getattr(settings, "redis_url", None) or os.getenv("REDIS_URL")
                if redis_url:
                    client = redis.from_url(
                        redis_url,
                        decode_responses=True,
                        socket_connect_timeout=0.5,
                        socket_timeout=0.5,
                    )
                else:
                    redis_host = getattr(settings, "redis_host", None) or os.getenv("REDIS_HOST", "localhost")
                    redis_port = int(getattr(settings, "redis_port", None) or os.getenv("REDIS_PORT", "6379"))
                    redis_db = int(getattr(settings, "redis_db", 0) or os.getenv("REDIS_DB", "0"))
                    redis_password = getattr(settings, "redis_password", None) or os.getenv("REDIS_PASSWORD")
                    redis_ssl = bool(getattr(settings, "redis_ssl", False) or os.getenv("REDIS_SSL", "").lower() in ("1", "true", "yes"))
                    client = redis.Redis(
                        host=redis_host,
                        port=redis_port,
                        db=redis_db,
                        password=redis_password,
                        ssl=redis_ssl,
                        decode_responses=True,
                        socket_connect_timeout=0.2,
                        socket_timeout=0.2,
                    )
                client.ping()
                redis_client = client
                logger.info("Connected to Redis for CorrectionPatchLayer")
            except Exception as exc:
                logger.info("Redis unavailable for CorrectionPatchLayer (%s), running with in-memory fallback", exc)
            _global_patch_layer = CorrectionPatchLayer(redis_client=redis_client)
        return _global_patch_layer


def serving_cache_version(corpus_version: str) -> str:
    """The version to stamp on (and check against) cached answers: corpus version + patch generation.

    Promotion clears the answer caches only in the process that handled it. Stamping every cached answer with the
    patch generation makes an answer cached before any patch change a miss in EVERY worker, so a worker that cached
    the original wrong answer cannot serve it after the patch goes live (or keep serving a rolled-back fix).
    Patches never serve in verified (enforce) mode, so that mode keeps the plain corpus version.
    """
    import os
    if os.environ.get("AMC_VERIFIED_SERVING_MODE", "off") == "enforce":
        return corpus_version
    try:
        return f"{corpus_version}|patches:{get_correction_patch_layer().patch_generation()}"
    except Exception as exc:
        logger.warning("serving_cache_version fell back to the plain corpus version: %s", exc)
        return corpus_version


def is_serving_eligible(patch: CorrectionPatch, tenant: str) -> bool:
    """Check if patch is eligible for serving in answers.
    
    B03/W18-04 FIX: Authoritative check using ACTIVE + verified receipt + not revoked.
    Does NOT trust patch.approved or in-memory state.
    
    Args:
        patch: The patch to check
        tenant: Current tenant ID
        
    Returns:
        True if patch can serve in answers
    """
    # Must be ACTIVE status
    if hasattr(patch, 'status'):
        current_status = patch.status if hasattr(patch.status, 'value') else patch.status
        if isinstance(current_status, str):
            current_status = PatchStatus(current_status)
        if current_status != PatchStatus.ACTIVE:
            logger.debug("is_serving_eligible: Patch %s not ACTIVE (status=%s)", 
                        patch.patch_id, current_status)
            return False
    
    # Must have publication receipt
    if patch.publication_receipt is None:
        logger.debug("is_serving_eligible: Patch %s missing publication_receipt", patch.patch_id)
        return False
    
    # Must be tenant-scoped correctly
    if hasattr(patch, 'tenant_id') and patch.tenant_id != tenant:
        logger.debug("is_serving_eligible: Patch %s tenant mismatch (patch.tenant=%s, request.tenant=%s)",
                    patch.patch_id, getattr(patch, 'tenant_id', 'unknown'), tenant)
        return False
    
    # Must not be revoked (no revoked_at field set)
    if hasattr(patch, 'revoked_at') and patch.revoked_at is not None:
        logger.debug("is_serving_eligible: Patch %s has been revoked", patch.patch_id)
        return False
    
    logger.debug("is_serving_eligible: Patch %s is serving eligible", patch.patch_id)
    return True
