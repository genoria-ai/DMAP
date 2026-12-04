"""Service-layer orchestrator for the `Run` lifecycle.

Routes delegate create, resume, stop, and SSE-forwarding semantics here so the
browser and external APIs share the same lifecycle rules.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, AsyncGenerator, Dict, Optional
from uuid import UUID, uuid4

from loguru import logger
from sqlmodel import select
from sqlalchemy import false
from sqlalchemy.ext.asyncio import AsyncSession

from contracts.code_design import RunCodeDesignMetadata
from contracts.enums import AgentEventType, MessageRole, RunStatus
from contracts.events import normalize_agent_event, sanitize_runtime_identity_text
from contracts.requests import RunRequest
from infra.run_concurrency import (
    acquire_concurrent_run,
    current_concurrent_run,
    release_concurrent_run,
)
from models.run import Run
from models.session import Session
from infra.redis import global_redis
from infra.release_fingerprint import public_run_attestation
from api_service.service.history import ChatHistoryService
from api_service.service.redis_stream import RedisStreamService
from api_service.service.run import RunService
from api_service.service.run_control import run_control_service

QUEUE_NAME = "queue:agent_runs"
HEARTBEAT_INTERVAL = 15


# -- Domain exceptions converted to HTTPException by routes --


class RunOrchestratorError(Exception):
    """Base class for run-orchestrator errors."""


class SessionNotFound(RunOrchestratorError):
    """The target session does not exist or is not owned by the caller."""


class RunNotFound(RunOrchestratorError):
    """The target `Run` does not exist or is not owned by the caller."""


class ActiveRunConflict(RunOrchestratorError):
    """An active run already exists in the session, blocking a new run."""

    def __init__(self, run_id: UUID, status: str):
        self.run_id = run_id
        self.status = status
        super().__init__(f"Session already has active run {run_id} ({status})")


class TenantConcurrencyLimitExceeded(RunOrchestratorError):
    """Tenant has reached its configured active run limit."""

    def __init__(self, tenant_id: UUID, limit: int, active_count: int):
        self.tenant_id = tenant_id
        self.limit = limit
        self.active_count = active_count
        super().__init__(
            f"Tenant {tenant_id} reached concurrent run limit "
            f"{limit} (active={active_count})"
        )


class RunNotResumable(RunOrchestratorError):
    """The current `Run` state does not permit resume."""

    def __init__(self, status: str, reason: str):
        super().__init__(reason)
        self.status = status
        self.reason = reason


def _now_iso() -> str:
    """Return the current UTC time as an ISO 8601 string."""

    return datetime.now(timezone.utc).isoformat()


class RunOrchestrator:
    """Coordinate `Run` lifecycle changes without FastAPI dependencies."""

    # -- Shared validation --

    @staticmethod
    async def verify_session(
        db: AsyncSession, session_id: UUID, user_id: UUID
    ) -> Session:
        """Ensure the caller owns the target session.

        Raises:
            SessionNotFound: The session is absent or not owned by the caller.
        """
        stmt = select(Session).where(
            Session.id == session_id,
            Session.user_id == user_id,
            Session.is_deleted == false(),
        )
        result = await db.execute(stmt)
        session = result.scalars().first()
        if not session:
            raise SessionNotFound(f"Session {session_id} not found")
        return session

    @staticmethod
    async def _acquire_tenant_slot(
        *,
        tenant_id: UUID | None,
        tenant_run_limit: int | None,
        run_id: UUID,
    ) -> bool:
        """Reserve a tenant run slot when external API tenant context exists."""

        if tenant_id is None or tenant_run_limit is None:
            return False

        allowed = await acquire_concurrent_run(
            str(tenant_id),
            str(run_id),
            tenant_run_limit,
        )
        if allowed:
            return True

        active_count = await current_concurrent_run(str(tenant_id))
        raise TenantConcurrencyLimitExceeded(
            tenant_id,
            tenant_run_limit,
            active_count,
        )

    @staticmethod
    async def _release_tenant_slot(
        *,
        tenant_id: UUID | None,
        run_id: UUID,
    ) -> None:
        if tenant_id is not None:
            await release_concurrent_run(str(tenant_id), str(run_id))

    @staticmethod
    async def _emit_api_cancelled_events(
        db: AsyncSession,
        *,
        session_id: UUID,
        run_id: UUID,
        reason: str,
    ) -> None:
        """Emit the terminal cancellation boundary owned by the API process.

        Pending and interrupt-waiting runs have no active worker available to
        publish their terminal events.  Keep this path on API-owned/shared
        services: the production API image intentionally does not contain the
        worker event producer.
        """

        redis_stream = RedisStreamService()
        next_db_order = await ChatHistoryService.get_next_event_seq(db, run_id)
        last_stream_order = await redis_stream.get_last_order(str(run_id))
        order = max(next_db_order - 1, last_stream_order)

        for event_type, payload in (
            (AgentEventType.RUN_CANCELLED.value, {"reason": reason}),
            (AgentEventType.STREAM_END.value, {"reason": "cancelled"}),
        ):
            order += 1
            event = normalize_agent_event(
                {
                    "event": event_type,
                    "order": order,
                    **payload,
                },
                run_id=str(run_id),
            )
            await redis_stream.add_event(str(run_id), event)

            # Match the worker producer's best-effort replay persistence: a
            # history write failure must not hide a terminal event already
            # delivered through Redis or revert the committed run status.
            try:
                await ChatHistoryService.record_event(
                    db=db,
                    session_id=session_id,
                    run_id=run_id,
                    event_dict=event,
                )
                await db.commit()
            except Exception as exc:
                await db.rollback()
                logger.error(
                    "Failed to persist API-owned event "
                    f"{event_type} for run {run_id}: {exc}"
                )

        await global_redis.expire(f"stream:run:{run_id}", 7200)

    # -- Create and enqueue --

    async def create_and_enqueue(
        self,
        db: AsyncSession,
        *,
        session_id: UUID,
        user_id: UUID,
        message: str,
        recursion_limit: int = 10000,
        tenant_id: UUID | None = None,
        tenant_run_limit: int | None = None,
        code_design: RunCodeDesignMetadata | dict[str, Any] | None = None,
        artifact_context: dict[str, Any] | None = None,
        locale: str | None = None,
        locale_is_manual: bool | None = None,
    ) -> UUID:
        """Create a pending `Run`, persist the user message, and enqueue it."""
        await self.verify_session(db, session_id, user_id)
        code_design = RunService.normalize_code_design_metadata(code_design)

        active_run = await RunService.get_active_run_for_session(
            db, session_id=session_id, user_id=user_id
        )
        if active_run is not None:
            raise ActiveRunConflict(active_run.id, active_run.status)

        execution_segment_id = uuid4()
        run = await RunService.create_run(
            db=db,
            session_id=session_id,
            user_id=user_id,
            code_design=code_design,
            execution_segment_id=execution_segment_id,
        )
        run_id = run.id
        slot_acquired = False

        try:
            slot_acquired = await self._acquire_tenant_slot(
                tenant_id=tenant_id,
                tenant_run_limit=tenant_run_limit,
                run_id=run_id,
            )

            await ChatHistoryService.record_message(
                db=db,
                session_id=session_id,
                run_id=run_id,
                role=MessageRole.USER,
                content={"text": message, "run_id": str(run_id)},
            )
            await db.commit()
        except Exception:
            await db.rollback()
            if slot_acquired:
                await self._release_tenant_slot(
                    tenant_id=tenant_id,
                    run_id=run_id,
                )
            raise

        request = RunRequest(
            run_id=run_id,
            execution_segment_id=execution_segment_id,
            session_id=session_id,
            user_id=user_id,
            tenant_id=tenant_id,
            goal=message,
            code_design=code_design,
            artifact_context=artifact_context,
            recursion_limit=recursion_limit,
            ui_locale=locale,
            locale_is_manual=locale_is_manual,
        )
        try:
            await global_redis.lpush(QUEUE_NAME, request.model_dump_json())
        except Exception as exc:
            # The DB row is committed before enqueue so workers never observe a
            # queue item whose status is still interrupt_waiting. If Redis then
            # rejects the enqueue, close the two-phase window explicitly:
            # release the reserved slot and return the row to a resumable state.
            # The rollback is conditional, so an ambiguous Redis timeout cannot
            # overwrite a worker that already claimed a successfully enqueued
            # item.
            logger.error(
                f"[start] lpush failed for run {run_id}: "
                f"{type(exc).__name__}: {exc}; marking run failed"
            )
            if slot_acquired:
                await self._release_tenant_slot(
                    tenant_id=tenant_id,
                    run_id=run_id,
                )
            try:
                await RunService.update_status(
                    db=db,
                    run_id=run_id,
                    status=RunStatus.FAILED.value,
                    error_message=f"queue unavailable: {type(exc).__name__}",
                )
                await db.commit()
            except Exception as status_exc:
                await db.rollback()
                logger.error(
                    f"[start] additionally failed to mark run {run_id} failed: "
                    f"{type(status_exc).__name__}: {status_exc}"
                )
            raise
        logger.info(f"Enqueued run {run_id} to {QUEUE_NAME}")
        return run_id

    # -- Stop --

    async def stop(
        self,
        db: AsyncSession,
        *,
        session_id: UUID,
        run_id: UUID,
        user_id: UUID,
        reason: str = "user_cancelled",
        tenant_id: UUID | None = None,
    ) -> Dict[str, Any]:
        """Request cancellation for a run and return the resulting state view."""
        await self.verify_session(db, session_id, user_id)

        run = await RunService.get_owned_run(db, run_id, session_id, user_id)
        if run is None:
            raise RunNotFound(f"Run {run_id} not found")

        requested_at = _now_iso()

        if RunService.is_terminal(run.status):
            return {
                "run_id": str(run_id),
                "status": run.status,
                "already_terminal": True,
                "requested_at": requested_at,
            }

        prev_status = run.status

        await run_control_service.request_cancel(str(run_id))
        await RunService.update_status(
            db=db,
            run_id=run_id,
            status=RunStatus.CANCELLING.value,
            stop_reason=reason,
            stopped_by=user_id,
        )
        await db.commit()

        # Pending and interrupt-waiting runs are not executing inside a worker,
        # so the API must emit terminal events itself after updating status.
        if prev_status in {
            RunStatus.PENDING.value,
            RunStatus.INTERRUPT_WAITING.value,
        }:
            await RunService.update_status(
                db=db,
                run_id=run_id,
                status=RunStatus.CANCELLED.value,
                stop_reason=reason,
                stopped_by=user_id,
                ended=True,
            )
            await db.commit()
            await run_control_service.set_status(
                str(run_id), RunStatus.CANCELLED.value
            )
            await run_control_service.clear_cancel(str(run_id))
            await self._release_tenant_slot(tenant_id=tenant_id, run_id=run_id)
            await self._emit_api_cancelled_events(
                db,
                session_id=session_id,
                run_id=run_id,
                reason=reason,
            )

            return {
                "run_id": str(run_id),
                "status": RunStatus.CANCELLED.value,
                "already_terminal": False,
                "requested_at": requested_at,
            }

        return {
            "run_id": str(run_id),
            "status": RunStatus.CANCELLING.value,
            "already_terminal": False,
            "requested_at": requested_at,
        }

    # -- Resume --

    async def resume(
        self,
        db: AsyncSession,
        *,
        session_id: UUID,
        run_id: UUID,
        user_id: UUID,
        resume_value: str,
        last_event_id: str = "0-0",
        tenant_id: UUID | None = None,
        tenant_run_limit: int | None = None,
    ) -> str:
        """Validate resumability, re-enqueue the run, and return stream cursor."""
        await self.verify_session(db, session_id, user_id)

        run = await RunService.get_owned_run(db, run_id, session_id, user_id)
        if run is None:
            raise RunNotFound(f"Run {run_id} not found")

        if run.status == RunStatus.CANCELLED.value:
            raise RunNotResumable(run.status, "Run cancelled, cannot resume")
        # A1.3: Revive an orphan-finalized review card (review_abandoned) in
        # place. Its interrupt remains in the LangGraph checkpoint; finalization
        # changed only the run-row status.
        review_abandoned_revive = (
            run.status == RunStatus.FAILED.value
            and run.stop_reason == "review_abandoned"
        )
        if RunService.is_terminal(run.status) and not review_abandoned_revive:
            raise RunNotResumable(run.status, "Run already finished")
        if run.status in {RunStatus.PENDING.value, RunStatus.RUNNING.value}:
            # Resume is user-facing and can be clicked twice, or retried after a
            # browser refresh while the accepted run is already queued/running.
            # Treat that as idempotent stream attachment instead of requeueing.
            if last_event_id and last_event_id != "0-0":
                return last_event_id
            redis_stream = RedisStreamService()
            return await redis_stream.get_last_id(str(run_id))
        if (
            run.status != RunStatus.INTERRUPT_WAITING.value
            and not review_abandoned_revive
        ):
            raise RunNotResumable(run.status, "Run is not resumable now")

        # The worker emits `user_action` during resume so live stream and replay
        # share the same transcript boundary.

        request = RunRequest(
            run_id=run_id,
            session_id=session_id,
            user_id=user_id,
            tenant_id=tenant_id,
            goal="",
            code_design=RunService.get_code_design_metadata(run),
            is_resume=True,
            resume_value=resume_value,
        )

        slot_acquired = False
        try:
            claimed = await RunService.claim_resume_transition(
                db=db,
                run_id=run_id,
                execution_segment_id=request.execution_segment_id,
                revive=review_abandoned_revive,
            )
            if not claimed:
                # Another API request won the compare-and-set transition and
                # is already responsible for enqueueing this checkpoint.  Do
                # not enqueue a second continuation; attach the caller to the
                # existing stream tail instead.
                await db.rollback()
                if last_event_id and last_event_id != "0-0":
                    return last_event_id
                redis_stream = RedisStreamService()
                return await redis_stream.get_last_id(str(run_id))

            # Claim the DB row before reserving the tenant slot.  If two
            # requests race, only the claimant may acquire/release the slot;
            # the losing request must never remove capacity from the winner.
            slot_acquired = await self._acquire_tenant_slot(
                tenant_id=tenant_id,
                tenant_run_limit=tenant_run_limit,
                run_id=run_id,
            )
            await db.commit()
        except Exception:
            await db.rollback()
            if slot_acquired:
                await self._release_tenant_slot(
                    tenant_id=tenant_id,
                    run_id=run_id,
                )
            raise

        async def rollback_committed_resume_claim(*, failure_stage: str) -> bool:
            """Return a committed, not-yet-enqueued resume to review waiting."""

            rolled_back = False
            try:
                rolled_back = await RunService.rollback_resume_transition(
                    db=db,
                    run_id=run_id,
                    execution_segment_id=request.execution_segment_id,
                )
                if rolled_back:
                    await db.commit()
            except Exception as rollback_exc:
                await db.rollback()
                logger.error(
                    f"[resume] additionally failed to roll back run {run_id} "
                    f"after {failure_stage}: {type(rollback_exc).__name__}: "
                    f"{rollback_exc}"
                )
                return False

            if not rolled_back:
                return False

            try:
                await run_control_service.set_status(
                    str(run_id), RunStatus.INTERRUPT_WAITING.value
                )
            except Exception as mirror_exc:
                logger.warning(
                    f"[resume] failed to mirror rollback for run {run_id}: "
                    f"{mirror_exc}"
                )
            if slot_acquired:
                await self._release_tenant_slot(
                    tenant_id=tenant_id,
                    run_id=run_id,
                )
            return True

        try:
            await run_control_service.set_status(
                str(run_id), RunStatus.PENDING.value
            )
            await run_control_service.clear_cancel(str(run_id))
        except Exception as exc:
            logger.error(
                f"[resume] pre-enqueue Redis bookkeeping failed for run {run_id}: "
                f"{type(exc).__name__}: {exc}; rolling back resume claim"
            )
            await rollback_committed_resume_claim(
                failure_stage="pre-enqueue Redis bookkeeping"
            )
            raise

        try:
            await global_redis.lpush(QUEUE_NAME, request.model_dump_json())
        except Exception as exc:
            logger.error(
                f"[resume] lpush failed for run {run_id}: "
                f"{type(exc).__name__}: {exc}; rolling back resume claim"
            )
            # Only the request that successfully reverted the pending row still
            # owns the slot. If a worker won an ambiguous enqueue race, its
            # finalizer remains responsible for releasing it.
            await rollback_committed_resume_claim(failure_stage="queue enqueue")
            raise
        logger.info(f"Enqueued resume for run {run_id}")

        # Prefer the caller-provided cursor. Otherwise resume from the current
        # tail so the client only receives events produced after re-enqueue.
        if last_event_id and last_event_id != "0-0":
            return last_event_id
        redis_stream = RedisStreamService()
        return await redis_stream.get_last_id(str(run_id))

    # -- SSE stream --

    async def stream_events(
        self,
        run_id: UUID,
        last_id: str = "0-0",
        heartbeat_interval: int = HEARTBEAT_INTERVAL,
        after_order: int = 0,
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Yield run events from Redis Stream until `stream_end` is observed."""
        redis_stream = RedisStreamService()
        try:
            async for event in redis_stream.stream_events(
                str(run_id),
                last_id=last_id,
                heartbeat_interval=heartbeat_interval,
            ):
                # Both `stream_end` (true terminal) and `stream_paused` (interrupt
                # pause) close THIS SSE response, but they are distinct events so
                # the consumer knows whether to finalize or wait-and-reconnect.
                if event.get("event") in ("stream_end", "stream_paused"):
                    try:
                        _order = int(event.get("order") or 0)
                    except (TypeError, ValueError):
                        _order = 0
                    # A reconnect (after_order>0) replays the Redis backlog from
                    # 0-0, and that backlog contains the stream_paused/stream_end
                    # of every EARLIER pause. Those are historical — already
                    # applied by the client (0 < order <= after_order) — and must
                    # NOT close the stream, or the replay stops at the FIRST old
                    # pause and never reaches the events the client missed after
                    # resuming (the "running-state stall" + reconnect storm; every
                    # multi-review run hit this). Skip them and keep replaying. A
                    # CURRENT pause/terminal is either the synthetic status-
                    # fallback signal (order 0) or a genuinely new one
                    # (order > after_order): yield it and close.
                    if 0 < _order <= after_order:
                        continue
                    yield event
                    break
                # A1.3 (review fix): a REVIVED (review_abandoned→PENDING) run
                # still carries the old abandonment `error` event in its stream
                # backlog. `error` is order-exempt (always delivered), so a
                # reconnect would replay that stale error → onError → reconnect
                # storm / false failure on a now-LIVE run. Skip historical
                # errors (order <= after_order); fresh errors (order=0 synthetic
                # or order > after_order) still deliver.
                if event.get("event") == "error":
                    try:
                        _err_order = int(event.get("order") or 0)
                    except (TypeError, ValueError):
                        _err_order = 0
                    if 0 < _err_order <= after_order:
                        continue
                yield event
        finally:
            await redis_stream.close()

    async def get_run_status(
        self,
        db: AsyncSession,
        *,
        run_id: UUID,
        user_id: UUID,
    ) -> Dict[str, Any]:
        """Return a serialized run status view for an owned run."""
        run: Optional[Run] = await RunService.get_by_id(db, run_id, user_id=user_id)
        if run is None:
            raise RunNotFound(f"Run {run_id} not found")

        activity = await RunService.get_run_activity_view(db, run=run)
        code_design = RunService.get_code_design_metadata(run)
        return {
            "run_id": str(run.id),
            "session_id": str(run.session_id),
            "status": run.status,
            "stop_reason": run.stop_reason,
            "error_message": sanitize_runtime_identity_text(run.error_message),
            "ended_at": run.ended_at.isoformat() if run.ended_at else None,
            "release_attestation": public_run_attestation(run.release_attestation),
            "code_design": code_design.model_dump(mode="json")
            if code_design
            else None,
            **activity,
        }


# Orchestrator singleton shared by browser routes and the external API.
run_orchestrator = RunOrchestrator()
