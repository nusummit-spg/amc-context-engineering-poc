"""
adapters.py
===========
Bridges amc-feedback-loop and amc-repair-engine modular packages
into the AMC Backend platform infrastructure.
"""
import logging
from pathlib import Path
from typing import Any, List, Optional

from feedback_loop import FeedbackConfig, FeedbackLoop, SQLiteAdapter as FeedbackSQLiteAdapter
from amc_repair import (
    RepairConfig,
    RepairEngine,
    MemoryCacheAdapter,
    SQLiteCacheAdapter,
    GraphAdapter,
    MemoryGraphAdapter,
    CacheAdapter,
    setup_repair_logging,
)
from amc_repair.adapters.graph import validate_graph_attribute

from app.core.database import BASE_DIR
from app.engine import config as engine_config

logger = logging.getLogger("app.core.adapters")

_feedback_loop_instance: Optional[FeedbackLoop] = None
_repair_engine_instance: Optional[RepairEngine] = None


class PlatformNeo4jGraphAdapter(GraphAdapter):
    """Bridges RepairEngine's GraphAdapter with AMC backend's graph store / driver."""

    def __init__(self, uri: str, user: str, password: str, database: str = "neo4j"):
        """Initialize a new instance of PlatformNeo4jGraphAdapter.

        Args:
            uri (str): The uri.
            user (str): The user.
            password (str): User's plaintext password.
            database (str): The database.
        """
        self.uri = uri
        self.user = user
        self.password = password
        self.database = database
        self._driver = None

    def _get_driver(self):
        """Retrieve driver.

        Returns:
            Result of the operation.
        """
        if self._driver is None:
            try:
                from neo4j import GraphDatabase
                self._driver = GraphDatabase.driver(self.uri, auth=(self.user, self.password))
            except Exception as e:
                logger.warning("Neo4j driver connection failed: %s", e)
        return self._driver

    async def apply_entity_patch(self, entity_id: str, attribute: str, value: Any) -> bool:
        """Apply entity patch to Neo4j with validated attribute name off the event loop."""
        import asyncio
        try:
            safe_attr = validate_graph_attribute(attribute)
        except ValueError as exc:
            logger.error("Rejected unsafe graph attribute %r in apply_entity_patch: %s", attribute, exc)
            return False

        def _run() -> bool:
            driver = self._get_driver()
            if not driver:
                return False
            cypher = f"""
            MATCH (e) WHERE e.isin = $entity_id OR e.id = $entity_id OR e.name = $entity_id
            SET e.{safe_attr} = $value,
                e.{safe_attr}_updated_at = datetime()
            RETURN count(e) AS updated
            """
            with driver.session(database=self.database) as session:
                res = session.run(cypher, entity_id=entity_id, value=value)
                record = res.single()
                return bool(record and record["updated"] > 0)

        try:
            return await asyncio.to_thread(_run)
        except Exception as exc:
            logger.error("Failed to apply entity patch to Neo4j: %s", exc)
            return False

    async def get_entity_property(self, entity_id: str, attribute: str) -> Optional[Any]:
        """Retrieve entity property from Neo4j safely off the event loop."""
        import asyncio
        try:
            safe_attr = validate_graph_attribute(attribute)
        except ValueError as exc:
            logger.error("Rejected unsafe graph attribute %r in get_entity_property: %s", attribute, exc)
            return None

        def _run() -> Optional[Any]:
            driver = self._get_driver()
            if not driver:
                return None
            cypher = f"""
            MATCH (e) WHERE e.isin = $entity_id OR e.id = $entity_id OR e.name = $entity_id
            RETURN e.{safe_attr} AS val
            """
            with driver.session(database=self.database) as session:
                res = session.run(cypher, entity_id=entity_id)
                record = res.single()
                return record["val"] if record else None

        try:
            return await asyncio.to_thread(_run)
        except Exception as exc:
            logger.error("Failed to query entity property from Neo4j: %s", exc)
            return None

    async def create_shadow_patch(self, entity_id: str, patch_id: str, attribute: str, value: Any) -> bool:
        """Create shadow patch in Neo4j safely off the event loop."""
        import asyncio
        try:
            safe_attr = validate_graph_attribute(attribute)
        except ValueError as exc:
            logger.error("Rejected unsafe graph attribute %r in create_shadow_patch: %s", attribute, exc)
            return False

        def _run() -> bool:
            driver = self._get_driver()
            if not driver:
                return False
            cypher = """
            MATCH (e) WHERE e.isin = $entity_id OR e.id = $entity_id OR e.name = $entity_id
            MERGE (p:ShadowPatch {patch_id: $patch_id})
            SET p.name = $attribute + ' = ' + toString($value),
                p.attribute = $attribute,
                p.corrected_value = $value,
                p.status = 'approved',
                p.created_at = datetime()
            MERGE (e)-[r:HAS_PATCH {attribute: $attribute}]->(p)
            RETURN count(p) AS created
            """
            with driver.session(database=self.database) as session:
                res = session.run(cypher, entity_id=entity_id, patch_id=patch_id, attribute=safe_attr, value=str(value))
                record = res.single()
                return bool(record and record["created"] > 0)

        try:
            return await asyncio.to_thread(_run)
        except Exception as exc:
            logger.error("Failed to create shadow patch in Neo4j: %s", exc)
            return False

    async def delete_shadow_patch(self, patch_id: str) -> bool:
        """Delete shadow patch from Neo4j safely off the event loop."""
        import asyncio

        def _run() -> bool:
            driver = self._get_driver()
            if not driver:
                return False
            cypher = """
            MATCH (p:ShadowPatch {patch_id: $patch_id})
            DETACH DELETE p
            RETURN count(p) AS deleted
            """
            with driver.session(database=self.database) as session:
                res = session.run(cypher, patch_id=patch_id)
                record = res.single()
                return bool(record and record["deleted"] > 0)

        try:
            return await asyncio.to_thread(_run)
        except Exception as exc:
            logger.error("Failed to delete shadow patch in Neo4j: %s", exc)
            return False

    async def close(self):
        """Close Neo4j driver cleanly."""
        if self._driver:
            import asyncio
            drv = self._driver
            self._driver = None
            await asyncio.to_thread(drv.close)
            self._driver = None


