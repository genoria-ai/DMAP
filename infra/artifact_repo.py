"""Artifact persistence and query helpers shared by API and worker."""

from __future__ import annotations

import asyncio
import hashlib
import re
from dataclasses import dataclass
from datetime import datetime
from mimetypes import guess_type
from pathlib import PurePosixPath
from typing import Iterable, Optional
from uuid import UUID

from loguru import logger
from sqlalchemy import select, func, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from contracts.enums import ArtifactVisibility
from infra.config import settings
from infra.r2_client import compute_storage_prefix, get_r2_client
from models.artifact import Artifact
from models.session import Session


@dataclass(frozen=True)
class R2ObjectMeta:
    """Lightweight metadata snapshot for one object-storage file."""

    key: str
    size_bytes: int
    etag: Optional[str] = None
    last_modified: Optional[datetime] = None
    content_type: Optional[str] = None
    sha256: Optional[str] = None
    artifact_role: Optional[str] = None
    artifact_stage: Optional[str] = None
    validation_status: Optional[str] = None


@dataclass(frozen=True)
class ArtifactMetadataBinding:
    """Trusted semantic metadata for one session-relative run artifact.

    Object storage itself knows only keys and bytes.  Runtime review evidence
    additionally knows the artifact role and producing stage.  Keeping that
    binding explicit prevents API consumers from having to infer semantics
    from a filename.
    """

    key: str
    checksum: str
    artifact_role: str
    artifact_stage: Optional[str] = None
    size_bytes: Optional[int] = None
    validation_status: Optional[str] = None
    source_tool: Optional[str] = None


@dataclass(frozen=True)
class ArtifactRef:
    """Normalized artifact reference returned to routes or event payloads."""

    id: str
    file_name: str
    key: str
    storage_key: str
    size_bytes: Optional[int]
    content_type: Optional[str]


_SCHEMA_COMPAT_READY = False
_SCHEMA_COMPAT_LOCK = asyncio.Lock()
_SHA256_RE = re.compile(r"^(?:sha256:)?[0-9a-f]{64}$", re.IGNORECASE)
_ARTIFACT_ROLE_RE = re.compile(r"^[a-z][a-z0-9_]{0,127}$")
_ARTIFACT_STAGE_RE = re.compile(r"^[a-z][a-z0-9_.:-]{0,255}$")
_UPLOAD_SHA256_KEY_RE = re.compile(
    r"(?:^|/)uploads/(?P<digest>[0-9a-f]{64})(?:/|$)",
    re.IGNORECASE,
)
_UPLOAD_NONCE_RE = re.compile(r"^[0-9a-f]{32}$", re.IGNORECASE)


def _canonical_sha256(value: str | None) -> str | None:
    """Normalize a SHA-256 reference without accepting another hash type."""

    checksum = str(value or "").strip().lower()
    if re.fullmatch(r"[0-9a-f]{64}", checksum):
        checksum = "sha256:" + checksum
    return checksum if _SHA256_RE.fullmatch(checksum) else None


def _validate_user_upload_binding(
    *,
    session_id: UUID,
    storage_key: str,
    file_name: str,
    size_bytes: int | None,
    checksum: str | None,
) -> tuple[int, str]:
    """Validate the immutable byte binding required for user provenance."""

    if (
        isinstance(size_bytes, bool)
        or not isinstance(size_bytes, int)
        or size_bytes < 0
    ):
        raise ValueError("user upload provenance requires a non-negative byte size")
    canonical_checksum = _canonical_sha256(checksum)
    if canonical_checksum is None:
        raise ValueError("user upload provenance requires a SHA-256 checksum")

    raw_key = str(storage_key or "")
    raw_name = str(file_name or "")
    path = PurePosixPath(raw_key)
    name_path = PurePosixPath(raw_name)
    if (
        not raw_key
        or raw_key != raw_key.strip()
        or "\\" in raw_key
        or "\x00" in raw_key
        or path.is_absolute()
        or path.as_posix() != raw_key
        or any(part in {"", ".", ".."} for part in path.parts)
        or not raw_name
        or raw_name != raw_name.strip()
        or "\\" in raw_name
        or "\x00" in raw_name
        or name_path.is_absolute()
        or name_path.name != raw_name
        or len(path.parts) != 5
        or path.parts[1] != str(session_id)
        or path.parts[2] != "uploads"
        or path.parts[4] != raw_name
    ):
        raise ValueError(
            "user upload provenance requires a session-scoped uploads key"
        )
    try:
        UUID(path.parts[0])
    except ValueError as exc:
        raise ValueError(
            "user upload provenance requires a user-scoped uploads key"
        ) from exc

    token = path.parts[3]
    digest_match = re.fullmatch(r"[0-9a-f]{64}", token, re.IGNORECASE)
    if digest_match is None and _UPLOAD_NONCE_RE.fullmatch(token) is None:
        raise ValueError(
            "user upload provenance requires a content digest or upload nonce"
        )
    if digest_match is not None and canonical_checksum != "sha256:" + token.lower():
        raise ValueError("user upload checksum does not match its content-addressed key")
    return size_bytes, canonical_checksum


