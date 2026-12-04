"""Worker lifecycle helpers shared by the queue entrypoint.

This module keeps process liveness, orphan run recovery, sandbox cleanup, and
run claiming out of `main.py` so the entrypoint can stay focused on queue flow.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

from loguru import logger
from sqlalchemy import case, func, select, update

from contracts.enums import RunStatus
from infra.config import settings
from infra.database import async_session
from infra.redis import global_redis
from infra.run_concurrency import release_concurrent_run
from models.run import Run
from models.run_event import RunEvent
from models.tenant import Tenant

from agent_worker.event_producer import EventProducer
from agent_worker.i18n import t
from agent_worker.sandbox.sandbox_manager import sandbox_manager

WORKER_ALIVE_KEY_PREFIX = "worker:alive:"
# A1.2 one-shot marker for review_expiring_soon (at most once per run).
REVIEW_PREWARN_KEY_PREFIX = "run:abandon_prewarn:"
# Multiple worker processes run orphan recovery concurrently.  A short-lived
# distributed claim ensures exactly one scanner is allowed to mutate/finalize a
# stale run and emit its terminal events.
ORPHAN_RECOVERY_CLAIM_KEY_PREFIX = "run:orphan_recovery_claim:"
# EventProducer persists this event and refreshes run.updated_at. Orphan recovery
# must exclude it when assessing INTERRUPT_WAITING activity, or the reminder
# itself would reset the abandonment clock.
REVIEW_EXPIRING_SOON_EVENT = "review_expiring_soon"


async def _emit_review_prewarn_once(run, expires_in_seconds: int) -> None:
    """Emit the single A1.2 warning that a review card is nearing expiry.

    Redis SETNX provides deduplication. Never emit_stream_end because this is not
    terminal. Persisting the reminder refreshes activity timestamps, so
    recover_orphaned_runs excludes this event when evaluating paused runs.
    """
    marker = f"{REVIEW_PREWARN_KEY_PREFIX}{run.id}"
    try:
        first = await global_redis.set(
            marker, "1", ex=max(3600, expires_in_seconds * 2), nx=True
        )
    except Exception as e:
        # Without Redis, one-shot delivery is not guaranteed; skip to avoid scan spam.
        logger.warning(f"[orphan_recovery] prewarn marker failed, skip emit: {e}")
        return
    if not first:
        return
    hours = max(1, expires_in_seconds // 3600)
    message = t("lifecycle.review_expiring_soon", "en", hours=hours)
    try:
        producer = EventProducer(run.id)
        await producer.emit(
            REVIEW_EXPIRING_SOON_EVENT,
            {
                "message": message,
                "session_id": str(run.session_id),
                "expires_in_seconds": int(expires_in_seconds),
            },
        )
        logger.info(
            f"[orphan_recovery] review_expiring_soon emitted for run {run.id} "
            f"(expires in {expires_in_seconds}s)"
        )
    except Exception as e:
        logger.warning(f"[orphan_recovery] failed to emit prewarn for {run.id}: {e}")


async def sandbox_cleanup_loop(shutdown_event: asyncio.Event) -> None:
    """Periodically reclaim idle and unbound worker-managed sandboxes."""
    interval = settings.SANDBOX_CLEANUP_INTERVAL_SECONDS
    logger.info(f"[sandbox_cleanup] loop started, interval={interval}s")
    while not shutdown_event.is_set():
        try:
            await sandbox_manager.cleanup_idle_sandboxes()
            await sandbox_manager.reconcile_orphaned_managed_containers()
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.exception(f"[sandbox_cleanup] iteration failed: {e}")
        try:
            await asyncio.wait_for(shutdown_event.wait(), timeout=interval)
        except asyncio.TimeoutError:
            continue
        except asyncio.CancelledError:
            break
    logger.info("[sandbox_cleanup] loop stopped")


async def worker_heartbeat_loop(
    shutdown_event: asyncio.Event,
    worker_id: str,
) -> None:
    """Publish process liveness so restarted workers can detect orphan runs."""

    interval = max(1, settings.WORKER_HEARTBEAT_INTERVAL_SECONDS)
    ttl = max(interval * 2, settings.WORKER_HEARTBEAT_TTL_SECONDS)
    key = f"{WORKER_ALIVE_KEY_PREFIX}{worker_id}"
    logger.info(f"[worker_heartbeat] loop started, worker_id={worker_id}, ttl={ttl}s")
    while not shutdown_event.is_set():
        try:
            await global_redis.set(key, "1", ex=ttl)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.warning(f"[worker_heartbeat] heartbeat failed: {e}")
        try:
            await asyncio.wait_for(shutdown_event.wait(), timeout=interval)
        except asyncio.TimeoutError:
            continue
        except asyncio.CancelledError:
            break

    try:
        await global_redis.delete(key)
    except Exception:
        pass
    logger.info("[worker_heartbeat] loop stopped")


async def seed_worker_heartbeat(worker_id: str) -> None:
    """Write the first heartbeat before orphan recovery runs."""

    await global_redis.set(
        f"{WORKER_ALIVE_KEY_PREFIX}{worker_id}",
        "1",
        ex=max(
            settings.WORKER_HEARTBEAT_INTERVAL_SECONDS * 2,
            settings.WORKER_HEARTBEAT_TTL_SECONDS,
        ),
    )


async def recover_orphaned_runs(worker_id: str) -> None:
    """Close runs owned by dead worker processes.

    A Redis list item is consumed before graph execution. If the worker process
    is killed after claiming the run and before finalization, the DB row stays
    `running` forever and the browser cannot create/resume another run in that
    session. We only recover runs whose owning worker heartbeat is absent and
    whose last recorded activity is older than the recovery grace period, so a
    live long-running task is not marked stale just because it emits no events.
    """

    recovery_after = max(1, settings.RUN_ORPHAN_RECOVERY_SECONDS)
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=recovery_after)
    # INTERRUPT_WAITING (paused at a review card) is legitimately idle waiting for a
    # human, and its claiming worker stays ALIVE (it paused and moved on to other
    # runs), so the owner-alive gate below never applies to it. Recover it ONLY when
    # genuinely abandoned — no activity for a separate, much longer grace (default
    # 7 days) — so a user deciding over minutes/hours is never touched.
    interrupt_grace = max(recovery_after, settings.RUN_INTERRUPT_WAITING_GRACE_SECONDS)
    interrupt_cutoff = datetime.now(timezone.utc) - timedelta(seconds=interrupt_grace)

    async with async_session() as db:
        stmt = (
            select(
                Run,
                func.max(RunEvent.created_at).label("last_event_at"),
                # A1.2: exclude the reminder itself so persistence cannot reset
                # the abandonment clock and prevent finalization indefinitely.
                func.max(
                    case(
                        (
                            RunEvent.event_type != REVIEW_EXPIRING_SOON_EVENT,
                            RunEvent.created_at,
                        ),
                        else_=None,
                    )
                ).label("last_real_event_at"),
                Tenant.id.label("tenant_id"),
            )
            .outerjoin(RunEvent, RunEvent.run_id == Run.id)
            .outerjoin(Tenant, Tenant.user_id == Run.user_id)
            .where(
                Run.status.in_(
                    [
                        RunStatus.RUNNING.value,
                        RunStatus.CANCELLING.value,
                        RunStatus.INTERRUPT_WAITING.value,
                    ]
                ),
                Run.worker_id.is_not(None),
            )
            .group_by(Run.id, Tenant.id)
        )
        rows = (await db.execute(stmt)).all()

        recovered: list[
            tuple[uuid.UUID, str, str, uuid.UUID | None, str | None]
        ] = []
        now = datetime.now(timezone.utc)
        for row in rows:
            run = row[0]
            last_event_at = row[1]
            last_real_event_at = row[2]
            tenant_id = row[3] if len(row) > 3 else None
            is_paused = run.status == RunStatus.INTERRUPT_WAITING.value
            if run.worker_id == worker_id and not is_paused:
                continue

            last_activity_at = (
                last_event_at or run.claimed_at or run.started_at or run.created_at
            )
            # t_run.updated_at is bumped (throttled) by the EventProducer as
            # events stream, so an actively-streaming run whose events are not
            # persisted to RunEvent (heartbeats/tokens) still reports recent
            # activity here. Take the most recent of all known activity signals
            # so a live long-running run is never judged idle.
            if is_paused:
                # A1.2: the paused-run abandonment clock must ignore reminder
                # updates. Persistence refreshes last_event_at (filtered by the
                # aggregate) and run.updated_at (not filterable per event, so it is
                # excluded entirely). Resume changes run state and is unaffected.
                activity_candidates = [
                    c
                    for c in (
                        last_real_event_at,
                        run.claimed_at,
                        run.started_at,
                        run.created_at,
                    )
                    if c is not None
                ]
            else:
                activity_candidates = [
                    c
                    for c in (
                        last_event_at,
                        getattr(run, "updated_at", None),
                        run.claimed_at,
                        run.started_at,
                        run.created_at,
                    )
                    if c is not None
                ]
            if activity_candidates:
                last_activity_at = max(activity_candidates)
            effective_cutoff = interrupt_cutoff if is_paused else cutoff

            if is_paused and last_activity_at and last_activity_at > interrupt_cutoff:
                # A1.2: not abandoned yet; emit one warning inside the prewarn window.
                prewarn = max(0, settings.RUN_INTERRUPT_PREWARN_SECONDS)
                if prewarn > 0:
                    warn_cutoff = datetime.now(timezone.utc) - timedelta(
                        seconds=max(0, interrupt_grace - prewarn)
                    )
                    if last_activity_at <= warn_cutoff:
                        expires_in = int(
                            (
                                last_activity_at
                                + timedelta(seconds=interrupt_grace)
                                - datetime.now(timezone.utc)
                            ).total_seconds()
                        )
                        await _emit_review_prewarn_once(run, max(0, expires_in))
                continue

            if last_activity_at and last_activity_at > effective_cutoff:
                continue

            if is_paused:
                # Abandoned review card (idle past the long grace). The claiming
                # worker is legitimately alive, so we do NOT gate on owner-alive —
                # staleness alone (7 days) is the abandonment signal.
                # The product emits professional English regardless of stale
                # locale state, so a single catalog lookup is sufficient.
                message = t("lifecycle.review_abandoned", "en")
            else:
                alive_key = f"{WORKER_ALIVE_KEY_PREFIX}{run.worker_id}"
                try:
                    owner_alive = bool(await global_redis.exists(alive_key))
                except Exception as e:
                    logger.warning(f"[orphan_recovery] failed to check {alive_key}: {e}")
                    owner_alive = True
                if owner_alive:
                    continue
                message = t("lifecycle.worker_lost", "en")

            claim_key = f"{ORPHAN_RECOVERY_CLAIM_KEY_PREFIX}{run.id}"
            try:
                claimed = await global_redis.set(
                    claim_key,
                    worker_id,
                    ex=max(
                        300,
                        int(settings.RUN_ORPHAN_RECOVERY_INTERVAL_SECONDS) * 3,
                    ),
                    nx=True,
                )
            except Exception as e:
                # Without the distributed claim we cannot guarantee a single
                # terminal event pair, so fail closed and retry next scan.
                logger.warning(
                    f"[orphan_recovery] failed to claim {run.id}, skip recovery: {e}"
                )
                continue
            if not claimed:
                logger.debug(
                    f"[orphan_recovery] another worker owns recovery claim for {run.id}"
                )
                continue

            run.status = RunStatus.FAILED.value
            run.stop_reason = "review_abandoned" if is_paused else "worker_lost"
            run.error_message = message
            run.ended_at = now
            recovered.append(
                (run.id, str(run.session_id), message, tenant_id, run.stop_reason)
            )

        if not recovered:
            return

        await db.commit()

    for run_id, session_id, message, tenant_id, stop_reason in recovered:
        if tenant_id is not None:
            await release_concurrent_run(str(tenant_id), str(run_id))

        producer = EventProducer(run_id)
        # A1.3: terminal events must also seed order. A fresh producer starts at 1
        # and could collide with the client cursor; seeding yields N+1/N+2 and
        # keeps later revived events monotonic.
        await producer.seed_seq_from_stream()
        await producer.emit(
            "error",
            {
                "message": message,
                "reason": stop_reason or "worker_lost",
                "session_id": session_id,
            },
        )
        await producer.emit_stream_end(reason=stop_reason or "worker_lost")
        await global_redis.set(
            f"run:status:{run_id}",
            RunStatus.FAILED.value,
            ex=60 * 60 * 24,
        )
        logger.warning(
            f"[orphan_recovery] finalized orphan run {run_id} "
            f"(session={session_id}) as failed"
        )


async def orphan_recovery_loop(
    shutdown_event: asyncio.Event,
    worker_id: str,
) -> None:
    """Periodically rescan orphaned runs.

    Running `recover_orphaned_runs` only at worker startup is insufficient. A run
    interrupted by restart or crash almost always has activity inside the
    `RUN_ORPHAN_RECOVERY_SECONDS` grace period, so the startup scan treats it as
    too new and would never revisit it. The background loop finalizes it after
    the grace period and old-worker heartbeat expire.
    """

    interval = max(5, settings.RUN_ORPHAN_RECOVERY_INTERVAL_SECONDS)
    logger.info(f"[orphan_recovery] loop started, interval={interval}s")
    while not shutdown_event.is_set():
        try:
            await asyncio.wait_for(shutdown_event.wait(), timeout=interval)
            break  # Shutdown requested.
        except asyncio.TimeoutError:
            pass
        except asyncio.CancelledError:
            break
        try:
            await recover_orphaned_runs(worker_id)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.exception(f"[orphan_recovery] iteration failed: {e}")
    logger.info("[orphan_recovery] loop stopped")


async def claim_run(
    run_id: uuid.UUID,
    worker_id: str,
    execution_segment_id: uuid.UUID,
) -> bool:
    """Atomically claim a pending `Run` for the current worker.

    Resume requests may reuse an old `worker_id`, so claiming depends on the
    pending status plus the exact API-persisted execution segment identity.
    """

    async with async_session() as db:
        claimed_at = datetime.now(timezone.utc)
        stmt = (
            update(Run)
            .where(
                Run.id == run_id,
                Run.status == RunStatus.PENDING.value,
                Run.execution_segment_id == execution_segment_id,
            )
            .values(
                worker_id=worker_id,
                claimed_at=claimed_at,
                status=RunStatus.RUNNING.value,
                # A resume is a new claim segment, not a new run. Preserve the
                # original lifecycle start while still refreshing claimed_at.
                started_at=func.coalesce(Run.started_at, claimed_at),
            )
        )
        result = await db.execute(stmt)
        await db.commit()
        return result.rowcount > 0
