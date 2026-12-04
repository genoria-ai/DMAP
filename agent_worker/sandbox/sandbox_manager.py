"""Database-backed lifecycle manager for session-level sandboxes.

The worker treats sandbox allocation as durable state. Session ownership and
last activity are stored in the database, so reuse and cleanup survive worker
restarts.
"""

from __future__ import annotations

import asyncio
import os
from typing import Optional, TypedDict
from uuid import UUID

from loguru import logger
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from datetime import datetime, timezone, timedelta

from infra.config import settings
from contracts.enums import RunStatus
from infra.database import async_session
from infra.r2_client import compute_storage_prefix
from models.sandbox_session import SandboxSession
from models.session import Session as SessionModel
from models.run import Run
from agent_worker.sandbox.base_manager import BaseSandboxManager
from agent_worker.sandbox.aio_sandbox_manager import (
    AIOSandboxManager,
    SANDBOX_MANAGED_LABEL,
    SANDBOX_SESSION_LABEL,
    SandboxUnavailableError,
)


_ACTIVE_SANDBOX_RUN_STATUSES = (
    RunStatus.PENDING.value,
    RunStatus.RUNNING.value,
    RunStatus.CANCELLING.value,
)


def _docker_created_at(container) -> datetime | None:
    """Parse a Docker inspect creation timestamp as an aware UTC datetime."""

    raw = str((getattr(container, "attrs", {}) or {}).get("Created") or "").strip()
    if not raw:
        return None
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _container_matches_binding(container_id: str, sandbox_id: str | None) -> bool:
    """Accept full or unambiguous prefix IDs persisted by older deployments."""

    if not container_id or not sandbox_id:
        return False
    return container_id.startswith(sandbox_id) or sandbox_id.startswith(container_id)


