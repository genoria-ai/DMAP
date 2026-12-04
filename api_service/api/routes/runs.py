"""External `Run` control endpoints for API-key clients."""

from __future__ import annotations

from typing import List
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response as FastAPIResponse
from fastapi.responses import StreamingResponse
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from api_service.api.deps import get_current_tenant
from api_service.common.error_codes import ErrorCode
from api_service.common.exceptions import RateLimitError
from api_service.common.response import Response, success
from api_service.schema.runs import (
    CreateRunRequest,
    RunActionRequest,
    RunFileItem,
    RunResponse,
    RunUsage,
)
from api_service.schema.session import SessionCreateReq
from api_service.service.run import RunService
from api_service.service.run_orchestrator import (
    ActiveRunConflict,
    RunNotFound,
    RunNotResumable,
    SessionNotFound,
    TenantConcurrencyLimitExceeded,
    run_orchestrator,
)
from api_service.service.session import SessionService
from api_service.service.sse import encode_sse_event, stream_run_events
from api_service.service.storage import get_s3_client
from api_service.service.public_artifacts import (
    PublicArtifactUnavailable,
    public_object_metadata,
    project_object,
)
from contracts.events import sanitize_runtime_identity_text
from infra.artifact_repo import (
    get_artifact_owned_by_user,
    list_run_artifacts,
    to_artifact_ref,
)
from infra.r2_client import compute_storage_prefix
from infra.release_fingerprint import public_run_attestation
from infra.public_artifact import is_public_artifact_key
from infra.database import get_db
from models.tenant import Tenant
from models.user import User

router = APIRouter(tags=["External API v1"])

SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


def _download_headers(file_name: str) -> dict[str, str]:
    encoded = quote(file_name or "artifact", safe="")
    return {
        "Content-Disposition": f"attachment; filename*=UTF-8''{encoded}",
        "X-Content-Type-Options": "nosniff",
    }

async def _sse_from_orchestrator(
    run_id: UUID, last_id: str, after_order: int = 0
) -> StreamingResponse:
    """Create an SSE response that forwards orchestrator events.

    This endpoint shares `sse.stream_run_events` with /message, including
    after_order continuation and pending-review-card replay suppression. This
    prevents full-stream UI rollback and missing or duplicate review cards
    when reconnecting to a paused run.
    """
    return StreamingResponse(
        stream_run_events(run_id, last_id, after_order=after_order),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


def _run_to_response(run) -> RunResponse:
    """Convert a `Run` ORM object to the external API response model."""

    code_design = RunService.get_code_design_metadata(run)
    return RunResponse(
        run_id=run.id,
        session_id=run.session_id,
        status=run.status,
        stop_reason=run.stop_reason,
        error_message=sanitize_runtime_identity_text(run.error_message),
        started_at=run.started_at,
        ended_at=run.ended_at,
        code_design=code_design,
        release_attestation=public_run_attestation(run.release_attestation),
        usage=RunUsage(
            llm_input_tokens=run.llm_input_tokens,
            llm_output_tokens=run.llm_output_tokens,
            llm_calls=run.llm_calls,
            tool_calls=run.tool_calls,
            sandbox_compute_ms=run.sandbox_compute_ms,
            duration_ms=run.duration_ms,
        ),
    )


@router.post("/runs")
async def create_run(
    payload: CreateRunRequest,
    db: AsyncSession = Depends(get_db),
    tenant_user: tuple[Tenant, User] = Depends(get_current_tenant),
) -> StreamingResponse:
    """Create a `Run` and return the same SSE event protocol as the Web UI."""
    _tenant, user = tenant_user

    if payload.code_design is not None:
        raise HTTPException(
            status_code=400,
            detail=(
                "code_design metadata is server-managed and cannot be supplied "
                "through the public run endpoint"
            ),
        )

    # If an external client omits `session_id`, create a session automatically
    # so every request still maps to the shared internal Session/Run model.
    if payload.session_id is None:
        session = await SessionService.create(
            db,
            user.id,
            SessionCreateReq(goal=payload.message[:200]),
        )
        await db.commit()
        await db.refresh(session)
        session_id = session.id
    else:
        session_id = payload.session_id

    try:
        run_id = await run_orchestrator.create_and_enqueue(
            db,
            session_id=session_id,
            user_id=user.id,
            message=payload.message,
            recursion_limit=payload.recursion_limit,
            tenant_id=_tenant.id,
            tenant_run_limit=_tenant.max_concurrent_runs,
            code_design=payload.code_design,
        )
    except SessionNotFound:
        raise HTTPException(status_code=404, detail="Session not found")
    except ActiveRunConflict as e:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Session already has an active run",
                "active_run_id": str(e.run_id),
                "status": e.status,
            },
        )
    except TenantConcurrencyLimitExceeded as e:
        raise RateLimitError(
            message=f"Concurrent run limit {e.limit} exceeded",
            retry_after=15,
            error_code=ErrorCode.CONCURRENCY_LIMITED.value,
        )

    logger.info(
        f"[ExternalAPI] tenant={_tenant.id} user={user.id} created run={run_id}"
    )
    return await _sse_from_orchestrator(run_id, last_id="0-0")


