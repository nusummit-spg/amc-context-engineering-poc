# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
# 
# Author: NuSummit Developers
#
# ===========================================================================

"""WS3 — /ingest endpoints: upload, batch, status polling with mandatory authentication."""
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, UploadFile, status

from app.api.deps import Container, CurrentUser, get_container
from app.core.errors import NotFoundError, ValidationFailedError
from app.models.api import IngestJobResponse, IngestStatusResponse
from app.tasks.queue import ingest_queue

router = APIRouter(prefix="/ingest", tags=["ingest"])


def _require_ingest_permission(current_user: CurrentUser) -> None:
    """Ensure user has admin or compliance_officer privileges for ingestion."""
    r = (current_user.role or "").lower()
    if "admin" not in r and "compliance" not in r:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Ingestion requires admin or compliance_officer role. Current: {current_user.role}",
        )


@router.post("/file", response_model=IngestJobResponse)
async def ingest_file(
    file: UploadFile,
    current_user: CurrentUser,
    container: Container = Depends(get_container),
) -> IngestJobResponse:
    """Create or process ingest file. Requires authenticated admin/compliance_officer."""
    _require_ingest_permission(current_user)
    # W29_INGEST_HTTP_GUARD: reject before writing upload files or queueing jobs.
    from amc_publication.vector_bridge28 import verified_mode
    if verified_mode() == 'enforce':
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail='Legacy ingestion disabled; use reviewed quarantine and publication')
    from app.services.document_registry import sanitize_filename, save_bytes_into_canonical_source_docs
    safe_name = sanitize_filename(file.filename or "upload")
    ext = Path(safe_name).suffix.lower()

    supported = container.pipeline._registry.supported_extensions()
    if ext not in supported:
        raise ValidationFailedError(
            f"Unsupported file type {ext!r}", {"supported": supported}
        )

    content = await file.read()
    dest = save_bytes_into_canonical_source_docs(content, safe_name)
    job = ingest_queue.enqueue(
        [dest],
        source="ingest_api",
        triggered_by=current_user.username,
    )
    return IngestJobResponse(job_id=job.job_id, status=job.status, filename=dest.name)


@router.post("/batch", response_model=IngestJobResponse)
async def ingest_batch(
    current_user: CurrentUser,
    container: Container = Depends(get_container),
) -> IngestJobResponse:
    """Ingest every supported file in the configured corpus directory."""
    _require_ingest_permission(current_user)
    from amc_publication.vector_bridge28 import verified_mode
    if verified_mode() == 'enforce':
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail='Legacy batch ingest disabled; use reviewed corpus publication')
    corpus_dir = Path(container.settings.corpus_dir)
    if not corpus_dir.exists():
        raise NotFoundError(f"Corpus directory not found: {corpus_dir}")
    supported = set(container.pipeline._registry.supported_extensions())
    paths = sorted(
        p for p in corpus_dir.rglob("*") if p.is_file() and p.suffix.lower() in supported
    )
    if not paths:
        raise NotFoundError(f"No supported documents found in {corpus_dir}")
    job = ingest_queue.enqueue(paths)
    return IngestJobResponse(
        job_id=job.job_id, status=job.status,
        detail=f"{len(paths)} document(s) queued",
    )


@router.get("/status/{job_id}", response_model=IngestStatusResponse)
async def ingest_status(
    job_id: str,
    current_user: CurrentUser,
) -> IngestStatusResponse:
    """Retrieve ingest status."""
    _require_ingest_permission(current_user)
    job = ingest_queue.get_job(job_id)
    if job is None:
        raise NotFoundError(f"Unknown ingest job: {job_id}")
    return IngestStatusResponse(
        job_id=job.job_id,
        status=job.status,
        progress={
            "stage": job.stage,
            "docs_done": job.docs_done,
            "docs_total": job.docs_total,
            "errors": job.errors,
        },
    )
