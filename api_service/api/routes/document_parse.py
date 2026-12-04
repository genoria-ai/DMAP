"""Document parse job routes."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from api_service.api.deps import get_current_user
from api_service.common.response import Response, success
from api_service.schema.document_parse import (
    DocumentParseCreateReq,
    DocumentParseJobResp,
    DocumentParseRetryResp,
)
from api_service.service.document_parse import (
    DocumentParseError,
    DocumentParseNotFound,
    DocumentParseService,
)
from contracts.events import sanitize_runtime_identity_text
from infra.artifact_repo import strip_session_prefix
from infra.database import get_db
from infra.database import async_session
from models.document_parse_job import DocumentParseJob
from models.user import User


router = APIRouter(prefix="/document-parses", tags=["document-parses"])

_PUBLIC_STATUS_ALIASES = {
    "uploading_to_mineru": "uploading",
}


def _public_output_manifest(job: DocumentParseJob) -> dict | None:
    """Project a persisted parse manifest into browser-safe relative metadata."""

    manifest = job.output_manifest
    if not isinstance(manifest, dict):
        return None

    files = []
    raw_files = manifest.get("files")
    if isinstance(raw_files, list):
        for raw_file in raw_files:
            if not isinstance(raw_file, dict):
                continue
            key = raw_file.get("key")
            if isinstance(key, str) and key.strip():
                key = strip_session_prefix(
                    key,
                    user_id=str(job.user_id),
                    session_id=str(job.session_id),
                )
            if not isinstance(key, str) or not key.strip():
                storage_key = raw_file.get("storage_key")
                if isinstance(storage_key, str) and storage_key.strip():
                    key = strip_session_prefix(
                        storage_key,
                        user_id=str(job.user_id),
                        session_id=str(job.session_id),
                    )
            if not isinstance(key, str) or not key.strip():
                path = raw_file.get("path")
                if isinstance(path, str) and path.strip():
                    key = f"document_parses/{job.id}/{path.lstrip('/')}"
            if not isinstance(key, str) or not key.strip():
                continue
            files.append(
                {
                    field: raw_file.get(field)
                    for field in (
                        "role",
                        "file_name",
                        "content_type",
                        "size_bytes",
                        "checksum",
                    )
                    if field in raw_file
                }
                | {"key": key}
            )

    return {
        "parse_job_id": str(job.id),
        "source_artifact_id": (
            str(job.source_artifact_id) if job.source_artifact_id else None
        ),
        "files": files,
    }


async def _process_document_parse_job(
    job_id: UUID,
    *,
    language_mode: str = "auto",
) -> None:
    """Run one parse job in the API background task queue."""

    async with async_session() as db:
        job = await db.get(DocumentParseJob, job_id)
        if job is None:
            return
        await DocumentParseService.process_with_mineru(
            db,
            job=job,
            language_mode=language_mode or "auto",
        )


def _schedule_parse_job(
    background_tasks: BackgroundTasks,
    *,
    job: DocumentParseJob,
    language_mode: str = "auto",
) -> None:
    background_tasks.add_task(
        _process_document_parse_job,
        job.id,
        language_mode=language_mode or "auto",
    )


def _to_response(job: DocumentParseJob) -> DocumentParseJobResp:
    return DocumentParseJobResp(
        id=job.id,
        session_id=job.session_id,
        source_artifact_id=job.source_artifact_id,
        source_key=strip_session_prefix(
            job.source_storage_key,
            user_id=str(job.user_id),
            session_id=str(job.session_id),
        ),
        source_file_name=job.source_file_name,
        source_content_type=job.source_content_type,
        source_size_bytes=job.source_size_bytes,
        status=_PUBLIC_STATUS_ALIASES.get(str(job.status), str(job.status)),
        output_manifest=_public_output_manifest(job),
        error_message=sanitize_runtime_identity_text(job.error_message),
        retry_of_job_id=job.retry_of_job_id,
        created_at=job.created_at,
        updated_at=job.updated_at,
        started_at=job.started_at,
        completed_at=job.completed_at,
    )


def _map_error(exc: DocumentParseError) -> HTTPException:
    detail = sanitize_runtime_identity_text(str(exc))
    if isinstance(exc, DocumentParseNotFound):
        return HTTPException(status_code=404, detail=detail)
    return HTTPException(status_code=400, detail=detail)


@router.post("", response_model=Response[DocumentParseJobResp])
async def create_document_parse(
    payload: DocumentParseCreateReq,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Create and schedule a parse job for a session-owned uploaded PDF."""

    try:
        job = await DocumentParseService.create_job(
            db,
            user_id=current_user.id,
            session_id=payload.session_id,
            source_key=payload.source_key,
        )
    except DocumentParseError as exc:
        raise _map_error(exc) from exc
    _schedule_parse_job(
        background_tasks,
        job=job,
        language_mode=payload.language_mode or "auto",
    )
    return success(_to_response(job))


@router.get("", response_model=Response[list[DocumentParseJobResp]])
async def list_document_parses(
    session_id: UUID = Query(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """List parse jobs for one owned session."""

    try:
        jobs = await DocumentParseService.list_owned_jobs(
            db,
            user_id=current_user.id,
            session_id=session_id,
        )
    except DocumentParseError as exc:
        raise _map_error(exc) from exc
    return success([_to_response(job) for job in jobs])


@router.get("/{job_id}", response_model=Response[DocumentParseJobResp])
async def get_document_parse(
    job_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Fetch one parse job owned by the current user."""

    try:
        job = await DocumentParseService.get_owned_job(
            db,
            job_id=job_id,
            user_id=current_user.id,
        )
    except DocumentParseError as exc:
        raise _map_error(exc) from exc
    return success(_to_response(job))


@router.post("/{job_id}/retry", response_model=Response[DocumentParseRetryResp])
async def retry_document_parse(
    job_id: UUID,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Create and schedule a new job using a previous parse job's source file."""

    try:
        job = await DocumentParseService.retry_job(
            db,
            job_id=job_id,
            user_id=current_user.id,
        )
    except DocumentParseError as exc:
        raise _map_error(exc) from exc
    _schedule_parse_job(background_tasks, job=job)
    return success(DocumentParseRetryResp(job=_to_response(job)))