@router.post("/runs/{run_id}/actions")
async def run_action(
    run_id: UUID,
    payload: RunActionRequest,
    db: AsyncSession = Depends(get_db),
    tenant_user: tuple[Tenant, User] = Depends(get_current_tenant),
):
    """Resume or stop a `Run` through the unified external control endpoint."""
    _tenant, user = tenant_user

    # The external URL omits `session_id`, so resolve ownership from the run
    # row before delegating to the shared orchestrator.
    run = await RunService.get_by_id(db, run_id, user_id=user.id)
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")

    if payload.action == "stop":
        reason = payload.value or "user_cancelled"
        try:
            result = await run_orchestrator.stop(
                db,
                session_id=run.session_id,
                run_id=run_id,
                user_id=user.id,
                reason=reason,
                tenant_id=_tenant.id,
            )
        except SessionNotFound:
            raise HTTPException(status_code=404, detail="Session not found")
        except RunNotFound:
            raise HTTPException(status_code=404, detail="Run not found")
        return success(data=result)

    # resume
    if not payload.value:
        raise HTTPException(
            status_code=400, detail="`value` is required for resume action"
        )
    try:
        resume_last_id = await run_orchestrator.resume(
            db,
            session_id=run.session_id,
            run_id=run_id,
            user_id=user.id,
            resume_value=payload.value,
            last_event_id=payload.last_event_id,
            tenant_id=_tenant.id,
            tenant_run_limit=_tenant.max_concurrent_runs,
        )
    except SessionNotFound:
        raise HTTPException(status_code=404, detail="Session not found")
    except RunNotFound:
        raise HTTPException(status_code=404, detail="Run not found")
    except RunNotResumable as e:
        raise HTTPException(status_code=409, detail=e.reason)
    except TenantConcurrencyLimitExceeded as e:
        raise RateLimitError(
            message=f"Concurrent run limit {e.limit} exceeded",
            retry_after=15,
            error_code=ErrorCode.CONCURRENCY_LIMITED.value,
        )

    return await _sse_from_orchestrator(run_id, last_id=resume_last_id)


@router.get("/runs/{run_id}", response_model=Response[RunResponse])
async def get_run(
    run_id: UUID,
    db: AsyncSession = Depends(get_db),
    tenant_user: tuple[Tenant, User] = Depends(get_current_tenant),
):
    """Return status and usage for a `Run` owned by the current user."""
    _tenant, user = tenant_user
    run = await RunService.get_by_id(db, run_id, user_id=user.id)
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")
    return success(data=_run_to_response(run))


@router.get("/runs/{run_id}/events")
async def reconnect_events(
    run_id: UUID,
    last_event_id: str = Query("0-0", description="Redis Stream cursor"),
    after_order: int = Query(
        0,
        description=(
            "Highest event order already applied by the client; used to deduplicate "
            "replayed events and review cards after reconnection"
        ),
    ),
    db: AsyncSession = Depends(get_db),
    tenant_user: tuple[Tenant, User] = Depends(get_current_tenant),
) -> StreamingResponse:
    """Reconnect an external client to a `Run` event stream from a cursor."""
    _tenant, user = tenant_user
    run = await RunService.get_by_id(db, run_id, user_id=user.id)
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")

    return await _sse_from_orchestrator(
        run_id, last_id=last_event_id, after_order=after_order
    )