def create_feedback_config() -> FeedbackConfig:
    """Create feedback config.

    Returns:
        FeedbackConfig: Resulting FeedbackConfig instance.
    """
    fund_master_path = BASE_DIR / "data" / "raw" / "fund_names_cleaned.json"
    return FeedbackConfig(
        domain_name="amc",
        entity_types=["fund", "scheme", "amc", "regulation"],
        attribute_keywords={
            "TER": ["ter", "expense ratio", "total expense", "expense"],
            "NAV": ["nav", "net asset value", "price"],
            "AUM": ["aum", "assets under management", "corpus"],
            "EXIT_LOAD": ["exit load", "exit penalty", "redemption fee"],
        },
        entity_master_path=str(fund_master_path) if fund_master_path.exists() else None,
        fuzzy_match_threshold=0.70,
        use_spacy=True,
        use_gliner=True,
        gliner_model_id=engine_config.GLINER_MODEL_ID,
        enable_onnx=engine_config.ENABLE_ONNX_GLINER,
        dissatisfaction_threshold=0.65,
        correction_confidence_min=0.60,
        enable_passive_capture=True,
        passive_timeout_seconds=180,
    )


class SQLAlchemyPatchCacheAdapter(CacheAdapter):
    """Durable SQLite-backed CacheAdapter sharing backend/data.db's correction_patches table.

    Ensures RepairEngine and backend CorrectionPatchLayer operate against one durable
    SQLite store without Redis, with an auxiliary SQLite KV fallback for non-patch keys.
    """

    def __init__(self, key_prefix: str = "amc_repair:", kv_db_path: Optional[str] = None):
        import os
        self._prefix = key_prefix
        default_kv = os.path.join(str(BASE_DIR), "logs", "repair_aux_cache.sqlite")
        self._kv_cache = SQLiteCacheAdapter(db_path=kv_db_path or default_kv)

    def _extract_patch_id(self, key: str, value: Optional[Any] = None) -> Optional[str]:
        if isinstance(value, dict) and value.get("patch_id"):
            return str(value["patch_id"])
        if key.startswith(self._prefix):
            return key[len(self._prefix):]
        return None

    @staticmethod
    def _ensure_table(db) -> None:
        from app.schemas.correction_patches_table import CorrectionPatchRecord
        bind = db.get_bind()
        if bind is not None:
            CorrectionPatchRecord.__table__.create(bind=bind, checkfirst=True)

    def _get_sync(self, key: str) -> Optional[Any]:
        import json
        patch_id = self._extract_patch_id(key)
        if patch_id:
            from app.core.database import SessionLocal
            from app.schemas.correction_patches_table import CorrectionPatchRecord
            db = SessionLocal()
            try:
                self._ensure_table(db)
                row = db.get(CorrectionPatchRecord, patch_id)
                if row and row.payload_json:
                    return json.loads(row.payload_json)
                return None
            except Exception as exc:
                logger.warning("SQLAlchemyPatchCacheAdapter get(%s) error: %s", key, exc)
                return None
            finally:
                db.close()
        return self._kv_cache._get_sync(key)

    def _set_sync(self, key: str, value: Any, ttl_seconds: Optional[int] = None) -> None:
        import json
        from datetime import datetime, timezone
        patch_id = self._extract_patch_id(key, value)
        if patch_id and isinstance(value, dict):
            from app.core.database import SessionLocal
            from app.schemas.correction_patches_table import CorrectionPatchRecord
            db = SessionLocal()
            try:
                self._ensure_table(db)
                row = db.get(CorrectionPatchRecord, patch_id)
                if row is None:
                    row = CorrectionPatchRecord(patch_id=patch_id)
                    db.add(row)
                row.entity_id = str(value.get("entity_id") or "")[:256]
                row.attribute = str(value.get("attribute") or "")[:64]
                row.status = str(value.get("status") or "PENDING")[:16]
                row.payload_json = json.dumps(value, default=str)
                row.updated_at = datetime.now(timezone.utc).isoformat()
                db.commit()
                return
            except Exception as exc:
                db.rollback()
                logger.warning("SQLAlchemyPatchCacheAdapter set(%s) error: %s", key, exc)
            finally:
                db.close()
        self._kv_cache._set_sync(key, value, ttl_seconds=ttl_seconds)

    def _delete_sync(self, key: str) -> None:
        patch_id = self._extract_patch_id(key)
        if patch_id:
            from app.core.database import SessionLocal
            from app.schemas.correction_patches_table import CorrectionPatchRecord
            db = SessionLocal()
            try:
                self._ensure_table(db)
                row = db.get(CorrectionPatchRecord, patch_id)
                if row is not None:
                    db.delete(row)
                    db.commit()
            except Exception as exc:
                db.rollback()
                logger.warning("SQLAlchemyPatchCacheAdapter delete(%s) error: %s", key, exc)
            finally:
                db.close()
        self._kv_cache._delete_sync(key)

    def _keys_sync(self, pattern: str) -> List[str]:
        import fnmatch
        from app.core.database import SessionLocal
        from app.schemas.correction_patches_table import CorrectionPatchRecord
        keys: List[str] = []
        db = SessionLocal()
        try:
            self._ensure_table(db)
            rows = db.query(CorrectionPatchRecord.patch_id).all()
            for (pid,) in rows:
                full = f"{self._prefix}{pid}"
                if fnmatch.fnmatchcase(full, pattern):
                    keys.append(full)
        except Exception as exc:
            logger.warning("SQLAlchemyPatchCacheAdapter keys(%s) error: %s", pattern, exc)
        finally:
            db.close()
        for kv_key in self._kv_cache._keys_sync(pattern):
            if kv_key not in keys:
                keys.append(kv_key)
        return keys

    async def get(self, key: str) -> Optional[Any]:
        import asyncio
        return await asyncio.to_thread(self._get_sync, key)

    async def set(self, key: str, value: Any, ttl_seconds: Optional[int] = None) -> None:
        import asyncio
        await asyncio.to_thread(self._set_sync, key, value, ttl_seconds)

    async def delete(self, key: str) -> None:
        import asyncio
        await asyncio.to_thread(self._delete_sync, key)

    async def exists(self, key: str) -> bool:
        return (await self.get(key)) is not None

    async def get_keys_by_pattern(self, pattern: str) -> List[str]:
        import asyncio
        return await asyncio.to_thread(self._keys_sync, pattern)

    async def close(self):
        await self._kv_cache.close()


