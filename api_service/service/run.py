"""Database-access helpers for `Run` records."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional, Any
from uuid import UUID, uuid4

from sqlalchemy import func, update
from sqlmodel import select
from sqlalchemy.ext.asyncio import AsyncSession

from contracts.code_design import ArtifactBundle, RunCodeDesignMetadata
from contracts.enums import RunStatus
from contracts.events import sanitize_runtime_identity_text
from models.run import Run
from models.run_event import RunEvent
from infra.config import settings


class RunService:
    """Query and update `Run` rows without HTTP-layer semantics."""

    TERMINAL_STATUSES = RunStatus.terminal_statuses()
    ACTIVE_STATUSES = {
        RunStatus.PENDING.value,
        RunStatus.RUNNING.value,
        RunStatus.CANCELLING.value,
    }
    SIDEBAR_TRACKED_STATUSES = ACTIVE_STATUSES | {
        RunStatus.INTERRUPT_WAITING.value,
        RunStatus.FAILED.value,
        RunStatus.CANCELLED.value,
    }

    @staticmethod
    def is_terminal(status: str | None) -> bool:
        """Return whether a status string represents a terminal run state."""
        if not status:
            return False
        try:
            return RunStatus(status).is_terminal
        except ValueError:
            return False

    @staticmethod
    async def get_by_id(
        db: AsyncSession,
        run_id: UUID,
        user_id: Optional[UUID] = None,
    ) -> Optional[Run]:
        """Fetch a run, optionally enforcing user ownership."""
        conditions = [Run.id == run_id, Run.is_deleted.is_(False)]
        if user_id is not None:
            conditions.append(Run.user_id == user_id)
        stmt = select(Run).where(*conditions)
        result = await db.execute(stmt)
        return result.scalars().first()

    @staticmethod
    async def get_owned_run(
        db: AsyncSession, run_id: UUID, session_id: UUID, user_id: UUID
    ) -> Optional[Run]:
        """Fetch a run with both session and user ownership checks."""
        stmt = select(Run).where(
            Run.id == run_id,
            Run.session_id == session_id,
            Run.user_id == user_id,
            Run.is_deleted.is_(False),
        )
        result = await db.execute(stmt)
        return result.scalars().first()

    @staticmethod
    async def create_run(
        db: AsyncSession,
        *,
        session_id: UUID,
        user_id: UUID,
        status: str = RunStatus.PENDING.value,
        code_design: RunCodeDesignMetadata | dict[str, Any] | None = None,
        execution_segment_id: UUID | None = None,
    ) -> Run:
        """Create a new run row."""
        code_design = RunService.normalize_code_design_metadata(code_design)
        run = Run(
            session_id=session_id,
            user_id=user_id,
            status=status,
            execution_segment_id=execution_segment_id or uuid4(),
            code_design_workflow_id=code_design.workflow_id
            if code_design
            else None,
            code_design_stage=code_design.stage.value if code_design else None,
            code_design_run_kind=code_design.run_kind.value if code_design else None,
            code_design_parent_run_id=code_design.parent_run_id
            if code_design
            else None,
            code_design_input_manifest=(
                code_design.input_manifest.model_dump(mode="json")
                if code_design and code_design.input_manifest
                else None
            ),
            code_design_output_bundle=(
                code_design.output_bundle.model_dump(mode="json")
                if code_design and code_design.output_bundle
                else None
            ),
        )
        db.add(run)
        await db.flush()
        return run

    @staticmethod
    def normalize_code_design_metadata(
        code_design: RunCodeDesignMetadata | dict[str, Any] | None,
    ) -> RunCodeDesignMetadata | None:
        """Normalize optional code-design metadata for persistence/queue use."""

        if code_design is None:
            return None
        if isinstance(code_design, RunCodeDesignMetadata):
            return code_design
        return RunCodeDesignMetadata.model_validate(code_design)

    @staticmethod
    def get_code_design_metadata(run: Run) -> RunCodeDesignMetadata | None:
        """Rebuild the persisted code-design linkage for one run."""

        workflow_id = getattr(run, "code_design_workflow_id", None)
        if not workflow_id:
            return None

        payload: dict[str, Any] = {
            "workflow_id": workflow_id,
            "stage": getattr(run, "code_design_stage", None),
            "run_kind": getattr(run, "code_design_run_kind", None),
            "parent_run_id": getattr(run, "code_design_parent_run_id", None),
            "input_manifest": getattr(run, "code_design_input_manifest", None),
            "output_bundle": getattr(run, "code_design_output_bundle", None),
        }
        return RunCodeDesignMetadata.model_validate(payload)

    @staticmethod
    async def update_code_design_output_bundle(
        db: AsyncSession,
        *,
        run_id: UUID,
        output_bundle: ArtifactBundle | dict[str, Any],
    ) -> Optional[Run]:
        """Attach or replace the code-design output bundle for a run."""

        bundle = (
            output_bundle
            if isinstance(output_bundle, ArtifactBundle)
            else ArtifactBundle.model_validate(output_bundle)
        )
        run = await RunService.get_by_id(db, run_id)
        if not run:
            return None

        metadata = RunService.get_code_design_metadata(run)
        if metadata is None:
            raise ValueError("run has no code-design metadata")
        else:
            if metadata.workflow_id != bundle.workflow_id:
                raise ValueError("output_bundle.workflow_id must match run metadata")
            if metadata.stage != bundle.stage:
                raise ValueError("output_bundle.stage must match run metadata")

        run.code_design_output_bundle = bundle.model_dump(mode="json")
        await db.flush()
        return run

    @staticmethod
    async def get_active_run_for_session(
        db: AsyncSession,
        *,
        session_id: UUID,
        user_id: UUID,
    ) -> Optional[Run]:
        """Return the newest non-terminal active run for one session.

        `interrupt_waiting` is excluded on purpose: that state is recoverable
        but not actively executing, so the browser can still decide whether to
        create a new run or resume explicitly.
        """
        stmt = (
            select(Run)
            .where(
                Run.session_id == session_id,
                Run.user_id == user_id,
                Run.is_deleted.is_(False),
                Run.status.in_(RunService.ACTIVE_STATUSES),
            )
            .order_by(Run.created_at.desc())
            .limit(1)
        )
        result = await db.execute(stmt)
        return result.scalars().first()

    @staticmethod
    async def update_status(
        db: AsyncSession,
        *,
        run_id: UUID,
        status: str,
        stop_reason: Optional[str] = None,
        stopped_by: Optional[UUID] = None,
        error_message: Optional[str] = None,
        ended: bool = False,
        revive: bool = False,
    ) -> Optional[Run]:
        """Update run status and optional terminal metadata.

        Terminal rows are immutable except for idempotent writes to the same
        status, which prevents stop/resume races from reviving completed runs.
        A1.3 `revive=True` is the explicit exception: review_abandoned runs are
        allowed back to PENDING (their interrupt is still pending in the
        LangGraph checkpoint), clearing the abandonment metadata.
        """
        run = await RunService.get_by_id(db, run_id)
        if not run:
            return None

        if RunService.is_terminal(run.status) and run.status != status and not revive:
            return run

        run.status = status
        if revive:
            run.stop_reason = None
            run.error_message = None
            run.ended_at = None

        if stop_reason is not None:
            run.stop_reason = stop_reason
        if stopped_by is not None:
            run.stopped_by = stopped_by
        if error_message is not None:
            run.error_message = error_message
        if ended:
            run.ended_at = datetime.now(timezone.utc)

        await db.flush()
        return run

    @staticmethod
    async def claim_resume_transition(
        db: AsyncSession,
        *,
        run_id: UUID,
        execution_segment_id: UUID,
        revive: bool = False,
    ) -> bool:
        """Atomically claim a resumable run for one enqueue attempt.

        A resume request can be duplicated by a double-click or by an SSE
        reconnect.  The earlier read-then-write sequence allowed two API
        workers to observe ``interrupt_waiting`` and enqueue two checkpoint
        continuations.  This conditional UPDATE is the ownership boundary:
        exactly one transaction can move the row to ``pending``.

        ``AsyncSession`` is deliberately typed here, but the small fallback is
        useful for lightweight service tests that provide only the older fake
        DB surface.  Production sessions always take the atomic SQL path.
        """
        resumable_statuses = [RunStatus.INTERRUPT_WAITING.value]
        if revive:
            resumable_statuses.append(RunStatus.FAILED.value)

        values: dict[str, Any] = {
            "status": RunStatus.PENDING.value,
            "execution_segment_id": execution_segment_id,
        }
        if revive:
            values.update(
                {
                    "stop_reason": None,
                    "error_message": None,
                    "ended_at": None,
                }
            )

        if not hasattr(db, "execute"):
            # Compatibility for isolated unit-test fakes; real DB sessions use
            # the compare-and-set statement below.
            run = await RunService.update_status(
                db,
                run_id=run_id,
                status=RunStatus.PENDING.value,
                revive=revive,
            )
            if run is not None:
                run.execution_segment_id = execution_segment_id
            return True

        result = await db.execute(
            update(Run)
            .where(Run.id == run_id, Run.status.in_(resumable_statuses))
            .values(**values)
        )
        return bool(result.rowcount == 1)

    @staticmethod
    async def rollback_resume_transition(
        db: AsyncSession,
        *,
        run_id: UUID,
        execution_segment_id: UUID,
    ) -> bool:
        """Conditionally return a failed resume enqueue to ``interrupt_waiting``.

        The resume CAS is committed before the Redis enqueue so a worker can
        safely claim the request.  If enqueue then fails, only a row that is
        still ``pending`` may be rolled back: a zero-row update means a worker
        (or another lifecycle transition) already moved it on, so the caller
        must not release that run's tenant slot or overwrite its state.
        """
        if not hasattr(db, "execute"):
            # Compatibility for small service-test fakes. Production sessions
            # always use the conditional SQL update below.
            run = await RunService.get_by_id(db, run_id)
            if (
                run is None
                or run.status != RunStatus.PENDING.value
                or getattr(run, "execution_segment_id", None) != execution_segment_id
            ):
                return False
            run.status = RunStatus.INTERRUPT_WAITING.value
            await db.flush()
            return True

        result = await db.execute(
            update(Run)
            .where(
                Run.id == run_id,
                Run.status == RunStatus.PENDING.value,
                Run.execution_segment_id == execution_segment_id,
            )
            .values(
                status=RunStatus.INTERRUPT_WAITING.value,
                # A failed re-enqueue is resumable again; stale abandonment
                # metadata must not make the card look terminal.
                stop_reason=None,
                error_message=None,
                ended_at=None,
            )
        )
        return bool(result.rowcount == 1)

    @staticmethod
    def _derive_activity_view(
        run: Run,
        *,
        last_event_at: datetime | None = None,
    ) -> dict[str, Any]:
        """Build a user-facing activity snapshot for one run.

        This is a derived view: it does not mutate the persisted `Run.status`,
        but it lets API/UI distinguish queued, actively running, review-waiting,
        and long-silent/stuck runs.
        """

        now = datetime.now(timezone.utc)
        last_activity_at = (
            last_event_at
            or run.updated_at
            or run.started_at
            or run.created_at
        )
        seconds_since_activity = max(
            0,
            int((now - last_activity_at).total_seconds()),
        )
        is_stalled = (
            run.status in {RunStatus.RUNNING.value, RunStatus.CANCELLING.value}
            and seconds_since_activity >= settings.RUN_STALLED_NO_EVENT_SECONDS
        )

        activity_state = "idle"
        activity_label = None
        status_message = None

        if run.status == RunStatus.INTERRUPT_WAITING.value:
            activity_state = "review"
            activity_label = "Waiting for review"
            status_message = "This task is waiting for your confirmation or additional information."
        elif run.status == RunStatus.PENDING.value:
            activity_state = "queued"
            activity_label = "Queued"
            status_message = "This task is queued and waiting for a worker to begin execution."
        elif run.status == RunStatus.RUNNING.value:
            activity_state = "running"
            activity_label = "Running"
            status_message = (
                "This task has not produced a new event for an extended period. "
                "It may be running slowly; refresh shortly for the latest status."
                if is_stalled
                else "This task is running."
            )
        elif run.status == RunStatus.CANCELLING.value:
            activity_state = "cancelling"
            activity_label = "Stopping"
            status_message = (
                "The stop request was sent, but this task has not produced a new event "
                "for an extended period. Refresh shortly for the latest status."
                if is_stalled
                else "This task is stopping."
            )
        elif run.status == RunStatus.FAILED.value:
            activity_state = "failed"
            activity_label = "Failed"
            status_message = sanitize_runtime_identity_text(run.error_message) or (
                "This task failed. Review the failed step and audit log for details."
            )
        elif run.status == RunStatus.CANCELLED.value:
            activity_state = "cancelled"
            activity_label = "Cancelled"
            status_message = "This task was cancelled."

        return {
            "active_run_id": str(run.id),
            "active_run_status": run.status,
            "activity_state": activity_state,
            "activity_label": activity_label,
            "status_message": status_message,
            "last_event_at": last_event_at.isoformat() if last_event_at else None,
            "last_activity_at": last_activity_at.isoformat()
            if last_activity_at
            else None,
            "seconds_since_activity": seconds_since_activity,
            "is_stalled": is_stalled,
            "stale_after_seconds": settings.RUN_STALLED_NO_EVENT_SECONDS,
        }

    @staticmethod
    async def get_run_activity_view(
        db: AsyncSession,
        *,
        run: Run,
    ) -> dict[str, Any]:
        """Return the derived activity snapshot for one run."""

        last_event_stmt = select(func.max(RunEvent.created_at)).where(
            RunEvent.run_id == run.id
        )
        last_event_at = (await db.execute(last_event_stmt)).scalar_one_or_none()
        return RunService._derive_activity_view(run, last_event_at=last_event_at)

    @staticmethod
    async def list_session_activity_views(
        db: AsyncSession,
        *,
        session_ids: list[UUID],
        user_id: UUID,
    ) -> dict[UUID, dict[str, Any]]:
        """Return newest tracked run activity snapshots for sidebar sessions."""

        if not session_ids:
            return {}

        stmt = (
            select(Run)
            .where(
                Run.session_id.in_(session_ids),
                Run.user_id == user_id,
                Run.is_deleted.is_(False),
                Run.status.in_(RunService.SIDEBAR_TRACKED_STATUSES),
            )
            .order_by(Run.created_at.desc(), Run.id.desc())
        )
        rows = (await db.execute(stmt)).scalars().all()

        newest_per_session: dict[UUID, Run] = {}
        for run in rows:
            if run.session_id not in newest_per_session:
                newest_per_session[run.session_id] = run

        if not newest_per_session:
            return {}

        run_ids = list(newest_per_session.values())
        last_event_stmt = (
            select(RunEvent.run_id, func.max(RunEvent.created_at))
            .where(RunEvent.run_id.in_([run.id for run in run_ids]))
            .group_by(RunEvent.run_id)
        )
        last_event_rows = (await db.execute(last_event_stmt)).all()
        last_event_by_run = {
            run_id: created_at for run_id, created_at in last_event_rows
        }

        return {
            session_id: RunService._derive_activity_view(
                run,
                last_event_at=last_event_by_run.get(run.id),
            )
            for session_id, run in newest_per_session.items()
        }

    @staticmethod
    async def get_session_activity_view(
        db: AsyncSession,
        *,
        session_id: UUID,
        user_id: UUID,
    ) -> dict[str, Any]:
        """Return the newest tracked run activity snapshot for a single session."""

        snapshots = await RunService.list_session_activity_views(
            db,
            session_ids=[session_id],
            user_id=user_id,
        )
        return snapshots.get(session_id, {})
