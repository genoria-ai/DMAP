"""User-scoped file-proxy routes backed by object storage."""

import asyncio
import hashlib
import math
import os
import posixpath
import re
from mimetypes import guess_type
from typing import List
from urllib.parse import quote
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel
from fastapi.responses import Response as FastAPIResponse
from sqlalchemy import false
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from api_service.common.response import success, Response
from infra.config import settings
from infra.r2_client import compute_storage_prefix
from infra.artifact_repo import (
    R2ObjectMeta,
    attach_object_sha256,
    upsert_session_artifact,
)
from infra.database import get_db
from api_service.api.deps import get_current_user
from models.session import Session
from models.user import User
from api_service.service.storage import get_s3_client, get_s3_presign_client
from api_service.service.public_artifacts import (
    PublicArtifactMetadata,
    PublicArtifactUnavailable,
    PublicObject,
    public_object_metadata,
    project_object,
)
from infra.public_artifact import (
    is_public_artifact_key,
)
from infra.artifact_repo import list_session_artifacts_owned_by_user
from loguru import logger

MAX_UPLOAD_SIZE = 100 * 1024 * 1024  # 100MB
MULTIPART_PART_SIZE = 64 * 1024 * 1024  # 64MB
MULTIPART_URL_EXPIRES_SECONDS = 3600
ALLOWED_EXTENSIONS = {
    ".fasta", ".fa", ".fna", ".faa", ".txt", ".csv", ".xlsx", ".json",
    ".gb", ".gbk", ".genbank", ".dna", ".gff3",
    ".fastq", ".fq", ".ab1", ".pdf", ".tsv", ".bed", ".vcf", ".gff", ".gtf",
    ".md",
}

router = APIRouter(prefix="/files", tags=["files"])

BUCKET_NAME = settings.R2_GLOBAL_BUCKET


def _get_prefix(user_id: str, session_id: str) -> str:
    """Compute the object-storage prefix for a user and session."""
    return compute_storage_prefix(user_id, session_id).rstrip("/") + "/"


def _download_headers(file_name: str) -> dict[str, str]:
    encoded = quote(file_name or "download", safe="")
    return {
        "Content-Disposition": f"attachment; filename*=UTF-8''{encoded}",
        "X-Content-Type-Options": "nosniff",
    }


def _is_safe_path(relative_key: str) -> bool:
    """Validate that a user-supplied relative path is safe."""
    if not relative_key:
        return False
    if "\x00" in relative_key:
        return False
    if relative_key.startswith("/") or relative_key.startswith("\\"):
        return False
    normalized = posixpath.normpath(relative_key)
    if normalized.startswith("..") or "/.." in normalized or normalized == ".":
        return False
    parts = normalized.split("/")
    if any(p == ".." for p in parts):
        return False
    return True


def _safe_join(prefix: str, relative_key: str) -> str:
    """Join a storage prefix and user path while preventing path traversal."""
    if not _is_safe_path(relative_key):
        raise HTTPException(status_code=400, detail="Invalid file path")
    if not prefix:
        return relative_key
    full = f"{prefix.rstrip('/')}/{relative_key.lstrip('/')}"
    if not full.startswith(prefix.rstrip("/") + "/"):
        raise HTTPException(status_code=400, detail="Invalid file path")
    return full


def _safe_upload_storage_key(prefix: str, file_name: str) -> str:
    return _safe_join(prefix, f"uploads/{file_name}")


def _ensure_storage_key_in_session(prefix: str, storage_key: str) -> str:
    """Resolve a public relative upload token to its private storage key.

    Older clients may still submit the full user/session-prefixed key.  Accept
    that form for compatibility, but never return it to new browser clients.
    """

    normalized = posixpath.normpath(str(storage_key or "").strip())
    session_prefix = prefix.rstrip("/") + "/"
    relative_key = (
        normalized[len(session_prefix) :]
        if normalized.startswith(session_prefix)
        else normalized
    )
    if (
        normalized.startswith("..")
        or not _is_safe_path(relative_key)
        or not relative_key.startswith("uploads/")
    ):
        raise HTTPException(status_code=400, detail="Invalid upload key")
    return _safe_join(prefix, relative_key)