def _is_artifact_schema_mismatch_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    if (
        "no unique or exclusion constraint matching the on conflict specification"
        in msg
    ):
        return True
    if "uq_t_artifact_run_storage_key" in msg:
        return True
    if "t_artifact" not in msg:
        return False
    return any(
        column in msg
        for column in (
            "checksum",
            "source_tool",
            "artifact_role",
            "artifact_stage",
            "validation_status",
        )
    )


def _is_postgres_session(db: AsyncSession) -> bool:
    bind = db.get_bind()
    return bool(bind and bind.dialect.name == "postgresql")


async def _ensure_artifact_schema_compat(db: AsyncSession) -> None:
    """Apply runtime compatibility fixes where the latest Alembic migration is pending."""
    global _SCHEMA_COMPAT_READY
    if _SCHEMA_COMPAT_READY:
        return
    if not _is_postgres_session(db):
        return

    async with _SCHEMA_COMPAT_LOCK:
        if _SCHEMA_COMPAT_READY:
            return

        logger.warning(
            "Applying runtime schema compatibility patch for t_artifact. "
            "Please still run `alembic upgrade head`."
        )
        await db.execute(
            text("ALTER TABLE t_artifact ADD COLUMN IF NOT EXISTS checksum TEXT")
        )
        await db.execute(
            text("ALTER TABLE t_artifact ADD COLUMN IF NOT EXISTS source_tool TEXT")
        )
        await db.execute(
            text("ALTER TABLE t_artifact ADD COLUMN IF NOT EXISTS root_artifact_id UUID")
        )
        await db.execute(
            text("ALTER TABLE t_artifact ADD COLUMN IF NOT EXISTS parent_artifact_id UUID")
        )
        await db.execute(
            text("ALTER TABLE t_artifact ADD COLUMN IF NOT EXISTS revision INTEGER NOT NULL DEFAULT 1")
        )
        await db.execute(
            text("ALTER TABLE t_artifact ADD COLUMN IF NOT EXISTS is_current BOOLEAN NOT NULL DEFAULT true")
        )
        await db.execute(
            text("ALTER TABLE t_artifact ADD COLUMN IF NOT EXISTS editable BOOLEAN NOT NULL DEFAULT true")
        )
        await db.execute(
            text("ALTER TABLE t_artifact ADD COLUMN IF NOT EXISTS artifact_role TEXT")
        )
        await db.execute(
            text("ALTER TABLE t_artifact ADD COLUMN IF NOT EXISTS artifact_stage TEXT")
        )
        await db.execute(
            text("ALTER TABLE t_artifact ADD COLUMN IF NOT EXISTS validation_status TEXT")
        )
        await db.execute(
            text("ALTER TABLE t_artifact ADD COLUMN IF NOT EXISTS validation_findings TEXT")
        )
        await db.execute(
            text("UPDATE t_artifact SET root_artifact_id = id WHERE root_artifact_id IS NULL")
        )
        await db.execute(
            text(
                """
                DELETE FROM t_artifact AS t
                USING (
                    SELECT ctid
                    FROM (
                        SELECT
                            ctid,
                            ROW_NUMBER() OVER (
                                PARTITION BY run_id, storage_key
                                ORDER BY updated_at DESC NULLS LAST, created_at DESC NULLS LAST
                            ) AS rn
                        FROM t_artifact
                        WHERE run_id IS NOT NULL
                    ) ranked
                    WHERE ranked.rn > 1
                ) dup
                WHERE t.ctid = dup.ctid
                """
            )
        )
        await db.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_t_artifact_session_run "
                "ON t_artifact (session_id, run_id)"
            )
        )
        await db.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ux_t_artifact_run_storage_key "
                "ON t_artifact (run_id, storage_key)"
            )
        )
        await db.commit()
        _SCHEMA_COMPAT_READY = True


