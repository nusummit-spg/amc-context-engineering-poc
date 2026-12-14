# ===========================================================================
# Copyright © NuSummit Technologies Pvt Ltd. All rights reserved.
# 
# Author: NuSummit Developers
#
# ===========================================================================

"""WS3 — /docs endpoints: document metadata, chunk inspection, and deletion."""
from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.api.deps import Container, CurrentUser, get_container
from app.core.errors import NotFoundError
from app.models.api import DocumentDetailOut, DocumentSummaryOut

router = APIRouter(prefix="/docs", tags=["docs"])


@router.get("", response_model=list[DocumentSummaryOut])
async def list_documents(container: Container = Depends(get_container)):
    """Retrieve list documents.

    Args:
        container (Container): Dependency injection container providing application services.

    Returns:
        List of documents.
    """
    from app.api.routes.legacy_guard31 import reject_legacy_in_verified_mode
    reject_legacy_in_verified_mode(route="/docs")
    try:
        docs = await container.vector.list_documents()
        return [
            DocumentSummaryOut(
                document_id=d["document_id"],
                filename=d.get("title") or d["document_id"],
                title=d.get("title"),
                doc_type=d.get("doc_type") or "unknown",
                category=d.get("category") or "other",
                chunk_count=d.get("chunk_count", 0),
                taxonomy_paths=d.get("taxonomy_paths", []),
            )
            for d in docs
        ]
    except Exception:
        return []


@router.get("/{document_id}", response_model=DocumentDetailOut)
async def get_document(document_id: str, container: Container = Depends(get_container)):
    """Retrieve get document.

    Args:
        document_id (str): Unique identifier of the document.
        container (Container): Dependency injection container providing application services.

    Returns:
        The requested document.
    """
    from app.api.routes.legacy_guard31 import reject_legacy_in_verified_mode
    reject_legacy_in_verified_mode(route="/docs/{document_id}")
    docs = await container.vector.list_documents()
    match = next((d for d in docs if d["document_id"] == document_id), None)
    if match is None:
        raise NotFoundError(f"Document not found: {document_id}")
    chunks = await container.vector.get_document_chunks(document_id)
    return DocumentDetailOut(
        document_id=document_id,
        filename=match.get("title") or document_id,
        title=match.get("title"),
        doc_type=match.get("doc_type") or "unknown",
        category=match.get("category") or "other",
        chunk_count=len(chunks),
        taxonomy_paths=match.get("taxonomy_paths", []),
        chunks=chunks,
    )


@router.delete("/{document_id}")
async def delete_document(
    document_id: str,
    current_user: CurrentUser,
    delete_source_file: bool = Query(default=True),
    container: Container = Depends(get_container),
):
    """Delete a document from FAISS, Neo4j graph, SQLite registry, and source_docs/."""
    from app.api.routes.legacy_guard31 import reject_legacy_in_verified_mode
    reject_legacy_in_verified_mode(route="/docs/{document_id}")
    role = (current_user.role or "").lower()
    if "admin" not in role and "compliance" not in role:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Document deletion requires admin or compliance_officer role",
        )
    from app.services.document_registry import delete_document_everywhere
    from app.retrieval.cache import get_semantic_cache

    result = await delete_document_everywhere(
        document_id,
        vector_store=container.vector,
        graph_client=container.graph,
        delete_source_file=delete_source_file,
    )
    if not result.get("deleted"):
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=result.get("error"))
    try:
        get_semantic_cache().invalidate()
    except Exception:
        pass
    return result