def _normalize_upload_name(raw_name: str) -> str:
    safe_name = os.path.basename(raw_name or "").strip()
    if not safe_name or not _is_safe_path(safe_name):
        raise HTTPException(status_code=400, detail="Invalid filename")
    ext = os.path.splitext(safe_name)[1].lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=400, detail=f"Unsupported file extension: {ext}")
    return safe_name


def _max_upload_bytes() -> int:
    return settings.MAX_UPLOAD_SIZE_GB * 1024 * 1024 * 1024


def _validate_upload_size(size: int) -> None:
    if size <= 0:
        raise HTTPException(status_code=400, detail="File size must be positive")
    if size > _max_upload_bytes():
        raise HTTPException(status_code=413, detail="File exceeds upload limit")


async def _delete_unregistered_upload(s3: object, storage_key: str) -> bool:
    """Best-effort compensation for a completed but unregistered upload."""

    try:
        await asyncio.to_thread(
            s3.delete_object,
            Bucket=BUCKET_NAME,
            Key=storage_key,
        )
        return True
    except Exception as exc:
        logger.error(f"Failed to delete unregistered upload object: {exc}")
        return False


async def _verify_session_ownership(
    db: AsyncSession,
    *,
    session_id: str,
    user_id,
) -> UUID:
    try:
        session_uuid = UUID(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid session_id") from exc

    stmt = select(Session.id).where(
        Session.id == session_uuid,
        Session.user_id == user_id,
        Session.is_deleted == false(),
    )
    result = await db.execute(stmt)
    if result.scalar_one_or_none() is None:
        raise HTTPException(status_code=404, detail="Session not found")

    return session_uuid


class FileItem(BaseModel):
    """Object-list item returned to the frontend."""

    key: str
    last_modified: str
    size: int
    public_size_bytes: int | None = None
    public_checksum: str | None = None


async def _session_artifact_map(
    db: AsyncSession,
    *,
    session_id: UUID,
    user_id: UUID,
) -> dict[str, object]:
    """Return canonical current artifact metadata keyed by private storage key."""

    try:
        artifacts = await list_session_artifacts_owned_by_user(
            db,
            session_id=session_id,
            user_id=user_id,
        )
    except Exception as exc:
        # Legacy/mocked callers may have no artifact table available.  The
        # listing can still render, but formal release validation will reject
        # missing public hashes instead of treating them as evidence.
        logger.warning(f"Unable to resolve file artifact metadata: {exc}")
        return {}
    return {str(item.storage_key): item for item in artifacts}


def _project_file_object(
    s3: object,
    *,
    full_key: str,
    relative_key: str,
    listed_size: int | None,
    artifact: object | None,
    user_id: UUID,
    session_id: UUID,
) -> PublicObject:
    return project_object(
        s3,
        key=full_key,
        file_name=os.path.basename(relative_key),
        content_type=(
            getattr(artifact, "content_type", None)
            or guess_type(relative_key)[0]
        ),
        source_tool=getattr(artifact, "source_tool", None),
        relative_key=relative_key,
        canonical_size_bytes=(
            getattr(artifact, "size_bytes", None)
            if artifact is not None
            else listed_size
        ),
        canonical_checksum=getattr(artifact, "checksum", None),
        private_storage_prefix=compute_storage_prefix(
            str(user_id), str(session_id)
        ),
        require_canonical_checksum=artifact is not None,
        user_id=user_id,
        session_id=session_id,
    )


def _public_file_metadata(
    s3: object,
    *,
    full_key: str,
    relative_key: str,
    listed_size: int | None,
    artifact: object | None,
    user_id: UUID,
    session_id: UUID,
) -> PublicArtifactMetadata:
    return public_object_metadata(
        s3,
        key=full_key,
        file_name=os.path.basename(relative_key),
        content_type=(
            getattr(artifact, "content_type", None)
            or guess_type(relative_key)[0]
        ),
        source_tool=getattr(artifact, "source_tool", None),
        relative_key=relative_key,
        canonical_size_bytes=(
            getattr(artifact, "size_bytes", None)
            if artifact is not None
            else listed_size
        ),
        canonical_checksum=getattr(artifact, "checksum", None),
        private_storage_prefix=compute_storage_prefix(
            str(user_id), str(session_id)
        ),
        require_canonical_checksum=artifact is not None,
        user_id=user_id,
        session_id=session_id,
    )


@router.get("", response_model=Response[list[FileItem]])
async def list_files(
    session_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """List files visible to the caller under a user/session prefix."""
    session_uuid = await _verify_session_ownership(
        db,
        session_id=session_id,
        user_id=current_user.id,
    )
    s3 = get_s3_client()
    prefix = _get_prefix(str(current_user.id), session_id)

    try:
        contents = []
        continuation_token = None
        while True:
            kwargs = {"Bucket": BUCKET_NAME, "Prefix": prefix}
            if continuation_token:
                kwargs["ContinuationToken"] = continuation_token
            response = s3.list_objects_v2(**kwargs)
            contents.extend(response.get("Contents", []))
            if not response.get("IsTruncated"):
                break
            continuation_token = response.get("NextContinuationToken")
            if not continuation_token:
                break
    except Exception as e:
        error_code = (
            e.response.get("Error", {}).get("Code") if hasattr(e, "response") else None
        )
        if error_code == "NoSuchBucket":
            return success([])
        logger.error(f"Error listing objects: {e}")
        return success([])

    artifact_map = await _session_artifact_map(
        db,
        session_id=session_uuid,
        user_id=current_user.id,
    )
    files = []
    for obj in contents:
        raw_key = obj["Key"]
        # Skip directory placeholder objects.
        if not raw_key or (raw_key.endswith("/") and obj["Size"] == 0):
            continue
        display_key = raw_key
        if prefix and display_key.startswith(prefix):
            display_key = display_key[len(prefix) :]
        display_key = display_key.lstrip("/")
        if not display_key or not is_public_artifact_key(display_key):
            continue
        artifact = artifact_map.get(raw_key)
        public: PublicArtifactMetadata | None = None
        try:
            public = _public_file_metadata(
                s3,
                full_key=raw_key,
                relative_key=display_key,
                listed_size=int(obj.get("Size", 0) or 0),
                artifact=artifact,
                user_id=current_user.id,
                session_id=session_uuid,
            )
        except PublicArtifactUnavailable as exc:
            if artifact is not None:
                logger.error(f"File public projection failed for {display_key}: {exc}")
                raise HTTPException(
                    status_code=409,
                    detail="File is not safe for public download",
                ) from exc
            logger.warning(f"Unable to derive public metadata for {display_key}: {exc}")
        files.append(
            FileItem(
                key=display_key,
                last_modified=obj["LastModified"].isoformat(),
                size=obj["Size"],
                public_size_bytes=(
                    public.size_bytes if public is not None else None
                ),
                public_checksum=(
                    public.checksum if public is not None else None
                ),
            )
        )
    return success(files)


@router.get("/{key:path}/presigned_url", response_model=Response[dict])
async def get_presigned_url(
    key: str,
    session_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Generate a presigned download URL for a file owned by the caller."""
    await _verify_session_ownership(
        db,
        session_id=session_id,
        user_id=current_user.id,
    )
    prefix = _get_prefix(str(current_user.id), session_id)
    _safe_join(prefix, key)

    if not is_public_artifact_key(key):
        raise HTTPException(status_code=404, detail="File not found")
    encoded_key = quote(key, safe="/")
    encoded_session = quote(session_id, safe="")
    return success(
        {
            "url": (
                f"/api/v1/files/{encoded_key}/content"
                f"?session_id={encoded_session}"
            )
        }
    )


@router.get("/{key:path}/content")
async def get_file_content(
    key: str,
    session_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Proxy file content without exposing storage details to the browser."""
    session_uuid = await _verify_session_ownership(
        db,
        session_id=session_id,
        user_id=current_user.id,
    )
    s3 = get_s3_client()
    prefix = _get_prefix(str(current_user.id), session_id)
    full_key = _safe_join(prefix, key)

    if not is_public_artifact_key(key):
        raise HTTPException(status_code=404, detail="File not found")

    try:
        content_type = guess_type(key)[0]
        artifact_map = await _session_artifact_map(
            db,
            session_id=session_uuid,
            user_id=current_user.id,
        )
        artifact = artifact_map.get(full_key)
        public = _project_file_object(
            s3,
            full_key=full_key,
            relative_key=key,
            listed_size=None,
            artifact=artifact,
            user_id=current_user.id,
            session_id=session_uuid,
        )
        return FastAPIResponse(
            content=public.projection.content,
            media_type=content_type or "application/octet-stream",
            headers={
                **_download_headers(os.path.basename(key)),
                "X-AIO-Public-SHA256": public.projection.checksum,
            },
        )
    except PublicArtifactUnavailable as e:
        logger.error(f"File public projection failed for {key}: {e}")
        raise HTTPException(
            status_code=409,
            detail="File is not safe for public download",
        ) from e
    except Exception as e:
        logger.error(f"Error getting file: {e}")
        error_code = (
            e.response.get("Error", {}).get("Code") if hasattr(e, "response") else None
        )
        if error_code in {"NoSuchKey", "404", "NotFound"}:
            raise HTTPException(status_code=404, detail="File not found") from e
        raise HTTPException(status_code=500, detail="Failed to get file") from e


class UploadedFileInfo(BaseModel):
    """Metadata for one uploaded attachment."""

    name: str
    path: str
    key: str
    storage_key: str
    size: int
    content_type: str | None = None
    artifact_id: UUID
    sha256: str | None = None


class MultipartInitRequest(BaseModel):
    filename: str
    size: int
    content_type: str | None = None


class MultipartInitResponse(BaseModel):
    upload_id: str
    key: str
    storage_key: str
    part_size: int
    part_count: int
    expires_in: int


class MultipartPartUrlRequest(BaseModel):
    upload_id: str
    storage_key: str
    part_number: int


class MultipartPartUrlResponse(BaseModel):
    url: str
    part_number: int
    expires_in: int


class MultipartCompletedPart(BaseModel):
    part_number: int
    etag: str


class MultipartCompleteRequest(BaseModel):
    upload_id: str
    storage_key: str
    filename: str
    size: int
    content_type: str | None = None
    parts: list[MultipartCompletedPart]


class MultipartAbortRequest(BaseModel):
    upload_id: str
    storage_key: str


@router.post("/upload", response_model=Response[List[UploadedFileInfo]])
async def upload_files(
    session_id: str,
    files: List[UploadFile] = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Upload user attachments under the session-scoped storage prefix."""
    session_uuid = await _verify_session_ownership(
        db,
        session_id=session_id,
        user_id=current_user.id,
    )
    s3 = get_s3_client()
    prefix = _get_prefix(str(current_user.id), session_id)
    results: List[UploadedFileInfo] = []

    for file in files:
        # Normalize filenames and reject traversal-style inputs.
        raw_name = file.filename or ""
        safe_name = os.path.basename(raw_name).strip()
        if not safe_name or not _is_safe_path(safe_name):
            logger.warning(f"Rejected upload: unsafe filename {raw_name!r}")
            continue

        ext = os.path.splitext(safe_name)[1].lower()
        if ext not in ALLOWED_EXTENSIONS:
            logger.warning(f"Rejected upload: {safe_name} (extension {ext} not allowed)")
            continue

        content = await file.read()
        if len(content) > MAX_UPLOAD_SIZE:
            logger.warning(f"Rejected upload: {safe_name} ({len(content)} bytes > {MAX_UPLOAD_SIZE})")
            continue

        # Store uploads under a dedicated subdirectory so they remain distinct
        # from agent-produced artifacts in the same session prefix.
        checksum = hashlib.sha256(content).hexdigest()
        # Content-address the immutable upload object. Reusing a display name
        # with different bytes must not mutate evidence already referenced by
        # an interrupted review card.
        relative_upload_key = f"uploads/{checksum}/{safe_name}"
        upload_key = (
            _safe_join(prefix, relative_upload_key)
            if prefix
            else relative_upload_key
        )
        content_type = file.content_type or guess_type(safe_name)[0] or "application/octet-stream"
        try:
            from io import BytesIO

            s3.upload_fileobj(
                BytesIO(content),
                BUCKET_NAME,
                upload_key,
                ExtraArgs={"ContentType": content_type},
            )
        except Exception as e:
            logger.error(f"Failed to upload {safe_name}: {e}")
            continue

        artifact = await upsert_session_artifact(
            db,
            session_id=session_uuid,
            storage_key=upload_key,
            file_name=safe_name,
            content_type=content_type,
            size_bytes=len(content),
            checksum=checksum,
            source_tool="user_upload",
        )
        results.append(UploadedFileInfo(
            name=safe_name,
            path=relative_upload_key,
            key=relative_upload_key,
            storage_key=relative_upload_key,
            size=len(content),
            content_type=content_type,
            artifact_id=artifact.id,
            sha256=f"sha256:{checksum}",
        ))
        logger.info(f"Uploaded {safe_name} ({len(content)} bytes) → MinIO:{upload_key}")

    await db.commit()
    return success(results)


@router.post("/multipart/init", response_model=Response[MultipartInitResponse])
async def init_multipart_upload(
    payload: MultipartInitRequest,
    session_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Create an object-storage multipart upload scoped to one session."""
    await _verify_session_ownership(
        db,
        session_id=session_id,
        user_id=current_user.id,
    )
    safe_name = _normalize_upload_name(payload.filename)
    _validate_upload_size(payload.size)

    prefix = _get_prefix(str(current_user.id), session_id)
    # Multipart objects cannot be content-addressed before their parts arrive,
    # so allocate an immutable per-upload key instead of overwriting a prior
    # object with the same display name.
    relative_key = f"uploads/{uuid4().hex}/{safe_name}"
    storage_key = _safe_join(prefix, relative_key)
    content_type = payload.content_type or guess_type(safe_name)[0] or "application/octet-stream"
    part_count = math.ceil(payload.size / MULTIPART_PART_SIZE)
    if part_count > 10_000:
        raise HTTPException(status_code=413, detail="File requires too many parts")

    s3 = get_s3_client()
    response = s3.create_multipart_upload(
        Bucket=BUCKET_NAME,
        Key=storage_key,
        ContentType=content_type,
    )
    upload_id = response.get("UploadId")
    if not upload_id:
        raise HTTPException(status_code=500, detail="Failed to initialize upload")

    return success(
        MultipartInitResponse(
            upload_id=upload_id,
            key=relative_key,
            storage_key=relative_key,
            part_size=MULTIPART_PART_SIZE,
            part_count=part_count,
            expires_in=MULTIPART_URL_EXPIRES_SECONDS,
        )
    )


@router.post("/multipart/part-url", response_model=Response[MultipartPartUrlResponse])
async def get_multipart_part_url(
    payload: MultipartPartUrlRequest,
    session_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Generate a presigned PUT URL for one multipart upload part."""
    await _verify_session_ownership(
        db,
        session_id=session_id,
        user_id=current_user.id,
    )
    if payload.part_number < 1 or payload.part_number > 10_000:
        raise HTTPException(status_code=400, detail="Invalid part number")

    prefix = _get_prefix(str(current_user.id), session_id)
    storage_key = _ensure_storage_key_in_session(prefix, payload.storage_key)
    s3 = get_s3_presign_client()
    url = s3.generate_presigned_url(
        "upload_part",
        Params={
            "Bucket": BUCKET_NAME,
            "Key": storage_key,
            "UploadId": payload.upload_id,
            "PartNumber": payload.part_number,
        },
        ExpiresIn=MULTIPART_URL_EXPIRES_SECONDS,
        HttpMethod="PUT",
    )
    return success(
        MultipartPartUrlResponse(
            url=url,
            part_number=payload.part_number,
            expires_in=MULTIPART_URL_EXPIRES_SECONDS,
        )
    )


@router.post("/multipart/complete", response_model=Response[UploadedFileInfo])
async def complete_multipart_upload(
    payload: MultipartCompleteRequest,
    session_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Complete a multipart upload and register it as a session artifact."""
    session_uuid = await _verify_session_ownership(
        db,
        session_id=session_id,
        user_id=current_user.id,
    )
    safe_name = _normalize_upload_name(payload.filename)
    _validate_upload_size(payload.size)
    if not payload.parts:
        raise HTTPException(
            status_code=400,
            detail="No uploaded file parts were provided",
        )

    prefix = _get_prefix(str(current_user.id), session_id)
    storage_key = _ensure_storage_key_in_session(prefix, payload.storage_key)
    expected_suffix = f"/{safe_name}"
    relative_storage_key = storage_key[len(prefix) :]
    if (
        not re.fullmatch(
            rf"uploads/[0-9a-f]{{32}}/{re.escape(safe_name)}",
            relative_storage_key,
        )
        or not storage_key.endswith(expected_suffix)
    ):
        raise HTTPException(status_code=400, detail="Upload key does not match filename")

    completed_parts = [
        {"PartNumber": part.part_number, "ETag": part.etag}
        for part in sorted(payload.parts, key=lambda item: item.part_number)
    ]
    s3 = get_s3_client()
    s3.complete_multipart_upload(
        Bucket=BUCKET_NAME,
        Key=storage_key,
        UploadId=payload.upload_id,
        MultipartUpload={"Parts": completed_parts},
    )

    content_type = payload.content_type or guess_type(safe_name)[0] or "application/octet-stream"
    try:
        hashed = await asyncio.to_thread(
            attach_object_sha256,
            [
                R2ObjectMeta(
                    key=storage_key,
                    size_bytes=payload.size,
                    content_type=content_type,
                )
            ],
            client=s3,
        )
        verified_sha256 = hashed[0].sha256
        verified_size = hashed[0].size_bytes
    except Exception as exc:
        logger.error(f"Failed to derive multipart upload SHA-256: {exc}")
        await _delete_unregistered_upload(s3, storage_key)
        raise HTTPException(
            status_code=502,
            detail="Unable to verify uploaded file checksum",
        ) from exc
    if not verified_sha256:
        await _delete_unregistered_upload(s3, storage_key)
        raise HTTPException(
            status_code=502,
            detail="Unable to verify uploaded file checksum",
        )
    if verified_size != payload.size:
        cleanup_succeeded = await _delete_unregistered_upload(s3, storage_key)
        logger.warning(
            "Rejected multipart upload with declared/actual size mismatch "
            f"(cleanup_succeeded={cleanup_succeeded})"
        )
        raise HTTPException(
            status_code=409,
            detail="Uploaded file size does not match the declared size",
        )
    checksum = verified_sha256.removeprefix("sha256:")
    try:
        artifact = await upsert_session_artifact(
            db,
            session_id=session_uuid,
            storage_key=storage_key,
            file_name=safe_name,
            content_type=content_type,
            size_bytes=verified_size,
            checksum=checksum,
            source_tool="user_upload",
        )
        await db.commit()
    except Exception:
        rollback = getattr(db, "rollback", None)
        if callable(rollback):
            try:
                await rollback()
            except Exception:
                pass
        await _delete_unregistered_upload(s3, storage_key)
        raise

    return success(
        UploadedFileInfo(
            name=safe_name,
            path=relative_storage_key,
            key=relative_storage_key,
            storage_key=relative_storage_key,
            size=verified_size,
            content_type=content_type,
            artifact_id=artifact.id,
            sha256=verified_sha256,
        )
    )


@router.post("/multipart/abort", response_model=Response[dict])
async def abort_multipart_upload(
    payload: MultipartAbortRequest,
    session_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Abort an unfinished multipart upload scoped to one session."""
    await _verify_session_ownership(
        db,
        session_id=session_id,
        user_id=current_user.id,
    )
    prefix = _get_prefix(str(current_user.id), session_id)
    storage_key = _ensure_storage_key_in_session(prefix, payload.storage_key)
    s3 = get_s3_client()
    s3.abort_multipart_upload(
        Bucket=BUCKET_NAME,
        Key=storage_key,
        UploadId=payload.upload_id,
    )
    return success({"aborted": True})