def _session_prefix(user_id: str, session_id: str) -> str:
    return compute_storage_prefix(user_id, session_id).rstrip("/") + "/"


def strip_session_prefix(storage_key: str, user_id: str, session_id: str) -> str:
    """Convert an absolute storage key to a session-relative `/files` route path."""
    prefix = _session_prefix(user_id, session_id)
    if storage_key.startswith(prefix):
        return storage_key[len(prefix) :]
    return storage_key.lstrip("/")


def list_session_objects(user_id: str, session_id: str) -> dict[str, R2ObjectMeta]:
    """List all object-storage files under a user/session prefix."""
    client = get_r2_client()
    bucket = settings.R2_GLOBAL_BUCKET
    prefix = _session_prefix(user_id, session_id)

    paginator = client.get_paginator("list_objects_v2")
    objects: dict[str, R2ObjectMeta] = {}

    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for item in page.get("Contents", []):
            key = item.get("Key")
            if not key:
                continue
            # Ignore empty directory-placeholder objects in storage.
            if key.endswith("/") and int(item.get("Size", 0) or 0) == 0:
                continue

            etag = item.get("ETag")
            if isinstance(etag, str):
                etag = etag.strip('"')

            content_type = guess_type(key)[0]
            objects[key] = R2ObjectMeta(
                key=key,
                size_bytes=int(item.get("Size", 0) or 0),
                etag=etag,
                last_modified=item.get("LastModified"),
                content_type=content_type,
            )

    return objects


def diff_objects(
    before: dict[str, R2ObjectMeta],
    after: dict[str, R2ObjectMeta],
) -> list[R2ObjectMeta]:
    """Return objects added or modified relative to the baseline."""
    changed: list[R2ObjectMeta] = []
    for key, current in after.items():
        prev = before.get(key)
        if prev is None:
            changed.append(current)
            continue
        if prev.size_bytes != current.size_bytes or prev.etag != current.etag:
            changed.append(current)
    return changed


def _sha256_stream(body: object) -> tuple[str, int]:
    """Hash one object-storage response body and count trusted bytes."""

    digest = hashlib.sha256()
    total = 0
    iter_chunks = getattr(body, "iter_chunks", None)
    if callable(iter_chunks):
        try:
            chunks = iter_chunks(chunk_size=1024 * 1024)
        except TypeError:
            chunks = iter_chunks()
        for chunk in chunks:
            if chunk:
                value = bytes(chunk)
                digest.update(value)
                total += len(value)
    else:
        read = getattr(body, "read", None)
        if not callable(read):
            raise TypeError("object-storage response body is not readable")
        while True:
            chunk = read(1024 * 1024)
            if not chunk:
                break
            value = bytes(chunk)
            digest.update(value)
            total += len(value)
    return f"sha256:{digest.hexdigest()}", total


def attach_object_sha256(
    objects: Iterable[R2ObjectMeta],
    *,
    client: object | None = None,
) -> list[R2ObjectMeta]:
    """Return object metadata carrying a byte-derived SHA-256 checksum.

    S3-compatible ETags are transport/version identifiers, not a portable
    checksum contract: single-part uploads commonly expose MD5 while multipart
    uploads use a composite value.  Artifact metadata is browser-visible and
    must therefore be derived from the downloaded bytes instead of re-labelling
    an ETag as SHA-256.
    """

    client = client or get_r2_client()
    bucket = settings.R2_GLOBAL_BUCKET
    resolved: list[R2ObjectMeta] = []
    for obj in objects:
        if obj.sha256 and _SHA256_RE.fullmatch(obj.sha256.strip()):
            resolved.append(obj)
            continue

        response = client.get_object(Bucket=bucket, Key=obj.key)
        body = response["Body"]
        try:
            checksum, actual_size = _sha256_stream(body)
        finally:
            close = getattr(body, "close", None)
            if callable(close):
                close()
        resolved.append(
            R2ObjectMeta(
                key=obj.key,
                size_bytes=actual_size,
                etag=obj.etag,
                sha256=checksum,
                last_modified=obj.last_modified,
                content_type=obj.content_type,
                artifact_role=obj.artifact_role,
                artifact_stage=obj.artifact_stage,
                validation_status=obj.validation_status,
            )
        )
    return resolved


