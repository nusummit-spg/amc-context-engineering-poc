"""
Cache adapter implementations (In-Memory and SQLite durable storage).
"""
import asyncio
import fnmatch
import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from .base import CacheAdapter

logger = logging.getLogger("amc_repair.cache")


class MemoryCacheAdapter(CacheAdapter):
    """Thread-safe in-memory CacheAdapter with real TTL expiration support."""

    def __init__(self):
        """Initialize a new instance of MemoryCacheAdapter."""
        self._store: Dict[str, Dict[str, Any]] = {}
        self._expirations: Dict[str, float] = {}
        self._lock = threading.Lock()

    def _is_expired_unlocked(self, key: str, now: Optional[float] = None) -> bool:
        exp = self._expirations.get(key)
        if exp is None:
            return False
        now_ts = now if now is not None else time.time()
        if now_ts >= exp:
            self._store.pop(key, None)
            self._expirations.pop(key, None)
            return True
        return False

    async def get(self, key: str) -> Optional[Dict[str, Any]]:
        """Retrieve a cached entry if present and not TTL-expired."""
        with self._lock:
            if self._is_expired_unlocked(key):
                return None
            return self._store.get(key)

    async def set(self, key: str, value: Dict[str, Any], ttl_seconds: Optional[int] = None) -> bool:
        """Store a dictionary entry with optional TTL in seconds."""
        with self._lock:
            self._store[key] = value
            if ttl_seconds is not None and ttl_seconds > 0:
                self._expirations[key] = time.time() + float(ttl_seconds)
            else:
                self._expirations.pop(key, None)
            return True

    async def delete(self, key: str) -> bool:
        """Delete an entry by key."""
        with self._lock:
            self._expirations.pop(key, None)
            if key in self._store:
                del self._store[key]
                return True
            return False

    async def get_keys_by_pattern(self, pattern: str) -> List[str]:
        """Return non-expired keys matching a glob pattern."""
        now_ts = time.time()
        with self._lock:
            keys = list(self._store.keys())
            live: List[str] = []
            for k in keys:
                if self._is_expired_unlocked(k, now=now_ts):
                    continue
                if fnmatch.fnmatch(k, pattern):
                    live.append(k)
            return live

    async def close(self):
        """Clear in-memory state."""
        with self._lock:
            self._store.clear()
            self._expirations.clear()


class SQLiteCacheAdapter(CacheAdapter):
    """Durable SQLite-backed CacheAdapter using stdlib sqlite3 (WAL mode, zero external deps)."""

    def __init__(self, db_path: str | Path = "repair_engine_cache.db"):
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=30.0)
        with self._lock:
            cur = self._conn.cursor()
            if self.db_path != ":memory:":
                cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=30000")
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS repair_cache_kv (
                    cache_key TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    expires_at REAL NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            cur.execute("CREATE INDEX IF NOT EXISTS idx_repair_cache_exp ON repair_cache_kv(expires_at)")
            self._conn.commit()
            cur.close()

    def _get_sync(self, key: str) -> Optional[Dict[str, Any]]:
        now = time.time()
        with self._lock:
            cur = self._conn.cursor()
            row = cur.execute(
                "SELECT payload_json, expires_at FROM repair_cache_kv WHERE cache_key = ?",
                (key,),
            ).fetchone()
            if not row:
                cur.close()
                return None
            payload_json, expires_at = row
            if expires_at is not None and now >= expires_at:
                cur.execute("DELETE FROM repair_cache_kv WHERE cache_key = ?", (key,))
                self._conn.commit()
                cur.close()
                return None
            cur.close()
            return json.loads(payload_json)

    def _set_sync(self, key: str, value: Dict[str, Any], ttl_seconds: Optional[int]) -> bool:
        now = time.time()
        exp = (now + float(ttl_seconds)) if (ttl_seconds is not None and ttl_seconds > 0) else None
        serialized = json.dumps(value, default=str)
        with self._lock:
            cur = self._conn.cursor()
            cur.execute(
                """
                INSERT INTO repair_cache_kv (cache_key, payload_json, expires_at, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    expires_at = excluded.expires_at,
                    updated_at = excluded.updated_at
                """,
                (key, serialized, exp, now),
            )
            self._conn.commit()
            cur.close()
        return True

    def _delete_sync(self, key: str) -> bool:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("DELETE FROM repair_cache_kv WHERE cache_key = ?", (key,))
            deleted = cur.rowcount > 0
            self._conn.commit()
            cur.close()
            return deleted

    def _keys_sync(self, pattern: str) -> List[str]:
        now = time.time()
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("DELETE FROM repair_cache_kv WHERE expires_at IS NOT NULL AND expires_at <= ?", (now,))
            self._conn.commit()
            rows = cur.execute("SELECT cache_key FROM repair_cache_kv").fetchall()
            cur.close()
            return [r[0] for r in rows if fnmatch.fnmatch(r[0], pattern)]

    async def get(self, key: str) -> Optional[Dict[str, Any]]:
        return await asyncio.to_thread(self._get_sync, key)

    async def set(self, key: str, value: Dict[str, Any], ttl_seconds: Optional[int] = None) -> bool:
        return await asyncio.to_thread(self._set_sync, key, value, ttl_seconds)

    async def delete(self, key: str) -> bool:
        return await asyncio.to_thread(self._delete_sync, key)

    async def get_keys_by_pattern(self, pattern: str) -> List[str]:
        return await asyncio.to_thread(self._keys_sync, pattern)

    async def close(self):
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None


# Alias for compatibility with Task 2.2
MemoryAdapter = MemoryCacheAdapter
