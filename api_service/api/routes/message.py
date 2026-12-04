"""Browser conversation-streaming endpoints backed by the shared run orchestrator."""

import json
import os
import re
from copy import deepcopy
from typing import Any, Mapping

from pathlib import PurePosixPath
from uuid import UUID

from fastapi import Depends, Query, HTTPException
from fastapi.responses import StreamingResponse
from loguru import logger
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from models.artifact import Artifact
from models.session import Session
from models.user import User
from api_service.common.response import Response, success
from api_service.service.history import ChatHistoryService
from api_service.api.deps import get_current_user
from api_service.api.routes.session import router  # Reuse /conversation prefix
from infra.database import get_db
from infra.r2_client import compute_storage_prefix
from api_service.schema.message import AgentMessageStreamReq, RunStopReq
from api_service.schema.history import AgentHistoryReq
from api_service.service.context_usage import ContextUsageService
from api_service.service.run_orchestrator import (
    ActiveRunConflict,
    run_orchestrator,
    SessionNotFound,
    RunNotFound,
    RunNotResumable,
)
from api_service.service.sse import encode_sse_event, stream_run_events
from api_service.service.redis_stream import RedisStreamService
from api_service.service.run_control import run_control_service
from agent_worker.skill_interaction_contract import (
    SkillInteractionContractError,
    load_skill_interaction,
)

SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}

_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_UPLOAD_RECEIPT_SCHEMA = "skill_interaction_upload_receipt.v1"
_UPLOAD_DECISION = "interaction_files_uploaded"
_VECTOR_TOPOLOGY_CANONICALIZER = "vector_upload_topology.v1"
_VECTOR_TOPOLOGY_SEQUENCE_EXTENSIONS = {".fasta", ".fa", ".fna"}
_VECTOR_TOPOLOGY_EMBEDDED_EXTENSIONS = {
    ".gb",
    ".gbk",
    ".gbff",
    ".genbank",
    ".dna",
}
_VECTOR_TOPOLOGY_SOURCE_FORMATS = {
    ".fasta": "fasta",
    ".fa": "fasta",
    ".fna": "fasta",
    ".gb": "genbank",
    ".gbk": "genbank",
    ".gbff": "genbank",
    ".genbank": "genbank",
    ".dna": "snapgene",
}


def _json_value_matches(left: Any, right: Any) -> bool:
    """Compare JSON values without Python's bool/int equality coercion."""

    try:
        return json.dumps(
            left,
            allow_nan=False,
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
        ) == json.dumps(
            right,
            allow_nan=False,
            ensure_ascii=True,
            sort_keys=True,
            separators=(",", ":"),
        )
    except (TypeError, ValueError):
        return False


