"""Routes for listing and retrieving `Run` artifacts through the backend."""

from __future__ import annotations

import hashlib
import json
import os
import re
from io import BytesIO
from mimetypes import guess_type
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import Response as FastAPIResponse
from loguru import logger
from pydantic import BaseModel, Field
from sqlmodel import select
from sqlalchemy import false
from sqlalchemy.ext.asyncio import AsyncSession

from api_service.api.deps import get_current_user
from api_service.common.response import Response, success
from api_service.service.storage import get_s3_client
from api_service.service.public_artifacts import (
    PublicArtifactMetadata,
    PublicArtifactUnavailable,
    PublicObject,
    public_object_metadata,
    project_object,
)
from contracts.events import sanitize_public_runtime_identity_data
from infra.config import settings
from infra.database import get_db
from infra.r2_client import compute_storage_prefix
from infra.public_artifact import (
    is_public_artifact_key,
)
from infra.artifact_repo import (
    get_artifact_owned_by_user,
    list_session_artifacts_owned_by_user,
    to_artifact_ref,
    upsert_session_artifact,
)
from models.artifact import Artifact
from models.session import Session
from models.user import User

router = APIRouter(prefix="/artifacts", tags=["artifacts"])

EDITABLE_EXTENSIONS = {
    ".md",
    ".txt",
    ".json",
    ".yaml",
    ".yml",
    ".py",
    ".sh",
    ".csv",
    ".tsv",
    ".xml",
    ".html",
    ".css",
    ".js",
    ".ts",
    ".toml",
    ".ini",
    ".cfg",
    ".fasta",
    ".fa",
    ".fna",
    ".gff",
    ".gff3",
    ".gtf",
    ".bed",
    ".vcf",
}


def _download_headers(file_name: str) -> dict[str, str]:
    encoded = quote(file_name or "artifact", safe="")
    return {
        "Content-Disposition": f"attachment; filename*=UTF-8''{encoded}",
        "X-Content-Type-Options": "nosniff",
    }


class ArtifactItem(BaseModel):
    """Artifact metadata returned to the browser."""

    id: str
    run_id: str | None
    session_id: str
    file_name: str
    key: str
    storage_key: str
    size_bytes: int | None
    public_size_bytes: int | None = None
    content_type: str | None
    checksum: str | None
    public_checksum: str | None = None
    source_tool: str | None
    root_artifact_id: str | None = None
    parent_artifact_id: str | None = None
    revision: int = 1
    is_current: bool = True
    editable: bool = True
    artifact_role: str | None = None
    artifact_stage: str | None = None
    validation_status: str | None = None
    validation_findings: list[dict] = Field(default_factory=list)
    created_at: str
    updated_at: str


class ArtifactPresignedUrl(BaseModel):
    """Presigned-URL response for direct artifact downloads."""

    url: str
    file_name: str
    content_type: str | None = None
    size_bytes: int | None = None
    public_size_bytes: int | None = None
    public_checksum: str | None = None


class ArtifactRevisionRequest(BaseModel):
    content: str
    base_checksum: str | None = None
    confirm: bool = False
    change_summary: str | None = None
    trigger_validation: bool = True


class ArtifactRevisionResponse(BaseModel):
    artifact: ArtifactItem
    validation_run_id: str | None = None
    validation_status: str | None = None
    findings: list[dict] = Field(default_factory=list)


class ArtifactReviewResponse(BaseModel):
    review_type: str = "artifact_revision_review"
    artifact: ArtifactItem
    summary: str
    findings: list[dict] = Field(default_factory=list)
    options: list[dict] = Field(default_factory=list)


class UploadedArtifactInfo(BaseModel):
    artifact: ArtifactItem
    key: str
    storage_key: str


def _json_findings(value: str | None) -> list[dict]:
    if not value:
        return []
    try:
        data = json.loads(value)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    sanitized = sanitize_public_runtime_identity_data(data)
    return sanitized if isinstance(sanitized, list) else []