@router.get("/runs/{run_id}/files", response_model=Response[List[RunFileItem]])
async def list_run_files(
    run_id: UUID,
    db: AsyncSession = Depends(get_db),
    tenant_user: tuple[Tenant, User] = Depends(get_current_tenant),
):
    """List artifacts produced by a `Run` owned by the current user."""
    _tenant, user = tenant_user
    run = await RunService.get_by_id(db, run_id, user_id=user.id)
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")

    artifacts = await list_run_artifacts(db, run_id=run_id, user_id=user.id)
    items: List[RunFileItem] = []
    s3 = get_s3_client()
    for artifact in artifacts:
        ref = to_artifact_ref(
            artifact,
            user_id=str(user.id),
            session_id=str(artifact.session_id),
        )
        if not is_public_artifact_key(ref.key):
            continue
        try:
            public = public_object_metadata(
                s3,
                key=artifact.storage_key,
                file_name=artifact.file_name,
                content_type=artifact.content_type,
                source_tool=artifact.source_tool,
                relative_key=ref.key,
                canonical_size_bytes=artifact.size_bytes,
                canonical_checksum=getattr(artifact, "checksum", None),
                private_storage_prefix=compute_storage_prefix(
                    str(user.id),
                    str(artifact.session_id),
                ),
                require_canonical_checksum=True,
                user_id=user.id,
                session_id=artifact.session_id,
            )
        except PublicArtifactUnavailable as exc:
            logger.error(f"Run artifact public projection failed for {artifact.id}: {exc}")
            raise HTTPException(
                status_code=409,
                detail="Run artifact is not safe for public download",
            ) from exc
        items.append(
            RunFileItem(
                artifact_id=artifact.id,
                file_name=ref.file_name,
                key=ref.key,
                storage_key=ref.storage_key,
                size_bytes=ref.size_bytes,
                public_size_bytes=public.size_bytes,
                content_type=ref.content_type,
                public_checksum=public.checksum,
                source_tool=artifact.source_tool,
                created_at=artifact.created_at,
            )
        )
    return success(data=items)


# Scope external downloads under a run to avoid conflicts with JWT-authenticated
# internal file routes and to keep API-key client semantics explicit.


@router.get("/runs/{run_id}/files/{artifact_id}/content")
async def get_run_file_content(
    run_id: UUID,
    artifact_id: UUID,
    db: AsyncSession = Depends(get_db),
    tenant_user: tuple[Tenant, User] = Depends(get_current_tenant),
):
    """Stream one artifact belonging to the specified `Run`."""
    _tenant, user = tenant_user

    # Verify both run ownership and artifact membership before streaming.
    run = await RunService.get_by_id(db, run_id, user_id=user.id)
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")

    artifact = await get_artifact_owned_by_user(
        db, artifact_id=artifact_id, user_id=user.id
    )
    if artifact is None or artifact.run_id != run_id:
        raise HTTPException(status_code=404, detail="File not found")

    ref = to_artifact_ref(
        artifact,
        user_id=str(user.id),
        session_id=str(artifact.session_id),
    )
    if not is_public_artifact_key(ref.key):
        raise HTTPException(status_code=404, detail="File not found")

    s3 = get_s3_client()
    try:
        public = project_object(
            s3,
            key=artifact.storage_key,
            file_name=artifact.file_name,
            content_type=artifact.content_type,
            source_tool=artifact.source_tool,
            relative_key=ref.key,
            canonical_size_bytes=artifact.size_bytes,
            canonical_checksum=artifact.checksum,
            private_storage_prefix=compute_storage_prefix(
                str(user.id),
                str(artifact.session_id),
            ),
            require_canonical_checksum=True,
            user_id=user.id,
            session_id=artifact.session_id,
        )
    except PublicArtifactUnavailable as exc:
        raise HTTPException(
            status_code=409,
            detail="Run artifact is not safe for public download",
        ) from exc

    return FastAPIResponse(
        content=public.projection.content,
        media_type=artifact.content_type or "application/octet-stream",
        headers={
            **_download_headers(artifact.file_name),
            "X-AIO-Public-SHA256": public.projection.checksum,
        },
    )