def _canonicalize_vector_upload_topology(
    *,
    action: Mapping[str, Any],
    artifacts: list[dict[str, Any]],
    extensions: list[str],
    confirmation_payload: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Produce the receipt for the declared vector-topology canonicalizer.

    The generic upload controller selects this handler only from the immutable
    Skill action's ``receipt_canonicalizer``. It never infers this semantic
    path from a review type, action ID, filename, or user prose.
    """

    if len(artifacts) != 1 or len(extensions) != 1:
        raise HTTPException(
            status_code=400,
            detail="The declared upload receipt canonicalizer requires one artifact",
        )
    extension = extensions[0]
    source_format = _VECTOR_TOPOLOGY_SOURCE_FORMATS.get(extension)
    if source_format is None:
        raise HTTPException(
            status_code=400,
            detail="The declared upload receipt canonicalizer does not support this format",
        )

    artifact = artifacts[0]
    artifact_id = str(artifact["artifact_id"])
    artifact_sha256 = str(artifact["sha256"])
    policy = action["upload_policy"]
    confirmation_policy = policy.get("confirmation_policy")
    confirmation_extensions = set(
        (confirmation_policy or {}).get("required_for_extensions") or []
    )
    if extension in _VECTOR_TOPOLOGY_SEQUENCE_EXTENSIONS:
        if extension not in confirmation_extensions or not isinstance(
            confirmation_payload, Mapping
        ):
            raise HTTPException(
                status_code=400,
                detail="The declared upload confirmation is required for this format",
            )
        expected_confirmation = {
            "schema_version": "vector_upload_topology_decision.v1",
            "decision": "user_confirmed",
            "required_topology": "circular",
            "topology": "circular",
            "authority": "user_confirmation",
            "record_scope": "full_length_uploaded_vector",
            "resolver_argument": "circular",
        }
        if not _json_value_matches(confirmation_payload, expected_confirmation):
            raise HTTPException(
                status_code=400,
                detail="The declared upload confirmation payload is invalid",
            )
        authority = "user_confirmation"
        topology = "circular"
        resolver_argument = "circular"
    elif extension in _VECTOR_TOPOLOGY_EMBEDDED_EXTENSIONS:
        if confirmation_payload is not None:
            raise HTTPException(
                status_code=400,
                detail="Client confirmation cannot replace embedded record metadata",
            )
        authority = "embedded_record"
        topology = "read_from_record"
        resolver_argument = None
    else:  # pragma: no cover - guarded by the source-format table above
        raise HTTPException(
            status_code=400,
            detail="The declared upload receipt canonicalizer does not support this format",
        )

    topology_decision = {
        "schema_version": "vector_upload_topology_decision.v1",
        "decision": "server_canonicalized",
        "required_topology": "circular",
        "topology": topology,
        "authority": authority,
        "record_scope": "full_length_uploaded_vector",
        "source_format": source_format,
        "resolver_argument": resolver_argument,
        "artifact_id": artifact_id,
        "artifact_sha256": artifact_sha256,
    }
    return {
        "canonicalizer_id": _VECTOR_TOPOLOGY_CANONICALIZER,
        "receipt": {
            "schema_version": "vector_upload_authority.v1",
            "source_route": "explicit_exact_artifact",
            "artifact_id": artifact_id,
            "artifact_sha256": artifact_sha256,
            "source_format": source_format,
            "topology_decision": topology_decision,
        },
    }


_UPLOAD_RECEIPT_CANONICALIZERS = {
    _VECTOR_TOPOLOGY_CANONICALIZER: _canonicalize_vector_upload_topology,
}


def _safe_upload_artifact_reference(
    artifact: Artifact,
    *,
    user_id: UUID,
    session_id: UUID,
    accepted_extensions: set[str],
) -> tuple[dict[str, Any], str]:
    """Rebuild one immutable upload reference from its owned database row."""

    if artifact.source_tool != "user_upload":
        raise HTTPException(status_code=400, detail="Upload artifact is unavailable")
    file_name = str(artifact.file_name or "").strip()
    file_name_path = PurePosixPath(file_name)
    if (
        not file_name
        or file_name_path.is_absolute()
        or ".." in file_name_path.parts
        or len(file_name_path.parts) != 1
        or file_name_path.name != file_name
        or "\\" in file_name
        or any(ord(char) < 32 for char in file_name)
    ):
        raise HTTPException(status_code=400, detail="Upload filename is invalid")
    extension = os.path.splitext(file_name)[1].lower()
    if extension not in accepted_extensions:
        raise HTTPException(
            status_code=400,
            detail="Upload file format is not accepted by this exact action",
        )
    checksum = str(artifact.checksum or "").strip().lower()
    sha256 = f"sha256:{checksum}" if re.fullmatch(r"[0-9a-f]{64}", checksum) else ""
    if _SHA256_RE.fullmatch(sha256) is None:
        raise HTTPException(
            status_code=400,
            detail="Upload artifact has no verified SHA-256",
        )
    prefix = compute_storage_prefix(str(user_id), str(session_id)).rstrip("/") + "/"
    storage_key = str(artifact.storage_key or "")
    if not storage_key.startswith(prefix):
        raise HTTPException(status_code=400, detail="Upload storage scope is invalid")
    relative_key = storage_key[len(prefix) :]
    relative_path = PurePosixPath(relative_key)
    storage_path = PurePosixPath(storage_key)
    if (
        relative_path.is_absolute()
        or ".." in relative_path.parts
        or len(relative_path.parts) < 3
        or relative_path.parts[0] != "uploads"
        or str(relative_path) != relative_key
        or "\\" in relative_key
        or relative_path.name != file_name
        or storage_path.is_absolute()
        or ".." in storage_path.parts
        or str(storage_path) != storage_key
    ):
        raise HTTPException(status_code=400, detail="Upload is not session-scoped")
    size_bytes = artifact.size_bytes
    if isinstance(size_bytes, bool) or not isinstance(size_bytes, int) or size_bytes <= 0:
        raise HTTPException(status_code=400, detail="Upload size is invalid")
    return (
        {
            "artifact_id": str(artifact.id),
            "name": file_name,
            "path": f"/home/user/bucket/{relative_key}",
            "key": relative_key,
            "storage_key": storage_key,
            "size_bytes": size_bytes,
            "sha256": sha256,
            "content_type": artifact.content_type,
        },
        extension,
    )


async def _canonical_interaction_upload_resume_value(
    db: AsyncSession,
    *,
    session_id: UUID,
    user_id: UUID,
    value: str,
) -> str:
    """Canonicalize only a hash-bound Skill ``verified_upload`` response."""

    try:
        payload = json.loads(value)
    except (TypeError, ValueError):
        return value
    if not isinstance(payload, dict):
        return value
    if not (
        payload.get("decision") == _UPLOAD_DECISION
        or payload.get("resume_kind") == "verified_upload"
        or payload.get("schema_version") == _UPLOAD_RECEIPT_SCHEMA
    ):
        return value
    if payload.get("decision") != _UPLOAD_DECISION:
        raise HTTPException(status_code=400, detail="Invalid upload response envelope")

    binding = payload.get("interaction_contract")
    try:
        _, interaction, canonical_binding = load_skill_interaction(
            binding,
            expected_kind="input",
        )
    except SkillInteractionContractError as exc:
        raise HTTPException(
            status_code=400,
            detail="Upload response is not bound to a valid Skill interaction",
        ) from exc
    if not isinstance(binding, Mapping) or dict(binding) != canonical_binding:
        raise HTTPException(
            status_code=400,
            detail="Upload interaction binding is not canonical",
        )
    if payload.get("review_type") != interaction.get("review_type"):
        raise HTTPException(status_code=400, detail="Upload review type does not match")
    action_id = str(payload.get("id") or "").strip()
    action = next(
        (
            candidate
            for candidate in interaction.get("actions") or []
            if candidate.get("id") == action_id
        ),
        None,
    )
    if not isinstance(action, Mapping):
        raise HTTPException(status_code=400, detail="Upload action was not declared")
    if (
        action.get("resume_kind") != "verified_upload"
        or payload.get("resume_kind") != action.get("resume_kind")
        or payload.get("input_kind") != action.get("input_kind")
    ):
        raise HTTPException(
            status_code=400,
            detail="Upload action transport does not match its Skill contract",
        )
    policy = action.get("upload_policy")
    if not isinstance(policy, Mapping):  # Defensive: loader already enforces this.
        raise HTTPException(status_code=400, detail="Upload action policy is invalid")
    artifacts = payload.get("artifacts")
    multiple = policy.get("multiple")
    max_files = policy.get("max_files")
    if (
        not isinstance(artifacts, list)
        or not artifacts
        or not isinstance(max_files, int)
        or len(artifacts) > max_files
        or (multiple is False and len(artifacts) != 1)
    ):
        raise HTTPException(
            status_code=400,
            detail="Upload artifact count does not match the exact action policy",
        )
    artifact_ids: list[UUID] = []
    for submitted in artifacts:
        if not isinstance(submitted, Mapping):
            raise HTTPException(status_code=400, detail="Upload artifact is invalid")
        try:
            artifact_id = UUID(str(submitted.get("artifact_id") or ""))
        except (TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=400,
                detail="Upload artifact id is missing",
            ) from exc
        artifact_ids.append(artifact_id)
    if len(set(artifact_ids)) != len(artifact_ids):
        raise HTTPException(status_code=400, detail="Upload artifact ids are duplicated")

    result = await db.execute(
        select(Artifact)
        .join(Session, Session.id == Artifact.session_id)
        .where(
            Artifact.id.in_(artifact_ids),
            Artifact.session_id == session_id,
            Artifact.is_deleted.is_(False),
            Artifact.is_current.is_(True),
            Session.user_id == user_id,
            Session.is_deleted.is_(False),
        )
    )
    rows = result.scalars().all()
    by_id = {row.id: row for row in rows}
    if len(by_id) != len(artifact_ids) or any(
        artifact_id not in by_id for artifact_id in artifact_ids
    ):
        raise HTTPException(status_code=400, detail="Upload artifact is unavailable")

    accepted_extensions = set(policy.get("accept") or [])
    canonical_artifacts: list[dict[str, Any]] = []
    extensions: list[str] = []
    for artifact_id in artifact_ids:
        reference, extension = _safe_upload_artifact_reference(
            by_id[artifact_id],
            user_id=user_id,
            session_id=session_id,
            accepted_extensions=accepted_extensions,
        )
        canonical_artifacts.append(reference)
        extensions.append(extension)

    confirmation_policy = policy.get("confirmation_policy")
    confirmation_extensions = set(
        (confirmation_policy or {}).get("required_for_extensions") or []
    )
    confirmation_required = any(
        extension in confirmation_extensions for extension in extensions
    )
    submitted_confirmation = payload.get("confirmation_payload")
    canonical_confirmation: dict[str, Any] | None = None
    if confirmation_required:
        declared_confirmation = action.get("upload_confirmation")
        declared_metadata = (
            declared_confirmation.get("metadata_payload")
            if isinstance(declared_confirmation, Mapping)
            else None
        )
        if (
            not isinstance(submitted_confirmation, Mapping)
            or not isinstance(declared_metadata, Mapping)
            or not _json_value_matches(submitted_confirmation, declared_metadata)
        ):
            raise HTTPException(
                status_code=400,
                detail="Upload confirmation does not match the exact Skill action",
            )
        canonical_confirmation = deepcopy(dict(declared_metadata))
    elif submitted_confirmation is not None:
        raise HTTPException(
            status_code=400,
            detail="This upload action does not accept a confirmation payload",
        )

    canonicalizer_id = str(action.get("receipt_canonicalizer") or "").strip()
    canonicalization: dict[str, Any] | None = None
    if canonicalizer_id:
        canonicalizer = _UPLOAD_RECEIPT_CANONICALIZERS.get(canonicalizer_id)
        if canonicalizer is None:
            raise HTTPException(
                status_code=400,
                detail="The declared upload receipt canonicalizer is unsupported",
            )
        canonicalization = canonicalizer(
            action=action,
            artifacts=canonical_artifacts,
            extensions=extensions,
            confirmation_payload=canonical_confirmation,
        )

    canonical = {
        "schema_version": _UPLOAD_RECEIPT_SCHEMA,
        "decision": _UPLOAD_DECISION,
        "review_type": interaction["review_type"],
        "id": action["id"],
        "resume_kind": action["resume_kind"],
        "input_kind": action["input_kind"],
        "interaction_contract": canonical_binding,
        "artifacts": canonical_artifacts,
    }
    if canonicalizer_id:
        canonical["receipt_canonicalizer"] = canonicalizer_id
    if canonical_confirmation is not None:
        canonical["confirmation_payload"] = canonical_confirmation
    if canonicalization is not None:
        canonical["canonicalization"] = canonicalization
    return json.dumps(canonical, ensure_ascii=True, sort_keys=True, separators=(",", ":"))

async def _sse_from_orchestrator(
    run_id: UUID,
    last_id: str,
    extra_headers: dict[str, str] | None = None,
    after_order: int = 0,
) -> StreamingResponse:
    """Create an SSE response that forwards orchestrator events.

    `sse.stream_run_events` centralizes reconnect continuation and duplicate
    review-card suppression for both the /message and /runs entry points.
    """
    headers = {**SSE_HEADERS, **(extra_headers or {})}
    return StreamingResponse(
        stream_run_events(run_id, last_id, after_order=after_order),
        media_type="text/event-stream",
        headers=headers,
    )


@router.post("/{c_id}/message/stream")
async def stream_messages(
    c_id: UUID,
    payload: AgentMessageStreamReq,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> StreamingResponse:
    """Create a `Run` for a browser message and return its live SSE stream."""
    try:
        run_id = await run_orchestrator.create_and_enqueue(
            db,
            session_id=c_id,
            user_id=current_user.id,
            message=payload.message,
            recursion_limit=payload.recursion_limit,
            artifact_context=payload.artifact_context,
            locale=payload.locale,
            locale_is_manual=payload.locale_is_manual,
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

    return await _sse_from_orchestrator(
        run_id, last_id="0-0", extra_headers={"X-Run-Id": str(run_id)}
    )


@router.post("/{c_id}/run/{run_id}/stop")
async def stop_run(
    c_id: UUID,
    run_id: UUID,
    payload: RunStopReq,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Response:
    """Request cooperative cancellation of a browser-visible `Run`."""
    try:
        result = await run_orchestrator.stop(
            db,
            session_id=c_id,
            run_id=run_id,
            user_id=current_user.id,
            reason=payload.reason,
        )
    except SessionNotFound:
        raise HTTPException(status_code=404, detail="Session not found")
    except RunNotFound:
        raise HTTPException(status_code=404, detail="Run not found")

    return success(data=result)


class AgentResumeReq(BaseModel):
    """Request body for resuming an interrupted browser-side `Run`."""

    command: str = "resume"
    value: str  # "approved" or user feedback text
    last_event_id: str = "0-0"


@router.post("/{c_id}/run/{run_id}/resume")
async def resume_run(
    c_id: UUID,
    run_id: UUID,
    payload: AgentResumeReq,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> StreamingResponse:
    """Resume an interrupted `Run` and immediately attach to its event stream."""
    resume_value = await _canonical_interaction_upload_resume_value(
        db,
        session_id=c_id,
        user_id=current_user.id,
        value=payload.value,
    )
    try:
        resume_last_id = await run_orchestrator.resume(
            db,
            session_id=c_id,
            run_id=run_id,
            user_id=current_user.id,
            resume_value=resume_value,
            last_event_id=payload.last_event_id,
        )
    except SessionNotFound:
        raise HTTPException(status_code=404, detail="Session not found")
    except RunNotFound:
        raise HTTPException(status_code=404, detail="Run not found")
    except RunNotResumable as e:
        raise HTTPException(status_code=409, detail=e.reason)

    return await _sse_from_orchestrator(run_id, last_id=resume_last_id)


@router.get("/{c_id}/run/{run_id}/stream")
async def resume_stream_from_redis(
    c_id: UUID,
    run_id: UUID,
    last_event_id: str = Query("0-0"),
    after_order: int = Query(0),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> StreamingResponse:
    """Reconnect to an existing `Run`'s live stream.

    `after_order` resumes after the progress already applied by the client and
    replays only newer business events, preventing UI rollback and duplicate
    display of resolved review cards.
    """
    try:
        await run_orchestrator.verify_session(db, c_id, current_user.id)
        await run_orchestrator.get_run_status(
            db, run_id=run_id, user_id=current_user.id
        )
    except SessionNotFound:
        raise HTTPException(status_code=404, detail="Session not found")
    except RunNotFound:
        raise HTTPException(status_code=404, detail="Run not found")

    return await _sse_from_orchestrator(
        run_id, last_id=last_event_id, after_order=after_order
    )


@router.get("/{c_id}/run/{run_id}/status")
async def get_run_status(
    c_id: UUID,
    run_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Response:
    """Return the current run view for reconnect recovery and input gating."""
    try:
        await run_orchestrator.verify_session(db, c_id, current_user.id)
        data = await run_orchestrator.get_run_status(
            db, run_id=run_id, user_id=current_user.id
        )
    except SessionNotFound:
        raise HTTPException(status_code=404, detail="Session not found")
    except RunNotFound:
        raise HTTPException(status_code=404, detail="Run not found")

    return success(data=data)


@router.post("/{c_id}/history")
async def conversation_history(
    c_id: UUID,
    payload: AgentHistoryReq,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Response:
    """Replay a conversation's mixed messages and persisted events."""
    try:
        await run_orchestrator.verify_session(db, c_id, current_user.id)
    except SessionNotFound:
        raise HTTPException(status_code=404, detail="Session not found")

    data = await ChatHistoryService.load_history(
        db=db,
        session_id=c_id,
        run_id=payload.run_id,
        limit=payload.limit,
        cursor=payload.after_seq,
        user_id=current_user.id,
    )
    return success(data=data)


@router.get("/{c_id}/context_usage")
async def get_context_usage(
    c_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Response:
    """Return the latest context-usage snapshot for the session."""
    try:
        await run_orchestrator.verify_session(db, c_id, current_user.id)
    except SessionNotFound:
        raise HTTPException(status_code=404, detail="Session not found")

    data = await ContextUsageService.get_session_usage(db, session_id=c_id)
    return success(data=data)