def _artifact_item(
    artifact: Artifact,
    *,
    user_id: str,
    public: PublicObject | PublicArtifactMetadata | None = None,
) -> ArtifactItem:
    ref = to_artifact_ref(
        artifact,
        user_id=user_id,
        session_id=str(artifact.session_id),
    )
    return ArtifactItem(
        id=ref.id,
        run_id=str(artifact.run_id) if artifact.run_id else None,
        session_id=str(artifact.session_id),
        file_name=ref.file_name,
        key=ref.key,
        storage_key=ref.storage_key,
        size_bytes=ref.size_bytes,
        public_size_bytes=(
            (
                public.projection.size_bytes
                if isinstance(public, PublicObject)
                else public.size_bytes
            )
            if public is not None
            else None
        ),
        content_type=ref.content_type,
        checksum=artifact.checksum,
        public_checksum=(
            (
                public.projection.checksum
                if isinstance(public, PublicObject)
                else public.checksum
            )
            if public is not None
            else None
        ),
        source_tool=artifact.source_tool,
        root_artifact_id=str(artifact.root_artifact_id or artifact.id),
        parent_artifact_id=(
            str(artifact.parent_artifact_id) if artifact.parent_artifact_id else None
        ),
        revision=int(artifact.revision or 1),
        is_current=bool(artifact.is_current),
        editable=bool(artifact.editable),
        artifact_role=artifact.artifact_role,
        artifact_stage=artifact.artifact_stage,
        validation_status=artifact.validation_status,
        validation_findings=_json_findings(artifact.validation_findings),
        created_at=artifact.created_at.isoformat(),
        updated_at=artifact.updated_at.isoformat(),
    )


def _artifact_relative_key(artifact: object, *, user_id: str) -> str:
    session_id = getattr(artifact, "session_id", None)
    if session_id is None:
        return str(getattr(artifact, "file_name", "") or "")
    return to_artifact_ref(
        artifact,
        user_id=user_id,
        session_id=str(session_id),
    ).key


def _public_artifact(
    artifact: Artifact,
    *,
    user_id: str,
    s3: object | None = None,
) -> PublicObject:
    """Load and project one artifact using its server-only storage key."""

    relative_key = _artifact_relative_key(artifact, user_id=user_id)
    if not is_public_artifact_key(relative_key):
        raise PublicArtifactUnavailable("artifact is not publicly downloadable")
    session_id = getattr(artifact, "session_id", None)
    return project_object(
        s3 or get_s3_client(),
        key=artifact.storage_key,
        file_name=artifact.file_name,
        content_type=getattr(artifact, "content_type", None),
        source_tool=getattr(artifact, "source_tool", None),
        relative_key=relative_key,
        canonical_size_bytes=getattr(artifact, "size_bytes", None),
        canonical_checksum=getattr(artifact, "checksum", None),
        private_storage_prefix=(
            compute_storage_prefix(user_id, str(session_id))
            if session_id is not None
            else None
        ),
        require_canonical_checksum=True,
        user_id=user_id,
        session_id=str(session_id) if session_id is not None else None,
    )


def _public_artifact_metadata(
    artifact: Artifact,
    *,
    user_id: str,
    s3: object | None = None,
) -> PublicArtifactMetadata:
    """Resolve public metadata, bypassing object reads for user uploads."""

    relative_key = _artifact_relative_key(artifact, user_id=user_id)
    if not is_public_artifact_key(relative_key):
        raise PublicArtifactUnavailable("artifact is not publicly downloadable")
    session_id = getattr(artifact, "session_id", None)
    return public_object_metadata(
        s3 or get_s3_client(),
        key=artifact.storage_key,
        file_name=artifact.file_name,
        content_type=getattr(artifact, "content_type", None),
        source_tool=getattr(artifact, "source_tool", None),
        relative_key=relative_key,
        canonical_size_bytes=getattr(artifact, "size_bytes", None),
        canonical_checksum=getattr(artifact, "checksum", None),
        private_storage_prefix=(
            compute_storage_prefix(user_id, str(session_id))
            if session_id is not None
            else None
        ),
        require_canonical_checksum=True,
        user_id=user_id,
        session_id=str(session_id) if session_id is not None else None,
    )