async def upsert_artifacts_for_run(
    db: AsyncSession,
    *,
    session_id: UUID,
    run_id: UUID,
    objects: Iterable[R2ObjectMeta],
    source_tool: str | None = None,
) -> int:
    """Upsert artifacts for a `Run` by the `(run_id, storage_key)` unique key."""
    rows = []
    for obj in objects:
        rows.append(
            {
                "session_id": session_id,
                "run_id": run_id,
                "storage_key": obj.key,
                "file_name": PurePosixPath(obj.key).name,
                "content_type": obj.content_type,
                "size_bytes": obj.size_bytes,
                "visibility": ArtifactVisibility.PRIVATE.value,
                "checksum": obj.sha256,
                "source_tool": source_tool,
                "artifact_role": obj.artifact_role,
                "artifact_stage": obj.artifact_stage,
                "validation_status": obj.validation_status,
                "revision": 1,
                "is_current": True,
                "editable": True,
                "is_deleted": False,
                "deleted_at": None,
            }
        )

    if not rows:
        return 0

    for attempt in range(2):
        try:
            stmt = insert(Artifact).values(rows)
            stmt = stmt.on_conflict_do_update(
                index_elements=["run_id", "storage_key"],
                set_={
                    "file_name": stmt.excluded.file_name,
                    "content_type": stmt.excluded.content_type,
                    "size_bytes": stmt.excluded.size_bytes,
                    "checksum": func.coalesce(
                        stmt.excluded.checksum,
                        Artifact.checksum,
                    ),
                    "source_tool": func.coalesce(
                        stmt.excluded.source_tool,
                        Artifact.source_tool,
                    ),
                    # A generic workspace scan has no semantic role. Preserve
                    # an existing typed binding when a later scan supplies
                    # only transport metadata.
                    "artifact_role": func.coalesce(
                        stmt.excluded.artifact_role,
                        Artifact.artifact_role,
                    ),
                    "artifact_stage": func.coalesce(
                        stmt.excluded.artifact_stage,
                        Artifact.artifact_stage,
                    ),
                    "validation_status": func.coalesce(
                        stmt.excluded.validation_status,
                        Artifact.validation_status,
                    ),
                    "is_current": True,
                    "editable": stmt.excluded.editable,
                    "is_deleted": False,
                    "deleted_at": None,
                    "updated_at": func.now(),
                },
            )
            await db.execute(stmt)
            return len(rows)
        except SQLAlchemyError as exc:
            if attempt == 0 and _is_artifact_schema_mismatch_error(exc):
                await _ensure_artifact_schema_compat(db)
                continue
            raise


def _normalized_binding_checksum(value: str) -> str:
    checksum = str(value or "").strip().lower()
    if re.fullmatch(r"[0-9a-f]{64}", checksum):
        checksum = "sha256:" + checksum
    if _SHA256_RE.fullmatch(checksum) is None:
        raise ValueError("artifact metadata binding requires a SHA-256 checksum")
    return checksum


def _validated_binding_key(value: str) -> str:
    key = str(value or "").replace("\\", "/").strip()
    path = PurePosixPath(key)
    if (
        not key
        or key.startswith("/")
        or "\x00" in key
        or path.is_absolute()
        or any(part in {"", ".", ".."} for part in path.parts)
        or path.as_posix() != key
    ):
        raise ValueError(
            "artifact metadata binding requires a safe session-relative key"
        )
    return key


