"""
Correction Patch Layer managing provisional and approved entity patches with self-healing retrieval injection.

Wave 1.3 Batch B (B01): State Machine Implementation
- Uses PatchStatus enum for lifecycle management
- Validates state transitions
- Enforces can_serve() for active patches only
"""
import re
import uuid
from typing import Any, Callable, Dict, List, Optional
from datetime import datetime, timedelta, timezone
from .config import RepairConfig
from .schemas import CorrectionPatch, PatchStatus
from .adapters.base import CacheAdapter
from .logging import get_repair_logger, log_step_info, log_step_debug, log_step_warning, log_step_error

logger = get_repair_logger("patch_layer")


class StateTransitionError(Exception):
    """B01: Raised when invalid state transition attempted."""
    pass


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

class CorrectionPatchLayer:
    def __init__(
        self,
        config: RepairConfig,
        cache_adapter: CacheAdapter,
        metrics_callback: Optional[Callable[[str, str, bool], None]] = None,
    ):
        """Initialize a new instance of CorrectionPatchLayer.

        Args:
            config (RepairConfig): Configuration dictionary or settings object.
            cache_adapter (CacheAdapter): The cache adapter.
            metrics_callback (Optional[Callable]): Optional hook invoked on patch status transitions.
        """
        self.config = config
        self.cache = cache_adapter
        self._prefix = config.cache_key_prefix
        self._metrics_callback = metrics_callback

    def _key(self, patch_id: str) -> str:
        """Key.

        Args:
            patch_id (str): Unique identifier of the patch.

        Returns:
            str: Resulting str instance.
        """
        return f"{self._prefix}{patch_id}"

    async def create_patch(
        self,
        entity_id: str,
        attribute: str,
        corrected_value: Any,
        original_value: Optional[Any] = None,
        canonical_value: Optional[Any] = None,
        confidence: float = 1.0,
        source: str = "feedback",
        auto_approve: bool = False,
        provenance: Optional[Dict[str, Any]] = None,
        patch_id: Optional[str] = None,
        entity_name: Optional[str] = None,
        active_corpus_version: Optional[str] = None,
        active_dataset_version: Optional[str] = None,
    ) -> CorrectionPatch:
        """Create patch.
        
        B01: All patches start in PENDING status (auto_approve ignored per REP-01).

        Args:
            entity_id (str): Unique identifier of the entity.
            attribute (str): The attribute.
            corrected_value (Any): The corrected value.
            original_value (Optional[Any]): The original value.
            canonical_value (Optional[Any]): The canonical value.
            confidence (float): The confidence.
            source (str): The source.
            auto_approve (bool): IGNORED - all patches start PENDING per REP-01
            provenance (Optional[Dict[str, Any]]): The provenance.
            patch_id (Optional[str]): Optional explicit patch identifier.
            entity_name (Optional[str]): Optional human-readable entity name.

        Returns:
            CorrectionPatch: Resulting CorrectionPatch instance.
        """
        patch_id = patch_id or f"patch_{uuid.uuid4().hex[:12]}"
        orig = canonical_value if canonical_value is not None else original_value
        prov = dict(provenance or {})
        resolved_entity_name = entity_name or prov.get("entity_name")
        ttl_days = int(getattr(self.config, "patch_ttl_days", 0) or 0)
        expires_at = (
            (datetime.now(timezone.utc) + timedelta(days=ttl_days)).isoformat()
            if ttl_days > 0
            else None
        )
        
        # B01: All patches start PENDING, auto_approve ignored per REP-01
        patch = CorrectionPatch(
            patch_id=patch_id,
            entity_id=entity_id,
            entity_name=resolved_entity_name,
            attribute=attribute,
            corrected_value=corrected_value,
            original_value=orig,
            canonical_value=orig,
            confidence=confidence,
            status=PatchStatus.PENDING,  # B01: Always PENDING initially
            source=source,
            provenance=prov,
            expires_at=expires_at,
            active_corpus_version=active_corpus_version or prov.get("active_corpus_version"),
            active_dataset_version=active_dataset_version or prov.get("active_dataset_version"),
        )
        
        await self.cache.set(self._key(patch_id), patch.to_dict())
        log_step_info(
            logger,
            "PATCH_LAYER_CREATE",
            "Created patch %s in PENDING status (entity=%s.%s)",
            patch_id,
            entity_id,
            attribute,
        )
        return patch

    async def get_patch(self, patch_id: str) -> Optional[CorrectionPatch]:
        """Retrieve patch.

        Args:
            patch_id (str): Unique identifier of the patch.

        Returns:
            Optional[CorrectionPatch]: Matching object or record if found, None otherwise.
        """
        data = await self.cache.get(self._key(patch_id))
        if data:
            return CorrectionPatch(**data)
        return None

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
        patch = await self.get_patch(patch_id)
        if not patch:
            log_step_error(logger, "PATCH_TRANSITION_MISS", "Patch %s not found", patch_id)
            return False
        
        # B01: Validate transition & expiry
        if patch.is_expired() and new_status != PatchStatus.REJECTED:
            raise StateTransitionError(f"Patch {patch_id} expired at {patch.expires_at}")

        allowed = ALLOWED_TRANSITIONS.get(patch.status, [])
        if new_status not in allowed:
            raise StateTransitionError(
                f"Invalid transition from {patch.status} to {new_status}. "
                f"Allowed transitions: {allowed}"
            )
        
        # Update status
        old_status = patch.status
        patch.status = new_status
        
        # B01: Update transition timestamps
        now = datetime.now(timezone.utc).isoformat()
        if new_status == PatchStatus.APPROVED:
            patch.approved_at = now
            patch.approved_by = actor
            patch.expires_at = None
        elif new_status == PatchStatus.STAGED:
            patch.staged_at = now
        elif new_status == PatchStatus.VERIFIED:
            patch.verified_at = now
            if receipt:
                patch.publication_receipt = receipt
        elif new_status == PatchStatus.ACTIVE:
            patch.activated_at = now
            patch.expires_at = None
            if receipt:
                patch.publication_receipt = receipt
        
        await self.cache.set(self._key(patch_id), patch.to_dict())
        
        # Invoke optional metrics callback without hard-coupling to backend internals
        if self._metrics_callback is not None:
            try:
                self._metrics_callback(str(old_status), str(new_status), True)
            except Exception as metrics_exc:
                log_step_warning(logger, "PATCH_METRICS_HOOK_WARN", "Metrics hook failed for %s: %s", patch_id, metrics_exc)
        
        log_step_info(
            logger,
            "PATCH_TRANSITION",
            "Patch %s: %s → %s (actor=%s)",
            patch_id,
            old_status,
            new_status,
            actor or "system"
        )
        return True

    async def approve_patch(self, patch_id: str, actor: Optional[str] = None) -> bool:
        """Approve patch (PENDING → APPROVED).
        
        B01: Uses state machine transition.

        Args:
            patch_id (str): Unique identifier of the patch.
            actor (Optional[str]): Username performing approval

        Returns:
            bool: True if condition is met or operation succeeded, False otherwise.
        """
        try:
            return await self.transition_patch(patch_id, PatchStatus.APPROVED, actor=actor)
        except StateTransitionError as e:
            log_step_error(logger, "PATCH_APPROVE_INVALID", "Cannot approve %s: %s", patch_id, e)
            return False

    async def reject_patch(self, patch_id: str, actor: Optional[str] = None) -> bool:
        """Reject patch (PENDING/APPROVED → REJECTED).
        
        B01: Uses state machine transition, then deletes from cache.

        Args:
            patch_id (str): Unique identifier of the patch.
            actor (Optional[str]): Username performing rejection

        Returns:
            bool: True if condition is met or operation succeeded, False otherwise.
        """
        try:
            # Keep REJECTED record in durable store/cache for audit & conflict-history inspection
            success = await self.transition_patch(patch_id, PatchStatus.REJECTED, actor=actor)
            if success:
                log_step_info(logger, "PATCH_LAYER_REJECTED", "Patch %s transitioned to REJECTED", patch_id)
            return success
        except StateTransitionError as e:
            log_step_error(logger, "PATCH_REJECT_INVALID", "Cannot reject %s: %s", patch_id, e)
            return False

    async def stage_patch(self, patch_id: str, actor: Optional[str] = None, receipt: Optional[Dict[str, Any]] = None) -> bool:
        """Stage an approved patch (APPROVED -> STAGED)."""
        try:
            return await self.transition_patch(patch_id, PatchStatus.STAGED, actor=actor, receipt=receipt)
        except StateTransitionError as e:
            log_step_error(logger, "PATCH_STAGE_INVALID", "Cannot stage %s: %s", patch_id, e)
            return False

    async def verify_patch(self, patch_id: str, receipt: Dict[str, Any], actor: Optional[str] = None) -> bool:
        """Verify a staged patch (STAGED -> VERIFIED)."""
        try:
            return await self.transition_patch(patch_id, PatchStatus.VERIFIED, actor=actor, receipt=receipt)
        except StateTransitionError as e:
            log_step_error(logger, "PATCH_VERIFY_INVALID", "Cannot verify %s: %s", patch_id, e)
            return False

    async def activate_patch(self, patch_id: str, receipt: Dict[str, Any], actor: Optional[str] = None) -> bool:
        """Activate a verified patch (VERIFIED -> ACTIVE)."""
        try:
            return await self.transition_patch(patch_id, PatchStatus.ACTIVE, actor=actor, receipt=receipt)
        except StateTransitionError as e:
            log_step_error(logger, "PATCH_ACTIVATE_INVALID", "Cannot activate %s: %s", patch_id, e)
            return False

    async def get_all_pending(self) -> List[CorrectionPatch]:
        """Retrieve all pending (PENDING status) patches.
        
        B01: Filters by status instead of approved boolean.

        Returns:
            List[CorrectionPatch]: List of resulting items or records.
        """
        keys = await self.cache.get_keys_by_pattern(f"{self._prefix}*")
        pending: List[CorrectionPatch] = []
        for k in keys:
            data = await self.cache.get(k)
            if data:
                status = data.get("status", "PENDING")
                if status == "PENDING" or status == PatchStatus.PENDING.value:
                    p = CorrectionPatch(**data)
                    if not p.is_expired():
                        pending.append(p)
        return pending

    async def get_all_approved(self) -> List[CorrectionPatch]:
        """Retrieve all APPROVED patches awaiting promotion/activation."""
        keys = await self.cache.get_keys_by_pattern(f"{self._prefix}*")
        approved: List[CorrectionPatch] = []
        for k in keys:
            data = await self.cache.get(k)
            if data:
                status = data.get("status", "PENDING")
                if status in (PatchStatus.APPROVED.value, PatchStatus.STAGED.value, PatchStatus.VERIFIED.value):
                    approved.append(CorrectionPatch(**data))
        return approved

    _ENTITY_WRAPPER_TOKENS = frozenset({
        "fund", "scheme", "etf", "plan", "company", "co", "ltd", "limited",
        "inc", "corp", "corporation", "services", "service", "pvt", "private",
        "the", "of", "and", "option", "growth", "direct", "regular", "idcw",
        "dividend", "payout", "reinvestment", "series", "class",
    })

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
    def _entity_matches(
        cls,
        target: str,
        p_eid: str,
        p_ename: str = "",
        provenance: Optional[Dict[str, Any]] = None,
        query_text: Optional[str] = None,
        allow_empty: bool = True,
    ) -> bool:
        """Case-insensitive matching across entity_id, aliases, core tokens, and query_text."""
        prov = provenance if isinstance(provenance, dict) else {}
        if query_text and prov.get("query_text"):
            if cls._normalize_query_text(query_text) == cls._normalize_query_text(str(prov.get("query_text"))):
                return True

        t_low = (target or "").strip().lower()
        if not t_low:
            return allow_empty and not query_text

        aliases = prov.get("entity_aliases") or []
        primary_names = {(p_eid or "").strip().lower(), (p_ename or "").strip().lower()}
        candidates = [p_eid, p_ename, *(str(a) for a in aliases if a)]
        t_core = cls._core_entity_tokens(t_low)
        _bad_alias = {
            "the", "a", "an", "of", "and", "icici", "hdfc", "kotak", "sbi", "axis",
            "uti", "tata", "nippon", "dsp", "absl", "mirae", "mid cap fund",
            "large cap fund", "small cap fund", "growth plan", "direct plan", "regular plan",
        }
        if t_low.startswith("mutual_fund_data_chunk_") or t_low.endswith((".csv", ".txt", ".pdf")):
            if not (p_eid or "").strip().lower().startswith("mutual_fund_data_chunk_"):
                return False

        for candidate in candidates:
            c = (candidate or "").strip().lower()
            if not c:
                continue
            if c not in primary_names and (c in _bad_alias or c.startswith("mutual_fund_data_chunk_") or c.endswith((".csv", ".txt", ".pdf"))):
                continue
            if c == t_low:
                return True
            c_core = cls._core_entity_tokens(c)
            if t_core and c_core:
                if t_core == c_core:
                    return True
                if (c in primary_names or len(c_core) >= 2) and len(c_core) >= 2 and len(t_core) >= 2:
                    if (t_core < c_core or c_core < t_core) and abs(len(t_core) - len(c_core)) <= 1:
                        return True
        return False

    async def get_active_patches(
        self,
        entity_id: Optional[str] = None,
        query_text: Optional[str] = None,
        corpus_version: Optional[str] = None,
    ) -> List[CorrectionPatch]:
        """Retrieve ACTIVE patches that can serve in answers.
        
        B01: Only returns patches where can_serve() is True (ACTIVE + verified + receipt + not expired).

        Args:
            entity_id (Optional[str]): Unique identifier of the entity.
            query_text (Optional[str]): Optional user query text for query-level matching.
            corpus_version (Optional[str]): Optional active corpus version to enforce version matching.

        Returns:
            List[CorrectionPatch]: List of resulting items or records.
        """
        keys = await self.cache.get_keys_by_pattern(f"{self._prefix}*")
        active: List[CorrectionPatch] = []
        target = entity_id.strip().lower() if entity_id else ""
        
        for k in keys:
            data = await self.cache.get(k)
            if data:
                p = CorrectionPatch(**data)
                
                # B01: Use can_serve() method (checks ACTIVE, receipt, verified_at, expires_at, corpus_version)
                if not p.can_serve(corpus_version=corpus_version):
                    continue
                
                # Entity matching
                p_ename = p.entity_name or (p.provenance.get("entity_name") if isinstance(p.provenance, dict) else "") or ""
                if self._entity_matches(
                    target,
                    p.entity_id or "",
                    p_ename,
                    provenance=p.provenance,
                    query_text=query_text,
                    allow_empty=(not target and not query_text),
                ):
                    active.append(p)
        
        return active

    async def get_patches_for_entity(
        self,
        entity_id: str,
        query_text: Optional[str] = None,
    ) -> List[CorrectionPatch]:
        """Get all patches (active or for entity) for a given entity ID or query text.

        Args:
            entity_id (str): Unique identifier of the entity.
            query_text (Optional[str]): Optional user query text for query-level matching.

        Returns:
            List[CorrectionPatch]: List of resulting items or records.
        """
        target = entity_id.strip().lower() if entity_id else ""
        if not target and not (query_text and query_text.strip()):
            return []
        keys = await self.cache.get_keys_by_pattern(f"{self._prefix}*")
        matches: List[CorrectionPatch] = []
        for k in keys:
            data = await self.cache.get(k)
            if data:
                e_id = (data.get("entity_id") or "").strip()
                prov = data.get("provenance") or {}
                e_name = (data.get("entity_name") or (prov.get("entity_name") if isinstance(prov, dict) else "") or "").strip()
                if self._entity_matches(
                    target,
                    e_id,
                    e_name,
                    provenance=prov,
                    query_text=query_text,
                    allow_empty=False,
                ):
                    matches.append(CorrectionPatch(**data))
        return matches

    async def apply_patches_to_context(
        self,
        entities: List[str],
        retrieval_context: str,
        query_text: Optional[str] = None,
    ) -> str:
        """Injects verified active correction patches into retrieved text context.

        Args:
            entities (List[str]): List of entity identifiers or objects.
            retrieval_context (str): The retrieval context.
            query_text (Optional[str]): Optional user query text for query-level matching.

        Returns:
            str: Resulting str instance.
        """
        modified_context = retrieval_context
        seen_patch_ids = set()
        applied_count = 0
        lookup_entities = [e for e in (entities or []) if e] or ([""] if query_text else [])
        for eid in lookup_entities:
            patches = await self.get_active_patches(entity_id=eid or None, query_text=query_text)
            for p in patches:
                if p.patch_id in seen_patch_ids:
                    continue
                seen_patch_ids.add(p.patch_id)
                orig = p.canonical_value if p.canonical_value is not None else p.original_value
                orig_note = (
                    f"; replaces previous value {orig}"
                    if orig not in (None, "", "canonical", "None")
                    else ""
                )
                notice = f"\n[CORRECTION PATCH APPLIED: {p.attribute} = {p.corrected_value} (supersedes prior context{orig_note})]\n"
                modified_context = notice + modified_context
                applied_count += 1
        if applied_count > 0:
            log_step_info(logger, "PATCH_INJECT_CONTEXT", "Injected %d active patches into context for entities %s", applied_count, entities)
        else:
            log_step_debug(logger, "PATCH_INJECT_CONTEXT", "No active patches found for entities %s", entities)
        return modified_context

    async def clear_all(self):
        """Clear all.
        """
        keys = await self.cache.get_keys_by_pattern(f"{self._prefix}*")
        for k in keys:
            await self.cache.delete(k)