def _is_editable_file(file_name: str, content_type: str | None = None) -> bool:
    suffix = os.path.splitext(file_name or "")[1].lower()
    if suffix in EDITABLE_EXTENSIONS:
        return True
    return bool(content_type and content_type.startswith("text/"))


def _validate_content(file_name: str, content: str) -> tuple[str, list[dict]]:
    findings: list[dict] = []
    lower = file_name.lower()
    if lower.endswith(".json"):
        try:
            json.loads(content)
        except json.JSONDecodeError as exc:
            findings.append(
                {
                    "severity": "error",
                    "line": exc.lineno,
                    "message": "Invalid JSON format",
                    "recommendation": exc.msg,
                }
            )
    if lower.endswith(".py"):
        for index, line in enumerate(content.splitlines(), start=1):
            match = None
            if "volume_ul" in line or "volume" in line.lower():
                match = re.search(r"(?P<value>\d+(?:\.\d+)?)", line)
            if match and float(match.group("value")) > 25:
                findings.append(
                    {
                        "severity": "warning",
                        "line": index,
                        "message": "The liquid volume exceeds AIO's recommended per-step limit",
                        "recommendation": "Split the transfer into multiple steps or reduce the volume to 25 µL or less.",
                    }
                )
    if lower.endswith(".md") and not content.strip():
        findings.append(
            {
                "severity": "error",
                "line": 1,
                "message": "The Markdown document is empty",
                "recommendation": "Add the SOP or report content before submitting it for review.",
            }
        )
    if "TODO" in content or "FIXME" in content:
        line = next(
            (
                idx
                for idx, value in enumerate(content.splitlines(), start=1)
                if "TODO" in value or "FIXME" in value
            ),
            1,
        )
        findings.append(
            {
                "severity": "info",
                "line": line,
                "message": "The document still contains TODO or FIXME markers",
                "recommendation": "Resolve all TODO and FIXME markers before saving.",
            }
        )
    return ("failed" if any(f.get("severity") == "error" for f in findings) else "passed"), findings


async def _verify_session_ownership(
    db: AsyncSession,
    session_id: UUID,
    user_id: UUID,
) -> None:
    """Verify session ownership before listing artifacts."""
    stmt = select(Session.id).where(
        Session.id == session_id,
        Session.user_id == user_id,
        Session.is_deleted == false(),
    )
    result = await db.execute(stmt)
    if result.scalar_one_or_none() is None:
        raise HTTPException(status_code=404, detail="Session not found")