async def bind_run_artifact_metadata(
    db: AsyncSession,
    *,
    session_id: UUID,
    run_id: UUID,
    user_id: str,
    bindings: Iterable[ArtifactMetadataBinding],
) -> int:
    """Bind trusted semantic metadata to exact, persisted Run artifacts.

    The normal workspace synchronizer remains responsible for creating rows
    and hydrating byte-derived checksums.  This narrow second phase only adds
    role/stage metadata when path, checksum, and optional size match exactly;
    it never creates a role from a filename or silently overwrites a conflict.
    """

    normalized: dict[str, ArtifactMetadataBinding] = {}
    prefix = _session_prefix(str(user_id), str(session_id))
    for binding in bindings:
        if not isinstance(binding, ArtifactMetadataBinding):
            raise TypeError("artifact metadata bindings must be typed")
        key = _validated_binding_key(binding.key)
        role = str(binding.artifact_role or "").strip()
        stage = str(binding.artifact_stage or "").strip() or None
        validation_status = str(binding.validation_status or "").strip() or None
        if _ARTIFACT_ROLE_RE.fullmatch(role) is None:
            raise ValueError(f"invalid artifact role for {key}")
        if stage is not None and _ARTIFACT_STAGE_RE.fullmatch(stage) is None:
            raise ValueError(f"invalid artifact stage for {key}")
        if (
            binding.size_bytes is not None
            and (
                isinstance(binding.size_bytes, bool)
                or not isinstance(binding.size_bytes, int)
                or binding.size_bytes < 0
            )
        ):
            raise ValueError(f"invalid artifact size for {key}")
        canonical = ArtifactMetadataBinding(
            key=key,
            checksum=_normalized_binding_checksum(binding.checksum),
            artifact_role=role,
            artifact_stage=stage,
            size_bytes=binding.size_bytes,
            validation_status=validation_status,
            source_tool=str(binding.source_tool or "").strip() or None,
        )
        storage_key = prefix + key
        previous = normalized.get(storage_key)
        if previous is not None and previous != canonical:
            raise ValueError(f"conflicting artifact metadata bindings for {key}")
        normalized[storage_key] = canonical

    if not normalized:
        return 0

    stmt = select(Artifact).where(
        Artifact.session_id == session_id,
        Artifact.run_id == run_id,
        Artifact.storage_key.in_(list(normalized)),
        Artifact.is_deleted.is_(False),
        Artifact.is_current.is_(True),
    )
    rows = list((await db.execute(stmt)).scalars().all())
    by_key: dict[str, list[Artifact]] = {}
    for artifact in rows:
        by_key.setdefault(artifact.storage_key, []).append(artifact)

    for storage_key, binding in normalized.items():
        matches = by_key.get(storage_key, [])
        if len(matches) != 1:
            raise ValueError(
                "reviewed artifact metadata must match exactly one current Run row: "
                + binding.key
            )
        artifact = matches[0]
        persisted_checksum = _normalized_binding_checksum(artifact.checksum or "")
        if persisted_checksum != binding.checksum:
            raise ValueError(
                "reviewed artifact checksum differs from persisted bytes: "
                + binding.key
            )
        if binding.size_bytes is not None and artifact.size_bytes != binding.size_bytes:
            raise ValueError(
                "reviewed artifact size differs from persisted bytes: " + binding.key
            )
        if artifact.artifact_role not in (None, binding.artifact_role):
            raise ValueError(f"artifact role conflict for {binding.key}")
        if (
            binding.artifact_stage is not None
            and artifact.artifact_stage not in (None, binding.artifact_stage)
        ):
            raise ValueError(f"artifact stage conflict for {binding.key}")

        artifact.artifact_role = binding.artifact_role
        if binding.artifact_stage is not None:
            artifact.artifact_stage = binding.artifact_stage
        if binding.validation_status is not None:
            artifact.validation_status = binding.validation_status
        if binding.source_tool and artifact.source_tool in (None, "workspace_sync"):
            artifact.source_tool = binding.source_tool

    await db.flush()
    return len(normalized)


async def list_run_artifacts(
    db: AsyncSession,
    run_id: UUID,
    user_id: UUID | None = None,
) -> list[Artifact]:
    """Query artifacts for a Run, enforcing ownership when user_id is supplied.

    External routes must pass user_id; internal worker calls may omit it.
    """
    for attempt in range(2):
        try:
            stmt = select(Artifact)
            if user_id is not None:
                stmt = stmt.join(Session, Session.id == Artifact.session_id).where(
                    Artifact.run_id == run_id,
                    Artifact.is_deleted.is_(False),
                    Session.user_id == user_id,
                    Session.is_deleted.is_(False),
                )
            else:
                stmt = stmt.where(
                    Artifact.run_id == run_id,
                    Artifact.is_deleted.is_(False),
                )
            stmt = stmt.order_by(Artifact.created_at.asc(), Artifact.file_name.asc())
            result = await db.execute(stmt)
            return list(result.scalars().all())
        except SQLAlchemyError as exc:
            if attempt == 0 and _is_artifact_schema_mismatch_error(exc):
                await _ensure_artifact_schema_compat(db)
                continue
            raise
    return []


