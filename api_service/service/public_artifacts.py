"""Object-storage helpers for browser-safe artifact projections."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from infra.config import settings
from infra.r2_client import compute_storage_prefix
from infra.public_artifact import (
    PublicArtifactProjection,
    PublicArtifactProjectionError,
    is_user_supplied_artifact,
    normalize_sha256,
    project_public_artifact_bytes,
    sha256_bytes,
)


MAX_PUBLIC_OBJECT_BYTES = 128 * 1024 * 1024


class PublicArtifactUnavailable(RuntimeError):
    """An object could not be safely materialized for a public response."""


@dataclass(frozen=True)
class PublicObject:
    """Public bytes and metadata for one object-storage key."""

    projection: PublicArtifactProjection
    canonical_size_bytes: int | None
    canonical_checksum: str | None = None


@dataclass(frozen=True)
class PublicArtifactMetadata:
    """Public byte metadata without materializing an object response body."""

    size_bytes: int | None
    checksum: str | None


@dataclass(frozen=True)
class UserUploadBinding:
    """Validated immutable provenance for one browser-uploaded object."""

    storage_key: str
    relative_key: str
    size_bytes: int
    checksum: str


_UPLOAD_CONTENT_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$", re.IGNORECASE)
_UPLOAD_NONCE_RE = re.compile(r"^[0-9a-f]{32}$", re.IGNORECASE)


def _safe_upload_filename(value: Any) -> str | None:
    raw = str(value or "")
    if (
        not raw
        or raw != raw.strip()
        or "\\" in raw
        or "\x00" in raw
        or any(ord(char) < 32 for char in raw)
    ):
        return None
    path = PurePosixPath(raw)
    if path.is_absolute() or path.name != raw or any(
        part in {"", ".", ".."} for part in path.parts
    ):
        return None
    return raw


def validate_session_storage_binding(
    *,
    user_id: Any,
    session_id: Any,
    storage_key: Any,
    relative_key: Any,
) -> str:
    """Return a safe relative key only when it exactly matches owner scope."""

    raw_storage_key = str(storage_key or "")
    raw_relative_key = str(relative_key or "")
    if (
        not raw_storage_key
        or raw_storage_key != raw_storage_key.strip()
        or not raw_relative_key
        or raw_relative_key != raw_relative_key.strip()
        or "\\" in raw_storage_key
        or "\\" in raw_relative_key
        or "\x00" in raw_storage_key
        or "\x00" in raw_relative_key
    ):
        raise PublicArtifactUnavailable("artifact storage scope is invalid")
    relative_path = PurePosixPath(raw_relative_key)
    if (
        relative_path.is_absolute()
        or relative_path.as_posix() != raw_relative_key
        or any(part in {"", ".", ".."} for part in relative_path.parts)
    ):
        raise PublicArtifactUnavailable("artifact storage scope is invalid")
    expected_prefix = compute_storage_prefix(
        str(user_id), str(session_id)
    ).strip("/") + "/"
    if raw_storage_key != expected_prefix + raw_relative_key:
        raise PublicArtifactUnavailable("artifact storage scope is invalid")
    return raw_relative_key


def validate_user_upload_binding(
    *,
    user_id: Any,
    session_id: Any,
    storage_key: Any,
    relative_key: Any,
    file_name: Any,
    size_bytes: Any,
    checksum: Any,
    source_tool: Any = "user_upload",
) -> UserUploadBinding:
    """Validate the complete server-side binding for a user upload.

    ``source_tool`` is provenance, not authorization.  A row marked
    ``user_upload`` is trusted only when its object key is exactly inside the
    current user's/session's prefix, its relative key is in the dedicated
    ``uploads/`` namespace, and its persisted byte metadata is well formed.
    Direct uploads use a SHA-256 content-addressed directory; multipart
    uploads use a 32-hex upload nonce.  Legacy two-segment upload keys remain
    readable for compatibility, but are still bound to the current prefix,
    filename, size, and checksum.
    """

    if str(source_tool or "").strip().lower() != "user_upload":
        raise PublicArtifactUnavailable("user upload provenance is invalid")

    raw_storage_key = str(storage_key or "")
    raw_relative_key = validate_session_storage_binding(
        user_id=user_id,
        session_id=session_id,
        storage_key=storage_key,
        relative_key=relative_key,
    )
    relative_path = PurePosixPath(raw_relative_key)
    if (
        relative_path.is_absolute()
        or relative_path.as_posix() != raw_relative_key
        or any(part in {"", ".", ".."} for part in relative_path.parts)
        or not raw_relative_key.startswith("uploads/")
    ):
        raise PublicArtifactUnavailable("user upload storage scope is invalid")

    parts = relative_path.parts
    upload_name: str | None = None
    token: str | None = None
    if len(parts) == 2:
        _, upload_name = parts
    elif len(parts) == 3 and parts[0] == "uploads":
        token, upload_name = parts[1], parts[2]
        if not (
            _UPLOAD_CONTENT_DIGEST_RE.fullmatch(token)
            or _UPLOAD_NONCE_RE.fullmatch(token)
        ):
            raise PublicArtifactUnavailable("user upload storage scope is invalid")
    else:
        raise PublicArtifactUnavailable("user upload storage scope is invalid")

    safe_name = _safe_upload_filename(file_name)
    if safe_name is None or upload_name != safe_name:
        raise PublicArtifactUnavailable("user upload filename binding is invalid")

    if isinstance(size_bytes, bool) or not isinstance(size_bytes, int) or size_bytes < 0:
        raise PublicArtifactUnavailable("user upload size is invalid")
    canonical_checksum = normalize_sha256(checksum)
    if canonical_checksum is None:
        raise PublicArtifactUnavailable("user upload checksum is invalid")
    if token is not None and _UPLOAD_CONTENT_DIGEST_RE.fullmatch(token):
        if canonical_checksum != "sha256:" + token.lower():
            raise PublicArtifactUnavailable(
                "user upload checksum does not match its content-addressed key"
            )

    return UserUploadBinding(
        storage_key=raw_storage_key,
        relative_key=raw_relative_key,
        size_bytes=size_bytes,
        checksum=canonical_checksum,
    )


def _declared_sha256(
    value: str | None,
    *,
    required: bool,
) -> str | None:
    """Validate one canonical checksum declaration before any object read."""

    if value is None:
        if required:
            raise PublicArtifactUnavailable("canonical artifact checksum is required")
        return None
    raw = str(value).strip()
    if not raw:
        raise PublicArtifactUnavailable("canonical artifact checksum is invalid")
    normalized = normalize_sha256(raw)
    if normalized is None:
        raise PublicArtifactUnavailable("canonical artifact checksum is invalid")
    return normalized


def _read_body_bytes(body: Any, *, limit: int = MAX_PUBLIC_OBJECT_BYTES) -> bytes:
    """Read an S3-compatible response body with a bounded memory envelope."""

    chunks: list[bytes] = []
    total = 0
    iter_chunks = getattr(body, "iter_chunks", None)
    if callable(iter_chunks):
        try:
            iterator = iter_chunks(chunk_size=1024 * 1024)
        except TypeError:
            iterator = iter_chunks()
        for chunk in iterator:
            if not chunk:
                continue
            value = bytes(chunk)
            total += len(value)
            if total > limit:
                raise PublicArtifactUnavailable("public artifact exceeds size limit")
            chunks.append(value)
    else:
        read = getattr(body, "read", None)
        if not callable(read):
            raise PublicArtifactUnavailable("object-storage body is not readable")
        while True:
            chunk = read(1024 * 1024)
            if not chunk:
                break
            value = bytes(chunk)
            total += len(value)
            if total > limit:
                raise PublicArtifactUnavailable("public artifact exceeds size limit")
            chunks.append(value)
    return b"".join(chunks)


def read_object_bytes(
    client: Any,
    *,
    key: str,
    bucket: str | None = None,
    limit: int = MAX_PUBLIC_OBJECT_BYTES,
) -> bytes:
    """Read and close one object-storage response body."""

    response = client.get_object(
        Bucket=bucket or settings.R2_GLOBAL_BUCKET,
        Key=key,
    )
    body = response["Body"]
    try:
        return _read_body_bytes(body, limit=limit)
    finally:
        close = getattr(body, "close", None)
        if callable(close):
            close()


def project_object(
    client: Any,
    *,
    key: str,
    file_name: str,
    content_type: str | None = None,
    source_tool: str | None = None,
    relative_key: str | None = None,
    canonical_size_bytes: int | None = None,
    canonical_checksum: str | None = None,
    private_storage_prefix: str | None = None,
    bucket: str | None = None,
    require_canonical_checksum: bool = False,
    user_id: Any | None = None,
    session_id: Any | None = None,
) -> PublicObject:
    """Fetch one canonical object and derive its public representation.

    ``require_canonical_checksum`` is enabled by artifact-backed routes.  A
    persisted artifact is a hash-bound lineage record, so exposing it without
    a valid declared SHA-256 would make the public download unverifiable.  The
    Files listing may explicitly leave this disabled for legacy objects that
    have no Artifact row; those objects are still checked when a checksum is
    present, and malformed checksum declarations always fail closed.
    """

    try:
        user_supplied = is_user_supplied_artifact(
            source_tool=source_tool,
            relative_key=relative_key,
        )
        if user_id is not None and session_id is not None:
            validate_session_storage_binding(
                user_id=user_id,
                session_id=session_id,
                storage_key=key,
                relative_key=relative_key,
            )
        expected_checksum = _declared_sha256(
            canonical_checksum,
            required=require_canonical_checksum or user_supplied,
        )
        if user_supplied:
            if user_id is None or session_id is None:
                raise PublicArtifactUnavailable(
                    "user upload owner binding is required"
                )
            binding = validate_user_upload_binding(
                user_id=user_id,
                session_id=session_id,
                storage_key=key,
                relative_key=relative_key,
                file_name=file_name,
                size_bytes=canonical_size_bytes,
                checksum=canonical_checksum,
                source_tool=source_tool,
            )
            canonical_size_bytes = binding.size_bytes
            expected_checksum = binding.checksum
        canonical = read_object_bytes(client, key=key, bucket=bucket)
        if (
            canonical_size_bytes is not None
            and int(canonical_size_bytes) != len(canonical)
        ):
            raise PublicArtifactUnavailable("canonical artifact size mismatch")
        if expected_checksum and sha256_bytes(canonical) != expected_checksum:
            raise PublicArtifactUnavailable("canonical artifact checksum mismatch")
        projection = project_public_artifact_bytes(
            canonical,
            file_name=file_name,
            content_type=content_type,
            source_tool=source_tool,
            relative_key=relative_key,
            private_storage_prefix=private_storage_prefix,
        )
    except PublicArtifactProjectionError as exc:
        raise PublicArtifactUnavailable(str(exc)) from exc
    except PublicArtifactUnavailable:
        raise
    except Exception as exc:
        raise PublicArtifactUnavailable("object could not be read") from exc
    return PublicObject(
        projection=projection,
        canonical_size_bytes=canonical_size_bytes,
        canonical_checksum=canonical_checksum,
    )


def public_object_metadata(
    client: Any,
    *,
    key: str,
    file_name: str,
    content_type: str | None = None,
    source_tool: str | None = None,
    relative_key: str | None = None,
    canonical_size_bytes: int | None = None,
    canonical_checksum: str | None = None,
    private_storage_prefix: str | None = None,
    bucket: str | None = None,
    require_canonical_checksum: bool = False,
    user_id: Any | None = None,
    session_id: Any | None = None,
) -> PublicArtifactMetadata:
    """Return metadata derived from the exact publicly downloadable bytes.

    Artifact-backed metadata never trusts database fields alone.  This is
    deliberately true for user uploads too: the upload bytes remain unchanged,
    but their current size and SHA-256 are verified before the browser sees a
    public checksum.
    """

    if is_user_supplied_artifact(
        source_tool=source_tool,
        relative_key=relative_key,
    ):
        if user_id is not None or session_id is not None:
            if user_id is None or session_id is None:
                raise PublicArtifactUnavailable("artifact owner binding is incomplete")
            binding = validate_user_upload_binding(
                user_id=user_id,
                session_id=session_id,
                storage_key=key,
                relative_key=relative_key,
                file_name=file_name,
                size_bytes=canonical_size_bytes,
                checksum=canonical_checksum,
                source_tool=source_tool,
            )
            return PublicArtifactMetadata(
                size_bytes=binding.size_bytes,
                checksum=binding.checksum,
            )
        # Low-level callers that do not have an owner context retain the
        # compatibility metadata-only behavior; externally reachable routes
        # always pass user_id/session_id and therefore take the strict branch.
        expected_checksum = _declared_sha256(
            canonical_checksum,
            required=require_canonical_checksum,
        )
        size_bytes: int | None = None
        if canonical_size_bytes is not None:
            if isinstance(canonical_size_bytes, bool):
                raise PublicArtifactUnavailable("canonical artifact size is invalid")
            try:
                size_bytes = int(canonical_size_bytes)
            except (TypeError, ValueError) as exc:
                raise PublicArtifactUnavailable(
                    "canonical artifact size is invalid"
                ) from exc
            if size_bytes < 0:
                raise PublicArtifactUnavailable("canonical artifact size is invalid")
        return PublicArtifactMetadata(size_bytes=size_bytes, checksum=expected_checksum)

    public = project_object(
        client,
        key=key,
        file_name=file_name,
        content_type=content_type,
        source_tool=source_tool,
        relative_key=relative_key,
        canonical_size_bytes=canonical_size_bytes,
        canonical_checksum=canonical_checksum,
        private_storage_prefix=private_storage_prefix,
        bucket=bucket,
        require_canonical_checksum=require_canonical_checksum,
        user_id=user_id,
        session_id=session_id,
    )
    return PublicArtifactMetadata(
        size_bytes=public.projection.size_bytes,
        checksum=public.projection.checksum,
    )


def project_bytes(
    content: bytes,
    *,
    file_name: str,
    content_type: str | None = None,
    source_tool: str | None = None,
    relative_key: str | None = None,
    private_storage_prefix: str | None = None,
) -> PublicArtifactProjection:
    """Small route/test convenience wrapper around the pure projector."""

    try:
        return project_public_artifact_bytes(
            content,
            file_name=file_name,
            content_type=content_type,
            source_tool=source_tool,
            relative_key=relative_key,
            private_storage_prefix=private_storage_prefix,
        )
    except PublicArtifactProjectionError as exc:
        raise PublicArtifactUnavailable(str(exc)) from exc


__all__ = [
    "MAX_PUBLIC_OBJECT_BYTES",
    "PublicArtifactMetadata",
    "PublicArtifactUnavailable",
    "PublicObject",
    "UserUploadBinding",
    "PublicArtifactProjectionError",
    "project_bytes",
    "project_object",
    "public_object_metadata",
    "read_object_bytes",
    "validate_session_storage_binding",
    "validate_user_upload_binding",
]
