# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
# 
# Author: NuSummit Developers
#
# ===========================================================================

"""WS3 — Async task queue for ingestion jobs (simple asyncio queue, no Celery).

A single background worker consumes jobs so heavy ingestion (LLM extraction)
never blocks API requests. Job status is polled via /ingest/status/{job_id}.
"""
import asyncio
import logging
import time
import traceback
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from uuid import uuid4

logger = logging.getLogger("tasks")


@dataclass
class IngestJob:
    job_id: str
    paths: list[Path]
    status: str = "queued"          # queued | running | completed | failed | rejected
    docs_done: int = 0
    docs_total: int = 0
    chunks_added: int = 0
    stage: str = "queued"
    source: str = "manual_upload"
    triggered_by: Optional[str] = None
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    errors: list[str] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)


class IngestQueue:
    def __init__(self, max_queue_size: int = 100, max_job_history: int = 1000) -> None:
        """Initialize a new instance of IngestQueue.
        
        Args:
            max_queue_size (int): Maximum number of jobs in queue (prevents unbounded growth)
            max_job_history (int): Maximum number of completed jobs to keep in memory
        """
        self._queue: asyncio.Queue[IngestJob] = asyncio.Queue(maxsize=max_queue_size)
        self._jobs: OrderedDict[str, IngestJob] = OrderedDict()
        self._max_job_history = max_job_history
        self._worker_task: Optional[asyncio.Task] = None
        self._pipeline = None  # set at startup (avoids import cycle)

    def bind_pipeline(self, pipeline) -> None:
        """Bind pipeline.

        Args:
            pipeline: The pipeline.
        """
        self._pipeline = pipeline

    def start(self) -> None:
        """Start operation.
        """
        if self._worker_task is None:
            self._worker_task = asyncio.create_task(self._worker())

    async def stop(self) -> None:
        """Stop worker task gracefully with timeout."""
        if self._worker_task:
            self._worker_task.cancel()
            try:
                await asyncio.wait_for(self._worker_task, timeout=5.0)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
            except Exception as exc:
                logger.warning("Error stopping ingest queue worker: %s", exc)
            finally:
                self._worker_task = None

    def _persist_job(self, job: IngestJob) -> None:
        """Persist job state to SQLite ingest_jobs table (best-effort)."""
        import json
        from datetime import datetime, timezone
        try:
            from app.core.database import SessionLocal
            from app.schemas.documents_registry_table import IngestJobRecord
            from app.services.document_registry import ensure_registry_tables

            db = SessionLocal()
            try:
                ensure_registry_tables(db)
                rec = db.get(IngestJobRecord, job.job_id)
                if rec is None:
                    rec = IngestJobRecord(
                        job_id=job.job_id,
                        created_at=datetime.fromtimestamp(job.created_at, tz=timezone.utc).isoformat(),
                    )
                    db.add(rec)
                rec.source = job.source
                rec.status = job.status
                rec.stage = job.stage
                rec.docs_total = int(job.docs_total)
                rec.docs_done = int(job.docs_done)
                rec.chunks_added = int(job.chunks_added)
                rec.errors_json = json.dumps(job.errors, default=str) if job.errors else None
                rec.file_paths_json = json.dumps([str(p) for p in job.paths], default=str)
                rec.triggered_by = job.triggered_by
                rec.started_at = job.started_at
                rec.finished_at = job.finished_at
                db.commit()
            finally:
                db.close()
        except Exception as exc:
            logger.debug("Could not persist ingest job %s to DB: %s", job.job_id, exc)

    def enqueue(
        self,
        paths: list[Path],
        *,
        source: str = "manual_upload",
        triggered_by: Optional[str] = None,
    ) -> IngestJob:
        """Enqueue file paths for asynchronous canonical ingestion."""
        job = IngestJob(
            job_id=str(uuid4()),
            paths=[Path(p) for p in paths],
            docs_total=len(paths),
            source=source,
            triggered_by=triggered_by,
        )

        # Prune old completed jobs before adding new (LRU eviction)
        while len(self._jobs) >= self._max_job_history:
            oldest_id, oldest_job = self._jobs.popitem(last=False)
            logger.info("Pruned old job from history: %s (status=%s)", oldest_id, oldest_job.status)

        self._jobs[job.job_id] = job

        try:
            self._queue.put_nowait(job)
        except asyncio.QueueFull:
            job.status = "rejected"
            job.stage = "rejected"
            job.errors.append("Queue full - too many pending jobs. Try again later.")
            logger.error("Ingest queue full (%d jobs), rejecting job %s", self._queue.qsize(), job.job_id)

        self._persist_job(job)
        return job

    def get_job(self, job_id: str) -> Optional[IngestJob]:
        """Retrieve job from memory or hydrate from durable SQLite ingest_jobs table."""
        job = self._jobs.get(job_id)
        if job is not None:
            return job
        import json
        try:
            from app.core.database import SessionLocal
            from app.schemas.documents_registry_table import IngestJobRecord
            db = SessionLocal()
            try:
                rec = db.get(IngestJobRecord, job_id)
                if rec is None:
                    return None
                paths = [Path(p) for p in json.loads(rec.file_paths_json or "[]")]
                errs = json.loads(rec.errors_json or "[]")
                return IngestJob(
                    job_id=rec.job_id,
                    paths=paths,
                    status=rec.status,
                    docs_done=rec.docs_done,
                    docs_total=rec.docs_total,
                    chunks_added=rec.chunks_added,
                    stage=rec.stage,
                    source=rec.source,
                    triggered_by=rec.triggered_by,
                    started_at=rec.started_at,
                    finished_at=rec.finished_at,
                    errors=errs,
                )
            finally:
                db.close()
        except Exception:
            return None

    def list_jobs(
        self,
        limit: int = 20,
        offset: int = 0,
        status_filter: Optional[str] = None,
    ) -> list[dict]:
        """Return durable + in-memory ingestion jobs ordered by newest first."""
        import json
        from datetime import datetime, timezone
        seen: dict[str, dict] = {}
        try:
            from app.core.database import SessionLocal
            from app.schemas.documents_registry_table import IngestJobRecord
            from app.services.document_registry import ensure_registry_tables

            db = SessionLocal()
            try:
                ensure_registry_tables(db)
                q = db.query(IngestJobRecord)
                if status_filter:
                    q = q.filter(IngestJobRecord.status == status_filter.lower())
                recs = q.order_by(IngestJobRecord.created_at.desc()).offset(offset).limit(limit).all()
                for r in recs:
                    file_paths = json.loads(r.file_paths_json or "[]")
                    errs = json.loads(r.errors_json or "[]")
                    seen[r.job_id] = {
                        "task_id": r.job_id,
                        "filename": ", ".join(Path(p).name for p in file_paths) or r.source,
                        "source": r.source,
                        "status": (r.status or "queued").upper(),
                        "stage": r.stage,
                        "docs_total": r.docs_total,
                        "docs_done": r.docs_done,
                        "chunks_added": r.chunks_added,
                        "progress": (r.docs_done / r.docs_total) if r.docs_total else (1.0 if r.status == "completed" else 0.0),
                        "errors": errs,
                        "started_at": r.started_at or r.created_at,
                        "completed_at": r.finished_at,
                        "triggered_by": r.triggered_by,
                    }
            finally:
                db.close()
        except Exception:
            pass

        for j in reversed(list(self._jobs.values())):
            if status_filter and j.status.lower() != status_filter.lower():
                continue
            if j.job_id not in seen:
                seen[j.job_id] = {
                    "task_id": j.job_id,
                    "filename": ", ".join(p.name for p in j.paths) or j.source,
                    "source": j.source,
                    "status": j.status.upper(),
                    "stage": j.stage,
                    "docs_total": j.docs_total,
                    "docs_done": j.docs_done,
                    "chunks_added": j.chunks_added,
                    "progress": (j.docs_done / j.docs_total) if j.docs_total else (1.0 if j.status == "completed" else 0.0),
                    "errors": j.errors,
                    "started_at": j.started_at or datetime.fromtimestamp(j.created_at, tz=timezone.utc).isoformat(),
                    "completed_at": j.finished_at,
                    "triggered_by": j.triggered_by,
                }
        return list(seen.values())[:limit]

    async def _worker(self) -> None:
        """Consume ingestion jobs sequentially with single task_done() guarantee."""
        from datetime import datetime, timezone
        while True:
            job: Optional[IngestJob] = None
            try:
                job = await self._queue.get()
                job.status = "running"
                job.started_at = datetime.now(timezone.utc).isoformat()
                self._persist_job(job)

                if self._pipeline is None:
                    raise RuntimeError("IngestQueue pipeline is not bound")

                for path in job.paths:
                    job.stage = f"ingesting {path.name}"
                    self._persist_job(job)
                    try:
                        doc = await self._pipeline.ingest_file(
                            path,
                            source_type=job.source,
                            uploaded_by=job.triggered_by,
                        )
                        job.docs_done += 1
                        meta = getattr(doc, "metadata", None) or {}
                        job.chunks_added += int(meta.get("indexed_chunks", 0) or 0)
                    except Exception as exc:
                        logger.error(
                            "Ingestion failed for %s: %s\n%s",
                            path.name,
                            exc,
                            traceback.format_exc(),
                        )
                        job.errors.append(f"{path.name}: {exc}")

                job.status = "failed" if job.errors and job.docs_done == 0 else "completed"
                job.stage = "done"
                job.finished_at = datetime.now(timezone.utc).isoformat()
                self._persist_job(job)

            except asyncio.CancelledError:
                raise
            except Exception as worker_exc:
                logger.error("Ingest worker error: %s", worker_exc, exc_info=True)
                if job is not None:
                    job.status = "failed"
                    job.stage = "error"
                    job.errors.append(str(worker_exc))
                    job.finished_at = datetime.now(timezone.utc).isoformat()
                    self._persist_job(job)
                await asyncio.sleep(1)
            finally:
                if job is not None:
                    self._queue.task_done()


ingest_queue = IngestQueue()