def create_repair_config() -> RepairConfig:
    """Create repair config aligned with monorepo backend paths and thresholds."""
    from app.config import get_settings
    settings = get_settings()
    auto_approve = bool(getattr(settings, "repair_auto_approve_enabled", False))
    conf_thresh = float(getattr(settings, "repair_confidence_threshold", 0.98))
    if auto_approve and conf_thresh < 0.98:
        conf_thresh = 0.98
    backend_logs_dir = str((BASE_DIR / "logs").resolve())
    return RepairConfig(
        patch_ttl_days=7,
        patch_confidence_threshold=0.70,
        enable_tier1_rules=True,
        enable_tier2_llm=True,
        auto_approve_enabled=auto_approve,
        auto_approve_confidence=conf_thresh,
        cache_key_prefix="amc_repair:",
        log_dir=backend_logs_dir,
        graph_adapter="neo4j",
        graph_uri=engine_config.NEO4J_URI,
        graph_user=engine_config.NEO4J_USER,
        graph_password=engine_config.NEO4J_PASSWORD,
        graph_database=engine_config.NEO4J_DATABASE,
    )


def get_feedback_loop() -> FeedbackLoop:
    """Retrieve feedback loop.

    Returns:
        FeedbackLoop: Resulting FeedbackLoop instance.
    """
    global _feedback_loop_instance
    if _feedback_loop_instance is None:
        cfg = create_feedback_config()
        db_path = str(BASE_DIR / "data.db")
        db_adapter = FeedbackSQLiteAdapter(db_path)
        _feedback_loop_instance = FeedbackLoop(config=cfg, db_adapter=db_adapter)
    return _feedback_loop_instance


def get_repair_engine() -> RepairEngine:
    """Retrieve singleton RepairEngine backed by durable SQLite/SQLAlchemy patch storage."""
    global _repair_engine_instance
    if _repair_engine_instance is None:
        cfg = create_repair_config()
        setup_repair_logging(log_dir=cfg.log_dir)
        cache = SQLAlchemyPatchCacheAdapter(key_prefix=cfg.cache_key_prefix)
        graph = PlatformNeo4jGraphAdapter(
            uri=cfg.graph_uri or "bolt://localhost:7687",
            user=cfg.graph_user or "neo4j",
            password=cfg.graph_password or "password",
            database=cfg.graph_database or "neo4j",
        )
        _repair_engine_instance = RepairEngine(config=cfg, cache_adapter=cache, graph_adapter=graph)
    return _repair_engine_instance