async def upsert_session_artifact(
    db: AsyncSession,
    *,
    session_id: UUID,
    storage_key: str,
    file_name: str,
    content_type: str | None = None,
    size_bytes: int | None = None,
    checksum: str | None = None,
    source_tool: str | None = None,
) -> Artifact:
    """Upsert a session-scoped artifact that is not tied to a specific run.

    User uploads arrive before the run exists, so `run_id` remains NULL. The DB
    has a run-scoped uniqueness constraint, therefore session uploads need an
    explicit lookup/update path to avoid duplicate rows on repeated uploads.
    """

    incoming_source = str(source_tool or "").strip() or None
    incoming_checksum = _canonical_sha256(checksum)
    if incoming_source == "user_upload":
        _validate_user_upload_binding(
            session_id=session_id,
            storage_key=storage_key,
            file_name=file_name,
            size_bytes=size_bytes,
            checksum=checksum,
        )

    for attempt in range(2):
        try:
            stmt = (
                select(Artifact)
                .where(
                    Artifact.session_id == session_id,
                    Artifact.run_id.is_(None),
                    Artifact.storage_key == storage_key,
                    Artifact.is_deleted.is_(False),
                )
                .limit(1)
            )
            result = await db.execute(stmt)
            artifact = result.scalars().first()

            if artifact is None:
                artifact = Artifact(
                    session_id=session_id,
                    run_id=None,
                    storage_key=storage_key,
                    file_name=file_name,
                    content_type=content_type,
                    size_bytes=size_bytes,
                    checksum=checksum,
                    source_tool=source_tool,
                    revision=1,
                    is_current=True,
                    editable=True,
                    visibility=ArtifactVisibility.PRIVATE.value,
                    is_deleted=False,
                    deleted_at=None,
                )
                db.add(artifact)
                await db.flush()
                if artifact.root_artifact_id is None:
                    artifact.root_artifact_id = artifact.id
            else:
                existing_source = str(artifact.source_tool or "").strip() or None
                if existing_source == "user_upload":
                    # ``uploads/`` objects are canonical user evidence.  A
                    # workspace scan or sandbox upload may observe the same
                    # bytes, but it must never replace those bytes or relabel
                    # their immutable metadata.  The object-write boundary
                    # independently blocks writes to this namespace; this DB
                    # check closes stale callers and persistence races.
                    existing_checksum = _canonical_sha256(artifact.checksum)
                    same_bytes = bool(
                        existing_checksum is not None
                        and incoming_checksum is not None
                        and existing_checksum == incoming_checksum
                        and artifact.size_bytes == size_bytes
                    )
                    if not same_bytes:
                        raise ValueError(
                            "immutable user upload bytes cannot be replaced"
                        )

                    # Idempotent registration may restore visibility flags,
                    # but provenance and byte-bound fields remain exactly the
                    # values established by the user-upload boundary.
                    artifact.is_current = True
                    artifact.editable = True
                    artifact.visibility = ArtifactVisibility.PRIVATE.value
                    artifact.is_deleted = False
                    artifact.deleted_at = None
                    await db.flush()
                    return artifact

                artifact.file_name = file_name
                if content_type is not None:
                    artifact.content_type = content_type
                if size_bytes is not None:
                    artifact.size_bytes = size_bytes
                if checksum is not None:
                    artifact.checksum = checksum
                if source_tool is not None and (
                    artifact.source_tool in (None, "workspace_sync")
                    or source_tool != "workspace_sync"
                ):
                    artifact.source_tool = source_tool
                artifact.is_current = True
                artifact.editable = True
                artifact.visibility = ArtifactVisibility.PRIVATE.value
                artifact.is_deleted = False
                artifact.deleted_at = None

            await db.flush()
            return artifact
        except SQLAlchemyError as exc:
            if attempt == 0 and _is_artifact_schema_mismatch_error(exc):
                await _ensure_artifact_schema_compat(db)
                continue
            raise

    raise RuntimeError("Failed to upsert session artifact")