@router.get("", response_model=Response[list[ArtifactItem]])
async def list_artifacts(
    session_id: str,
    run_id: str | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """List artifacts visible to the caller for a session or run."""
    try:
        session_uuid = UUID(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid session_id") from exc

    run_uuid: UUID | None = None
    if run_id:
        try:
            run_uuid = UUID(run_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid run_id") from exc

    await _verify_session_ownership(db, session_uuid, current_user.id)

    artifacts = await list_session_artifacts_owned_by_user(
        db,
        session_id=session_uuid,
        user_id=current_user.id,
        run_id=run_uuid,
    )

    s3 = get_s3_client()
    items: list[ArtifactItem] = []
    for artifact in artifacts:
        ref = to_artifact_ref(
            artifact,
            user_id=str(current_user.id),
            session_id=str(artifact.session_id),
        )
        if not is_public_artifact_key(ref.key):
            continue
        try:
            public = _public_artifact_metadata(
                artifact,
                user_id=str(current_user.id),
                s3=s3,
            )
        except PublicArtifactUnavailable as exc:
            logger.error(f"Artifact public projection failed for {artifact.id}: {exc}")
            raise HTTPException(
                status_code=409,
                detail="Artifact is not safe for public download",
            ) from exc
        items.append(
            _artifact_item(
                artifact,
                user_id=str(current_user.id),
                public=public,
            )
        )
    return success(items)


@router.post("/upload", response_model=Response[list[UploadedArtifactInfo]])
async def upload_artifacts(
    session_id: str,
    files: list[UploadFile] = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Upload files and register them as editable session artifacts where possible."""
    try:
        session_uuid = UUID(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid session_id") from exc
    await _verify_session_ownership(db, session_uuid, current_user.id)
    s3 = get_s3_client()
    prefix = compute_storage_prefix(str(current_user.id), session_id).rstrip("/") + "/"
    output: list[UploadedArtifactInfo] = []

    for file in files:
        safe_name = os.path.basename(file.filename or "").strip()
        if not safe_name:
            continue
        content = await file.read()
        content_type = file.content_type or guess_type(safe_name)[0] or "application/octet-stream"
        checksum = hashlib.sha256(content).hexdigest()
        # Upload objects are immutable canonical inputs.  Binding the storage
        # key to the complete content digest prevents a later upload with the
        # same display name from overwriting bytes already referenced by a run
        # or review receipt.
        storage_key = f"{prefix}uploads/{checksum}/{safe_name}"
        s3.upload_fileobj(
            BytesIO(content),
            settings.R2_GLOBAL_BUCKET,
            storage_key,
            ExtraArgs={"ContentType": content_type},
        )
        artifact = await upsert_session_artifact(
            db,
            session_id=session_uuid,
            storage_key=storage_key,
            file_name=safe_name,
            content_type=content_type,
            size_bytes=len(content),
            checksum=checksum,
            source_tool="user_upload",
        )
        artifact.editable = _is_editable_file(safe_name, content_type)
        artifact.root_artifact_id = artifact.root_artifact_id or artifact.id
        await db.flush()
        await db.refresh(artifact)
        public = _public_artifact_metadata(
            artifact,
            user_id=str(current_user.id),
            s3=s3,
        )
        item = _artifact_item(
            artifact,
            user_id=str(current_user.id),
            public=public,
        )
        output.append(
            UploadedArtifactInfo(
                artifact=item,
                key=item.key,
                storage_key=item.storage_key,
            )
        )

    await db.commit()
    return success(output)


@router.get("/{artifact_id}/revisions", response_model=Response[list[ArtifactItem]])
async def list_artifact_revisions(
    artifact_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return the full revision chain for one artifact root."""
    try:
        artifact_uuid = UUID(artifact_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid artifact_id") from exc

    artifact = await get_artifact_owned_by_user(
        db,
        artifact_id=artifact_uuid,
        user_id=current_user.id,
    )
    if artifact is None:
        raise HTTPException(status_code=404, detail="Artifact not found")
    root_id = artifact.root_artifact_id or artifact.id

    stmt = (
        select(Artifact)
        .join(Session, Session.id == Artifact.session_id)
        .where(
            Artifact.is_deleted.is_(False),
            Session.user_id == current_user.id,
            Session.is_deleted.is_(False),
            (Artifact.root_artifact_id == root_id) | (Artifact.id == root_id),
        )
        .order_by(Artifact.revision.asc(), Artifact.created_at.asc())
    )
    result = await db.execute(stmt)
    revisions = list(result.scalars().all())
    s3 = get_s3_client()
    output: list[ArtifactItem] = []
    for item in revisions:
        try:
            public = _public_artifact_metadata(
                item,
                user_id=str(current_user.id),
                s3=s3,
            )
        except PublicArtifactUnavailable as exc:
            raise HTTPException(
                status_code=409,
                detail="Artifact is not safe for public download",
            ) from exc
        output.append(
            _artifact_item(
                item,
                user_id=str(current_user.id),
                public=public,
            )
        )
    return success(output)


@router.post("/{artifact_id}/revisions", response_model=Response[ArtifactRevisionResponse])
async def create_artifact_revision(
    artifact_id: str,
    payload: ArtifactRevisionRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Create a new immutable revision without overwriting the previous object."""
    if not payload.confirm:
        raise HTTPException(status_code=400, detail="Saving a revision requires confirm=true")
    try:
        artifact_uuid = UUID(artifact_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid artifact_id") from exc

    artifact = await get_artifact_owned_by_user(
        db,
        artifact_id=artifact_uuid,
        user_id=current_user.id,
    )
    if artifact is None:
        raise HTTPException(status_code=404, detail="Artifact not found")
    if not bool(artifact.editable) or not _is_editable_file(
        artifact.file_name,
        artifact.content_type,
    ):
        raise HTTPException(status_code=403, detail="Artifact type is not editable")
    root_id = artifact.root_artifact_id or artifact.id
    if artifact.root_artifact_id is None:
        artifact.root_artifact_id = root_id

    latest_stmt = (
        select(Artifact)
        .where(
            Artifact.is_deleted.is_(False),
            (Artifact.root_artifact_id == root_id) | (Artifact.id == root_id),
        )
        .order_by(Artifact.revision.desc(), Artifact.created_at.desc())
    )
    latest = (await db.execute(latest_stmt)).scalars().first() or artifact
    if payload.base_checksum and payload.base_checksum != latest.checksum:
        raise HTTPException(status_code=409, detail="Artifact checksum changed")

    next_revision = int(latest.revision or 1) + 1
    content_bytes = payload.content.encode("utf-8")
    checksum = hashlib.sha256(content_bytes).hexdigest()
    content_type = latest.content_type or guess_type(latest.file_name)[0] or "text/plain"
    storage_prefix = compute_storage_prefix(
        str(current_user.id),
        str(latest.session_id),
    ).rstrip("/")
    storage_key = (
        f"{storage_prefix}/artifact_revisions/{root_id}/r{next_revision}/"
        f"{latest.file_name}"
    )

    validation_status = None
    findings: list[dict] = []
    if payload.trigger_validation:
        validation_status, findings = _validate_content(latest.file_name, payload.content)

    s3 = get_s3_client()
    s3.upload_fileobj(
        BytesIO(content_bytes),
        settings.R2_GLOBAL_BUCKET,
        storage_key,
        ExtraArgs={"ContentType": content_type},
    )

    current_stmt = select(Artifact).where(
        Artifact.is_deleted.is_(False),
        (Artifact.root_artifact_id == root_id) | (Artifact.id == root_id),
    )
    for item in (await db.execute(current_stmt)).scalars().all():
        item.is_current = False

    revision = Artifact(
        session_id=latest.session_id,
        run_id=latest.run_id,
        storage_key=storage_key,
        file_name=latest.file_name,
        content_type=content_type,
        size_bytes=len(content_bytes),
        checksum=checksum,
        source_tool="artifact_workspace",
        root_artifact_id=root_id,
        parent_artifact_id=latest.id,
        revision=next_revision,
        is_current=True,
        editable=True,
        artifact_role=latest.artifact_role,
        artifact_stage=latest.artifact_stage,
        validation_status=validation_status,
        validation_findings=json.dumps(findings, ensure_ascii=False),
        visibility=latest.visibility,
    )
    db.add(revision)
    await db.flush()
    await db.commit()
    await db.refresh(revision)

    public = _public_artifact_metadata(
        revision,
        user_id=str(current_user.id),
        s3=s3,
    )
    item = _artifact_item(
        revision,
        user_id=str(current_user.id),
        public=public,
    )
    return success(
        ArtifactRevisionResponse(
            artifact=item,
            validation_run_id=f"validation-{revision.id}",
            validation_status=validation_status,
            findings=findings,
        )
    )


@router.post("/{artifact_id}/review", response_model=Response[ArtifactReviewResponse])
async def submit_artifact_review(
    artifact_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Build a review payload for the current artifact revision."""
    try:
        artifact_uuid = UUID(artifact_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid artifact_id") from exc
    artifact = await get_artifact_owned_by_user(
        db,
        artifact_id=artifact_uuid,
        user_id=current_user.id,
    )
    if artifact is None:
        raise HTTPException(status_code=404, detail="Artifact not found")
    try:
        public = _public_artifact_metadata(
            artifact,
            user_id=str(current_user.id),
        )
    except PublicArtifactUnavailable as exc:
        raise HTTPException(
            status_code=409,
            detail="Artifact is not safe for public download",
        ) from exc
    item = _artifact_item(
        artifact,
        user_id=str(current_user.id),
        public=public,
    )
    findings = _json_findings(artifact.validation_findings)
    return success(
        ArtifactReviewResponse(
            artifact=item,
            summary=(
                f"{artifact.file_name} v{artifact.revision} was submitted for review; "
                f"validation status: {artifact.validation_status or 'not_run'}."
            ),
            findings=findings,
            options=[
                {"id": "approved", "label": "Approve", "type": "primary"},
                {"id": "repair", "label": "Request repair", "type": "secondary"},
            ],
        )
    )


@router.get("/{artifact_id}/presigned_url", response_model=Response[ArtifactPresignedUrl])
async def get_artifact_presigned_url(
    artifact_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Generate a presigned URL for an artifact owned by the caller."""
    try:
        artifact_uuid = UUID(artifact_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid artifact_id") from exc

    artifact = await get_artifact_owned_by_user(
        db,
        artifact_id=artifact_uuid,
        user_id=current_user.id,
    )
    if artifact is None:
        raise HTTPException(status_code=404, detail="Artifact not found")

    ref_key = _artifact_relative_key(artifact, user_id=str(current_user.id))
    if not is_public_artifact_key(ref_key):
        raise HTTPException(status_code=404, detail="Artifact not found")
    try:
        public = _public_artifact_metadata(
            artifact,
            user_id=str(current_user.id),
        )
    except PublicArtifactUnavailable as exc:
        raise HTTPException(
            status_code=409,
            detail="Artifact is not safe for public download",
        ) from exc

    return success(
        ArtifactPresignedUrl(
            url=f"/api/v1/artifacts/{artifact.id}/content",
            file_name=artifact.file_name,
            content_type=artifact.content_type,
            size_bytes=artifact.size_bytes,
            public_size_bytes=public.size_bytes,
            public_checksum=public.checksum,
        )
    )


@router.get("/{artifact_id}/content")
async def get_artifact_content(
    artifact_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Proxy artifact content without exposing object storage to the browser."""
    try:
        artifact_uuid = UUID(artifact_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid artifact_id") from exc

    artifact = await get_artifact_owned_by_user(
        db,
        artifact_id=artifact_uuid,
        user_id=current_user.id,
    )
    if artifact is None:
        raise HTTPException(status_code=404, detail="Artifact not found")

    ref_key = _artifact_relative_key(artifact, user_id=str(current_user.id))
    if not is_public_artifact_key(ref_key):
        raise HTTPException(status_code=404, detail="Artifact not found")

    s3 = get_s3_client()
    try:
        public = _public_artifact(
            artifact,
            user_id=str(current_user.id),
            s3=s3,
        )
    except PublicArtifactUnavailable as exc:
        logger.error(f"Artifact public projection failed for {artifact.id}: {exc}")
        raise HTTPException(
            status_code=409,
            detail="Artifact is not safe for public download",
        ) from exc
    return FastAPIResponse(
        content=public.projection.content,
        media_type=artifact.content_type or "application/octet-stream",
        headers={
            **_download_headers(artifact.file_name),
            "X-AIO-Public-SHA256": public.projection.checksum,
        },
    )