class DBSandboxManager:
    """Create, reconnect, restore, pause, and reclaim session sandboxes."""

    async def get_or_create_manager(
        self, session_id: str, user_id: str = ""
    ) -> BaseSandboxManager:
        """Return the sandbox manager bound to a session.

        Existing records reconnect to a live container when possible. Otherwise
        a fresh manager is created and the workspace is restored from object
        storage.
        """
        prefix = compute_storage_prefix(user_id, session_id)

        async with async_session() as db:
            record = await self._get_sandbox_record(db, session_id)

            if record and record.sandbox_id:
                manager = self._new_manager(session_id, user_id)
                try:
                    if manager.is_running(deep_check=True):
                        await self._update_last_active(db, record.id)
                        await db.commit()
                    else:
                        raise RuntimeError("Container not running")
                except Exception as e:
                    logger.warning(
                        f"Failed to reconnect sandbox {record.sandbox_id}: {e}. "
                        f"Will create new one on ensure_sandbox."
                    )
                    await self._mark_dead(db, record.id)
                    await db.commit()
                    await self._prepare_capacity_for_new_sandbox(session_id)
                    manager = self._new_manager(session_id, user_id)
                    # Restore before later tool calls need outputs from the
                    # previous container.
                    await self._restore_workspace_from_r2(manager, prefix, session_id)
                else:
                    # Capacity bookkeeping must not turn a healthy reconnect
                    # into a dead binding if its own database query fails.
                    await self.enforce_user_limit_for_session(session_id)
                    logger.info(
                        f"Reconnected to sandbox {record.sandbox_id} "
                        f"for session {session_id}"
                    )
                return manager

            manager = self._new_manager(session_id, user_id)

            if not record:
                new_record = SandboxSession(
                    session_id=UUID(session_id),
                    sandbox_state="idle",
                    storage_prefix=prefix,
                )
                db.add(new_record)
                await db.commit()

            # Reserve capacity before any restore or lazy tool call can create a
            # new container. Existing running/paused sandboxes with active runs
            # are never reclamation candidates.
            await self._prepare_capacity_for_new_sandbox(session_id)

            # A session can receive user uploads before the first tool call. Restore
            # those object-storage files into the newly created sandbox workspace so
            # the executor can read `/home/user/bucket/uploads/...` directly.
            await self._restore_workspace_from_r2(manager, prefix, session_id)
            return manager

    def _new_manager(self, session_id: str, user_id: str) -> AIOSandboxManager:
        """Instantiate a local sandbox manager for one session."""
        volume_host = os.getenv("SANDBOX_VOLUME_HOST", "")
        skills_host = os.getenv("SANDBOX_SKILLS_HOST", "")
        contracts_host = os.getenv("SANDBOX_CONTRACTS_HOST", "")
        return AIOSandboxManager(
            cwd="/home/user/bucket",
            container_name=f"bio-sandbox-{session_id}",
            volume_host=volume_host,
            skills_host=skills_host,
            contracts_host=contracts_host,
            user_id=user_id,
            session_id=session_id,
        )

    async def restore_workspace_from_storage(
        self,
        manager: AIOSandboxManager,
        session_id: str,
        user_id: str = "",
    ) -> None:
        """Materialize the persistent workspace in the current sandbox.

        This is internal synchronization, not a user-visible download. It covers
        uploads that arrive after a sandbox already exists and prepares the
        local view before the executor reads ``/home/user/bucket/...``.
        """
        prefix = compute_storage_prefix(user_id, session_id)
        await self._restore_workspace_from_r2(manager, prefix, session_id)

    async def _restore_workspace_from_r2(
        self, manager: AIOSandboxManager, prefix: str, session_id: str
    ) -> None:
        """Restore workspace files from object storage after recreation."""
        try:
            import asyncio
            from infra.r2_client import get_r2_client
            from infra.config import settings

            s3 = get_r2_client()
            bucket = settings.R2_GLOBAL_BUCKET

            response = s3.list_objects_v2(Bucket=bucket, Prefix=prefix)
            contents = response.get("Contents", [])
            if not contents:
                logger.info(f"[restore] No files in R2 for prefix={prefix}")
                return

            sandbox_id = await asyncio.to_thread(manager.ensure_sandbox)
            if sandbox_id:
                await self.persist_sandbox_id(session_id, sandbox_id)

            strip_prefix = f"{prefix}/"
            restored = 0
            failed = 0
            for obj in contents:
                key = obj["Key"]
                relative = key[len(strip_prefix):] if key.startswith(strip_prefix) else key
                sandbox_path = f"/home/user/bucket/{relative}"
                try:
                    result = await asyncio.to_thread(
                        manager.download_file_from_server_to_sandbox,
                        server_path=sandbox_path,
                        sandbox_path=sandbox_path,
                    )
                    if str(result).lstrip().lower().startswith("error"):
                        failed += 1
                        logger.warning(f"[restore] Failed to restore {key}: {result}")
                    else:
                        restored += 1
                        logger.debug(f"[restore] {key}: {result}")
                except Exception as file_err:
                    failed += 1
                    logger.warning(f"[restore] Failed to restore {key}: {file_err}")

            logger.info(
                f"[restore] Restored {restored}/{len(contents)} files for "
                f"session {session_id}; failed={failed}"
            )
        except Exception as e:
            logger.warning(f"[restore] Workspace restoration failed: {e}")

    async def persist_sandbox_id(self, session_id: str, sandbox_id: str) -> None:
        """Persist the live sandbox identifier for later reconnects."""
        async with async_session() as db:
            record = await self._get_sandbox_record(db, session_id)
            if record:
                record.sandbox_id = sandbox_id
                record.sandbox_state = "running"
                record.last_active_at = datetime.now(timezone.utc)
                await db.commit()
            else:
                new_record = SandboxSession(
                    session_id=UUID(session_id),
                    sandbox_id=sandbox_id,
                    sandbox_state="running",
                    last_active_at=datetime.now(timezone.utc),
                )
                db.add(new_record)
                await db.commit()
            logger.info(f"Persisted sandbox_id={sandbox_id} for session {session_id}")
        await self.enforce_user_limit_for_session(session_id)

    async def enforce_user_limit_for_session(self, session_id: str) -> None:
        """Resolve a session owner and enforce that user's sandbox cap."""
        try:
            session_uuid = UUID(session_id)
        except ValueError:
            logger.warning(
                f"[enforce_user_limit] invalid session_id={session_id!r}, skipping"
            )
            return

        async with async_session() as db:
            stmt = select(SessionModel.user_id).where(SessionModel.id == session_uuid)
            result = await db.execute(stmt)
            user_id = result.scalar_one_or_none()

        if user_id is None:
            logger.warning(
                f"[enforce_user_limit] session={session_id} has no owner, skipping"
            )
            return

        await self.enforce_user_limit(user_id)

    async def _prepare_capacity_for_new_sandbox(self, session_id: str) -> None:
        """Reclaim only inactive sandboxes before allocating a new one.

        A pending, running, or cancelling run owns its sandbox until the run
        leaves that state. If those active owners already consume the user's
        cap, allocation fails with a recoverable structured sandbox error
        instead of interrupting another run.
        """

        try:
            session_uuid = UUID(session_id)
        except ValueError as exc:
            raise SandboxUnavailableError(
                f"Cannot verify sandbox capacity for invalid session ID {session_id!r}",
                recoverable=False,
            ) from exc

        cap = int(settings.SANDBOX_MAX_PER_USER)
        if cap < 1:
            raise SandboxUnavailableError(
                "SANDBOX_MAX_PER_USER must be at least 1",
                recoverable=False,
            )

        async with async_session() as db:
            owner_result = await db.execute(
                select(SessionModel.user_id).where(SessionModel.id == session_uuid)
            )
            user_id = owner_result.scalar_one_or_none()
            if user_id is None:
                raise SandboxUnavailableError(
                    "Cannot verify sandbox capacity because the session owner is missing",
                    recoverable=False,
                )

            records_result = await db.execute(
                select(SandboxSession)
                .join(SessionModel, SandboxSession.session_id == SessionModel.id)
                .where(
                    SessionModel.user_id == user_id,
                    SandboxSession.session_id != session_uuid,
                    SandboxSession.sandbox_state.in_(("running", "paused")),
                )
                .order_by(SandboxSession.last_active_at.asc().nullsfirst())
            )
            records = list(records_result.scalars().all())
            if len(records) < cap:
                return

            record_session_ids = [record.session_id for record in records]
            active_result = await db.execute(
                select(Run.session_id).where(
                    Run.session_id.in_(record_session_ids),
                    Run.status.in_(_ACTIVE_SANDBOX_RUN_STATUSES),
                )
            )
            active_session_ids = {
                session
                for session in active_result.scalars().all()
                if session is not None
            }

        if len(active_session_ids) >= cap:
            raise SandboxUnavailableError(
                "Sandbox capacity is fully occupied by active runs "
                f"({len(active_session_ids)}/{cap}). No active sandbox was "
                "interrupted; retry after an existing run finishes.",
                recoverable=True,
            )

        reclaim_count = len(records) - cap + 1
        reclaimable = [
            record
            for record in records
            if record.session_id not in active_session_ids
        ]
        for record in reclaimable[:reclaim_count]:
            await self.kill_sandbox(str(record.session_id))

    async def pause_sandbox(self, session_id: str) -> None:
        """Pause a sandbox and persist the paused state."""
        async with async_session() as db:
            record = await self._get_sandbox_record(db, session_id)
            if not record or not record.sandbox_id:
                return

            try:
                manager = self._new_manager(session_id, "")
                success = manager.pause_sandbox()
                if success:
                    record.sandbox_state = "paused"
                    record.paused_at = datetime.now(timezone.utc)
                    await db.commit()
                    logger.info(f"Paused sandbox {record.sandbox_id}")
                else:
                    raise RuntimeError("pause_sandbox returned False")
            except Exception as e:
                logger.warning(f"Failed to pause sandbox {record.sandbox_id}: {e}")
                record.sandbox_state = "dead"
                await db.commit()

    async def kill_sandbox(self, session_id: str) -> None:
        """Destroy the container and clear the persisted sandbox reference."""
        async with async_session() as db:
            record = await self._get_sandbox_record(db, session_id)
            if not record:
                return
            try:
                manager = self._new_manager(session_id, "")
                manager.kill_sandbox()
            except Exception as e:
                logger.warning(
                    f"[kill_sandbox] session={session_id} kill container failed: {e}"
                )
            record.sandbox_state = "dead"
            record.sandbox_id = None
            await db.commit()
            logger.info(f"[kill_sandbox] session={session_id} killed and marked dead")

    async def cleanup_idle_sandboxes(self) -> "SandboxCleanupStats":
        """Pause or destroy sandboxes that exceeded inactivity thresholds."""
        now = datetime.now(timezone.utc)
        idle_cutoff = now - timedelta(minutes=settings.SANDBOX_IDLE_TIMEOUT_MINUTES)
        kill_cutoff = now - timedelta(hours=settings.SANDBOX_PAUSE_KILL_HOURS)

        stats: SandboxCleanupStats = {
            "queued_pause": 0,
            "queued_kill": 0,
            "paused": 0,
            "killed": 0,
            "pause_failed": 0,
            "kill_failed": 0,
        }
        to_pause: list[str] = []
        to_kill: list[str] = []
        async with async_session() as db:
            # NEVER pause a sandbox whose run is actively executing — a long tool
            # call (e.g. OMEGA assembly, 10+ min) emits no events and doesn't
            # refresh last_active_at, so the idle timer would otherwise pause the
            # sandbox MID-COMMAND, freezing the process and hanging the run
            # forever. Excluding sessions with pending/running/cancelling runs is
            # the root fix. Cancelling remains active until worker finalization.
            # (Abandoned "running" runs are finalized by orphan recovery, after
            # which their sandbox becomes pausable again.)
            active_run_sessions = select(Run.session_id).where(
                Run.status.in_(_ACTIVE_SANDBOX_RUN_STATUSES)
            )
            stmt_pause = select(SandboxSession).where(
                SandboxSession.sandbox_state == "running",
                SandboxSession.last_active_at.is_not(None),
                SandboxSession.last_active_at < idle_cutoff,
                SandboxSession.session_id.not_in(active_run_sessions),
            )
            result = await db.execute(stmt_pause)
            for rec in result.scalars().all():
                to_pause.append(str(rec.session_id))
            stats["queued_pause"] = len(to_pause)

            stmt_kill = select(SandboxSession).where(
                SandboxSession.sandbox_state == "paused",
                SandboxSession.paused_at.is_not(None),
                SandboxSession.paused_at < kill_cutoff,
                SandboxSession.session_id.not_in(active_run_sessions),
            )
            result = await db.execute(stmt_kill)
            for rec in result.scalars().all():
                to_kill.append(str(rec.session_id))
            stats["queued_kill"] = len(to_kill)

        if to_pause:
            logger.info(f"[cleanup_idle] pausing {len(to_pause)} idle sandboxes")
            for sid in to_pause:
                try:
                    await self.pause_sandbox(sid)
                    stats["paused"] += 1
                except Exception as e:
                    stats["pause_failed"] += 1
                    logger.warning(f"[cleanup_idle] pause {sid} failed: {e}")

        if to_kill:
            logger.info(f"[cleanup_idle] killing {len(to_kill)} long-paused sandboxes")
            for sid in to_kill:
                try:
                    await self.kill_sandbox(sid)
                    stats["killed"] += 1
                except Exception as e:
                    stats["kill_failed"] += 1
                    logger.warning(f"[cleanup_idle] kill {sid} failed: {e}")

        if stats["pause_failed"] or stats["kill_failed"]:
            logger.warning(f"[cleanup_idle] completed with failures: {stats}")
        elif stats["queued_pause"] or stats["queued_kill"]:
            logger.info(f"[cleanup_idle] completed: {stats}")
        return stats

    async def reconcile_orphaned_managed_containers(
        self,
    ) -> "SandboxOrphanCleanupStats":
        """Remove only stale AIO_DNA-labelled containers without a live binding.

        DB lifecycle cleanup cannot see a container created just before a worker
        crash, or a container whose DB row was later cleared after a failed
        removal. Docker enumeration is therefore deliberately restricted to the
        exact managed label set by :class:`AIOSandboxManager`. Unlabelled test
        containers, other projects, images, volumes, and build cache are never
        considered.
        """

        stats: SandboxOrphanCleanupStats = {
            "managed_seen": 0,
            "preserved_bound": 0,
            "preserved_active": 0,
            "preserved_grace": 0,
            "preserved_unverifiable": 0,
            "removed": 0,
            "remove_failed": 0,
            "docker_api_failed": 0,
        }
        valid_bindings: dict[str, str] = {}
        active_sessions: set[str] = set()

        try:
            async with async_session() as db:
                binding_result = await db.execute(
                    select(SandboxSession).where(
                        SandboxSession.sandbox_state.in_(("running", "paused")),
                        SandboxSession.sandbox_id.is_not(None),
                    )
                )
                for record in binding_result.scalars().all():
                    valid_bindings[str(record.session_id)] = str(record.sandbox_id)

                active_result = await db.execute(
                    select(Run.session_id).where(
                        Run.status.in_(_ACTIVE_SANDBOX_RUN_STATUSES)
                    )
                )
                active_sessions = {
                    str(session_id)
                    for session_id in active_result.scalars().all()
                    if session_id is not None
                }
        except Exception as exc:
            # If durable ownership cannot be established, removing anything is
            # unsafe. Retry on the next periodic scan.
            logger.warning(
                f"[sandbox_orphan_cleanup] DB ownership scan failed: {exc}"
            )
            stats["preserved_unverifiable"] += 1
            return stats

        manager = self._new_manager("", "")
        try:
            return await self._reconcile_managed_containers_with_client(
                manager=manager,
                valid_bindings=valid_bindings,
                active_sessions=active_sessions,
                stats=stats,
            )
        finally:
            # This manager exists only for one periodic scan. Closing its Docker
            # client releases the urllib3 connection pool and avoids leaking one
            # client every cleanup interval.
            docker_client = getattr(manager, "_docker_client", None)
            if docker_client is not None:
                try:
                    await asyncio.to_thread(docker_client.close)
                except Exception as exc:
                    logger.warning(
                        f"[sandbox_orphan_cleanup] Docker client close failed: {exc}"
                    )

    async def _reconcile_managed_containers_with_client(
        self,
        *,
        manager: AIOSandboxManager,
        valid_bindings: dict[str, str],
        active_sessions: set[str],
        stats: "SandboxOrphanCleanupStats",
    ) -> "SandboxOrphanCleanupStats":
        """Run one label-scoped reconciliation with an owned Docker client."""

        try:
            containers = await asyncio.to_thread(
                manager.docker_client.containers.list,
                all=True,
                filters={"label": f"{SANDBOX_MANAGED_LABEL}=true"},
            )
        except Exception as exc:
            logger.warning(
                f"[sandbox_orphan_cleanup] Docker managed-container scan failed: {exc}"
            )
            stats["docker_api_failed"] += 1
            return stats

        ttl_minutes = max(1, settings.SANDBOX_ORPHAN_CONTAINER_TTL_MINUTES)
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=ttl_minutes)

        for container in containers:
            try:
                await asyncio.to_thread(container.reload)
            except Exception as exc:
                logger.warning(
                    "[sandbox_orphan_cleanup] Docker inspect failed for "
                    f"{getattr(container, 'id', '<unknown>')}: {exc}"
                )
                stats["preserved_unverifiable"] += 1
                continue

            attrs = getattr(container, "attrs", {}) or {}
            labels = (attrs.get("Config", {}) or {}).get("Labels") or {}
            # Defend against a daemon/client that ignores or partially applies
            # label filters. This check is intentionally exact, not keyword-based.
            if labels.get(SANDBOX_MANAGED_LABEL) != "true":
                continue
            stats["managed_seen"] += 1

            session_id = str(labels.get(SANDBOX_SESSION_LABEL) or "")
            container_id = str(getattr(container, "id", "") or "")
            if session_id in active_sessions:
                stats["preserved_active"] += 1
                continue
            if _container_matches_binding(
                container_id, valid_bindings.get(session_id)
            ):
                stats["preserved_bound"] += 1
                continue

            created_at = _docker_created_at(container)
            if created_at is None:
                stats["preserved_unverifiable"] += 1
                continue
            if created_at > cutoff:
                stats["preserved_grace"] += 1
                continue

            try:
                await asyncio.to_thread(container.remove, force=True)
                stats["removed"] += 1
                logger.info(
                    "[sandbox_orphan_cleanup] removed stale managed container "
                    f"{container_id[:12]} for session={session_id or '<missing>'}"
                )
            except Exception as exc:
                stats["remove_failed"] += 1
                logger.warning(
                    "[sandbox_orphan_cleanup] failed to remove managed container "
                    f"{container_id[:12]}: {exc}"
                )

        return stats

    async def enforce_user_limit(self, user_id: UUID) -> None:
        """Reclaim oldest sandboxes when a user exceeds the configured cap.

        Only running and paused records count; dead records do not. Sandboxes
        owned by pending, running, or cancelling runs are never reclaimed.
        """
        async with async_session() as db:
            stmt = (
                select(SandboxSession)
                .join(SessionModel, SandboxSession.session_id == SessionModel.id)
                .where(
                    SessionModel.user_id == user_id,
                    SandboxSession.sandbox_state.in_(["running", "paused"]),
                )
                .order_by(SandboxSession.last_active_at.asc().nullsfirst())
            )
            result = await db.execute(stmt)
            records = list(result.scalars().all())

            over = len(records) - settings.SANDBOX_MAX_PER_USER
            if over <= 0:
                return

            active_result = await db.execute(
                select(Run.session_id).where(
                    Run.session_id.in_([record.session_id for record in records]),
                    Run.status.in_(_ACTIVE_SANDBOX_RUN_STATUSES),
                )
            )
            active_session_ids = {
                session
                for session in active_result.scalars().all()
                if session is not None
            }

        reclaimable = [
            record
            for record in records
            if record.session_id not in active_session_ids
        ]

        logger.info(
            f"[enforce_user_limit] user={user_id} has {len(records)} sandboxes, "
            f"reclaiming up to {over} inactive sandbox(es)"
        )
        for rec in reclaimable[:over]:
            try:
                await self.kill_sandbox(str(rec.session_id))
            except Exception as e:
                logger.warning(
                    f"[enforce_user_limit] kill session={rec.session_id} failed: {e}"
                )
        if len(reclaimable) < over:
            logger.warning(
                f"[enforce_user_limit] user={user_id} remains above the sandbox "
                "cap because active runs own all remaining sandboxes; no active "
                "sandbox was reclaimed"
            )

    async def update_last_active(self, session_id: str) -> None:
        """Refresh last activity after successful sandbox operations."""
        try:
            async with async_session() as db:
                record = await self._get_sandbox_record(db, session_id)
                if not record:
                    return
                await self._update_last_active(db, record.id)
                await db.commit()
        except Exception as exc:
            logger.warning(
                f"[update_last_active] session={session_id} failed: "
                f"{type(exc).__name__}: {exc}"
            )

    # ── Internal helpers ──────────────────────────────────────────────

    async def _get_sandbox_record(
        self, db: AsyncSession, session_id: str
    ) -> Optional[SandboxSession]:
        stmt = select(SandboxSession).where(
            SandboxSession.session_id == UUID(session_id)
        )
        result = await db.execute(stmt)
        return result.scalars().first()

    async def _update_last_active(self, db: AsyncSession, record_id: UUID) -> None:
        stmt = (
            update(SandboxSession)
            .where(SandboxSession.id == record_id)
            .values(last_active_at=datetime.now(timezone.utc))
        )
        await db.execute(stmt)

    async def _mark_dead(self, db: AsyncSession, record_id: UUID) -> None:
        stmt = (
            update(SandboxSession)
            .where(SandboxSession.id == record_id)
            .values(sandbox_state="dead", sandbox_id=None)
        )
        await db.execute(stmt)


# Module-level singleton shared by tool nodes.
sandbox_manager = DBSandboxManager()


class SandboxCleanupStats(TypedDict):
    queued_pause: int
    queued_kill: int
    paused: int
    killed: int
    pause_failed: int
    kill_failed: int


class SandboxOrphanCleanupStats(TypedDict):
    managed_seen: int
    preserved_bound: int
    preserved_active: int
    preserved_grace: int
    preserved_unverifiable: int
    removed: int
    remove_failed: int
    docker_api_failed: int