async def list_session_artifacts_owned_by_user(
    db: AsyncSession,
    *,
    session_id: UUID,
    user_id: UUID,
    run_id: UUID | None = None,
) -> list[Artifact]:
    for attempt in range(2):
        try:
            stmt = (
                select(Artifact)
                .join(Session, Session.id == Artifact.session_id)
                .where(
                    Artifact.session_id == session_id,
                    Artifact.is_deleted.is_(False),
                    Artifact.is_current.is_(True),
                    Session.user_id == user_id,
                    Session.is_deleted.is_(False),
                )
                .order_by(Artifact.file_name.asc(), Artifact.revision.desc(), Artifact.created_at.desc())
            )
            if run_id is not None:
                stmt = stmt.where(Artifact.run_id == run_id)

            result = await db.execute(stmt)
            return _canonical_current_artifacts(result.scalars().all())
        except SQLAlchemyError as exc:
            if attempt == 0 and _is_artifact_schema_mismatch_error(exc):
                await _ensure_artifact_schema_compat(db)
                continue
            raise
    return []


def _canonical_artifact_rank(artifact: Artifact) -> tuple:
    """Rank duplicate metadata rows for one physical object-storage key.

    Run provenance remains persisted on every row.  The session-level browser
    projection, however, must expose one canonical current item per physical
    file.  Prefer typed/hash-bound producer records over generic workspace/run
    synchronization rows, then use deterministic revision/time tie breakers.
    """

    checksum = str(artifact.checksum or "").strip()
    source_tool = str(artifact.source_tool or "").strip()
    updated_at_value = artifact.updated_at or artifact.created_at
    updated_at = (
        updated_at_value.isoformat()
        if isinstance(updated_at_value, datetime)
        else str(updated_at_value or "")
    )
    created_at_value = artifact.created_at
    created_at = (
        created_at_value.isoformat()
        if isinstance(created_at_value, datetime)
        else str(created_at_value or "")
    )
    return (
        bool(artifact.artifact_role),
        bool(_SHA256_RE.fullmatch(checksum)),
        bool(source_tool and source_tool != "workspace_sync"),
        artifact.size_bytes is not None,
        bool(checksum),
        int(artifact.revision or 1),
        updated_at,
        created_at,
        str(artifact.id),
    )


def _canonical_current_artifacts(
    artifacts: Iterable[Artifact],
) -> list[Artifact]:
    """Project persisted provenance rows to current physical session files."""

    by_storage_key: dict[str, Artifact] = {}
    for artifact in artifacts:
        if not bool(artifact.is_current) or bool(artifact.is_deleted):
            continue
        current = by_storage_key.get(artifact.storage_key)
        if current is None or _canonical_artifact_rank(
            artifact
        ) > _canonical_artifact_rank(current):
            by_storage_key[artifact.storage_key] = artifact
    return sorted(
        by_storage_key.values(),
        key=lambda artifact: (
            artifact.file_name,
            -int(artifact.revision or 1),
            (
                artifact.created_at.isoformat()
                if isinstance(artifact.created_at, datetime)
                else str(artifact.created_at or "")
            ),
        ),
    )


async def get_artifact_owned_by_user(
    db: AsyncSession,
    *,
    artifact_id: UUID,
    user_id: UUID,
) -> Artifact | None:
    for attempt in range(2):
        try:
            stmt = (
                select(Artifact)
                .join(Session, Session.id == Artifact.session_id)
                .where(
                    Artifact.id == artifact_id,
                    Artifact.is_deleted.is_(False),
                    Session.user_id == user_id,
                    Session.is_deleted.is_(False),
                )
                .limit(1)
            )
            result = await db.execute(stmt)
            return result.scalars().first()
        except SQLAlchemyError as exc:
            if attempt == 0 and _is_artifact_schema_mismatch_error(exc):
                await _ensure_artifact_schema_compat(db)
                continue
            raise
    return None


def to_artifact_ref(
    artifact: Artifact,
    *,
    user_id: str,
    session_id: str,
) -> ArtifactRef:
    key = strip_session_prefix(artifact.storage_key, user_id=user_id, session_id=session_id)
    return ArtifactRef(
        id=str(artifact.id),
        file_name=artifact.file_name,
        key=key,
        # ``storage_key`` is retained as the field name for API compatibility,
        # but its public value is session-relative.  The full object-storage
        # key remains available only to server-side storage calls.
        storage_key=key,
        size_bytes=artifact.size_bytes,
        content_type=artifact.content_type,
    )
