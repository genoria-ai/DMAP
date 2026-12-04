"""Finalization logic for the terminal stage of a `Run`.

Core responsibilities:
1. `flush_run_artifacts()`: compare session object-storage changes, upsert them
   into the database, and return `ArtifactRef` values.
2. `finalize_run()`: write the final `RunStatus` to Postgres and the Redis mirror.
3. `emit_stream_end()`: delegate terminal `stream_end` emission to `EventProducer`.

The class also maintains a per-`Run` baseline for incremental artifact diffs.
"""

from __future__ import annotations

import asyncio
import uuid
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional

from loguru import logger
from sqlalchemy import update

from contracts.enums import RunStatus
from infra.artifact_repo import (
    ArtifactMetadataBinding,
    ArtifactRef,
    attach_object_sha256,
    bind_run_artifact_metadata,
    diff_objects,
    list_run_artifacts,
    list_session_objects,
    to_artifact_ref,
    upsert_artifacts_for_run,
)
from infra.database import async_session
from infra.redis import global_redis
from infra.run_concurrency import release_concurrent_run
from models.run import Run

from agent_worker.alphatool_handoff import (
    latest_approved_alphatool_build,
    load_automation_terminal_endpoint,
)
from agent_worker.event_producer import EventProducer
from agent_worker.usage_collector import RunUsageAccumulator


_WORKSPACE_PREFIXES = (
    "/home/user/bucket/",
    "home/user/bucket/",
    "/home/user/workspace/",
    "home/user/workspace/",
)


def _session_relative_reviewed_artifact_path(value: Any) -> str:
    """Return a reviewed path relative to the mounted session workspace.

    Runtime lineage legitimately uses either ``/home/user/bucket/...`` or a
    workspace-relative path.  Unknown absolute paths are rejected instead of
    being reinterpreted as object-storage keys.
    """

    path = str(value or "").strip().replace("\\", "/")
    for prefix in _WORKSPACE_PREFIXES:
        if path.startswith(prefix):
            path = path[len(prefix) :]
            break
    if path.startswith("/"):
        raise ValueError("reviewed artifact path is outside the session workspace")
    if path == "skills" or path.startswith("skills/"):
        raise ValueError("reviewed artifact path points to an installed Skill resource")
    return path


def _todo_context(todo: Mapping[str, Any]) -> Mapping[str, Any]:
    context = todo.get("context")
    return context if isinstance(context, Mapping) else {}


def _todo_value(todo: Mapping[str, Any], key: str) -> Any:
    value = todo.get(key)
    if value not in (None, ""):
        return value
    return _todo_context(todo).get(key)


def _requests_terminal_endpoint(
    state: Mapping[str, Any],
    *,
    workflow: str,
    stage_skill: str,
) -> bool:
    return any(
        isinstance(todo, Mapping)
        and str(todo.get("status") or "").strip().lower() != "superseded"
        and str(_todo_value(todo, "workflow") or "").strip() == workflow
        and str(_todo_context(todo).get("target_output_skill") or "").strip()
        == stage_skill
        for todo in state.get("todos") or []
    )


def _reviewed_runtime_artifact_identities(
    state: Mapping[str, Any],
    *,
    source_todo_id: str,
    review_tool_call_id: str,
) -> set[tuple[str, str, str]]:
    """Return exact role-bearing refs exposed to the approved review card."""

    matches: list[Mapping[str, Any]] = []
    for step in state.get("steps") or []:
        if (
            not isinstance(step, Mapping)
            or str(step.get("todo_id") or "") != source_todo_id
        ):
            continue
        for run in step.get("tool_runs") or []:
            if (
                isinstance(run, Mapping)
                and str(run.get("id") or "") == review_tool_call_id
                and run.get("name") == "request_expert_review"
                and run.get("status") == "done"
            ):
                matches.append(run)
    if len(matches) != 1:
        raise ValueError("approved terminal review evidence is ambiguous or unavailable")

    review_input = matches[0].get("input")
    review_input = review_input if isinstance(review_input, Mapping) else {}
    data = review_input.get("data")
    data = data if isinstance(data, Mapping) else {}
    runtime_evidence = data.get("runtime_evidence")
    runtime_evidence = (
        runtime_evidence if isinstance(runtime_evidence, Mapping) else {}
    )
    refs = runtime_evidence.get("verifiable_artifacts")
    if not isinstance(refs, list):
        raise ValueError("approved terminal review has no verifiable artifact evidence")

    identities: set[tuple[str, str, str]] = set()
    for ref in refs:
        if not isinstance(ref, Mapping):
            continue
        role = str(ref.get("role") or "").strip().lower()
        checksum = str(ref.get("sha256") or "").strip().lower()
        if not role:
            continue
        identities.add(
            (
                _session_relative_reviewed_artifact_path(ref.get("path")),
                checksum,
                role,
            )
        )
    return identities


class RunFinalizer:
    """Own artifact diffing and terminal persistence for one `Run`."""

    def __init__(
        self,
        *,
        run_id: uuid.UUID,
        session_id: uuid.UUID,
        user_id: str,
        tenant_id: Optional[str],
        producer: EventProducer,
        usage_accumulator: Optional[RunUsageAccumulator] = None,
    ) -> None:
        self.run_id = run_id
        self.session_id = session_id
        self.user_id = user_id
        self.tenant_id = tenant_id
        self.producer = producer
        self.usage = usage_accumulator

        self._baseline_objects: Dict[str, dict] = {}
        self._cached_artifacts: List[ArtifactRef] = []
        self._session_id_str = str(session_id)

    async def capture_baseline(self) -> None:
        """Capture the current session workspace before execution begins."""
        try:
            self._baseline_objects = await asyncio.to_thread(
                list_session_objects,
                self.user_id,
                self._session_id_str,
            )
        except Exception as e:
            logger.warning(f"Failed to capture baseline workspace objects: {e}")
            self._baseline_objects = {}

    async def flush_run_artifacts(self) -> List[ArtifactRef]:
        """Synchronize changed workspace files into this `Run`'s artifact records.

        Returns:
            List[ArtifactRef]: Cached artifact view reused by the frontend and
            message payloads. On synchronization failure, returns the most recent
            successful cached result.
        """
        try:
            after_objects = await asyncio.to_thread(
                list_session_objects,
                self.user_id,
                self._session_id_str,
            )
        except Exception as e:
            logger.warning(f"Failed to list workspace objects for artifacts: {e}")
            return self._cached_artifacts

        changed = diff_objects(self._baseline_objects, after_objects)

        if changed:
            try:
                changed = await asyncio.to_thread(attach_object_sha256, changed)
            except Exception as e:
                # Never publish an ETag under the checksum field.  A later
                # flush retries SHA-256 hydration because the successful
                # baseline is intentionally not advanced here.
                logger.warning(
                    f"Failed to derive SHA-256 metadata for run {self.run_id}: {e}"
                )
                return self._cached_artifacts

        try:
            async with async_session() as db:
                if changed:
                    await upsert_artifacts_for_run(
                        db,
                        session_id=self.session_id,
                        run_id=self.run_id,
                        objects=changed,
                    )
                    await db.commit()

                run_artifacts = await list_run_artifacts(db, self.run_id)

            self._cached_artifacts = [
                to_artifact_ref(
                    artifact,
                    user_id=self.user_id,
                    session_id=self._session_id_str,
                )
                for artifact in run_artifacts
            ]
            self._baseline_objects = after_objects
        except Exception as e:
            logger.warning(
                f"Failed to persist/query artifacts for run {self.run_id}: {e}"
            )
        return self._cached_artifacts

    async def persist_trusted_artifact_metadata(
        self,
        state: Mapping[str, Any],
    ) -> int:
        """Bind reviewed terminal lineage to exact persisted artifact bytes.

        This is deliberately a second phase after workspace synchronization.
        The approved Skill-owned handoff supplies semantics, while the Run
        artifact row supplies the independently derived checksum and size.  A
        mismatch raises and therefore prevents a false ``COMPLETED`` status.
        """

        endpoint = load_automation_terminal_endpoint()
        if endpoint is None:
            return 0
        build = latest_approved_alphatool_build(state)
        if build is None:
            if _requests_terminal_endpoint(
                state,
                workflow=endpoint.workflow,
                stage_skill=endpoint.stage_skill,
            ):
                raise ValueError(
                    "terminal artifact metadata requires an exact approved build"
                )
            return 0

        todos = {
            str(todo.get("id") or ""): todo
            for todo in state.get("todos") or []
            if isinstance(todo, Mapping) and str(todo.get("id") or "")
        }
        source_todo = todos.get(build.source_todo_id)
        if source_todo is None:
            raise ValueError("approved terminal artifact Todo is unavailable")
        artifact_stage = str(_todo_value(source_todo, "stage") or "").strip()
        if not artifact_stage:
            raise ValueError("approved terminal artifact stage is unavailable")
        validation_status = str(
            _todo_value(source_todo, "validation_status") or ""
        ).strip() or None
        reviewed_identities = _reviewed_runtime_artifact_identities(
            state,
            source_todo_id=build.source_todo_id,
            review_tool_call_id=build.review_tool_call_id,
        )

        bindings: list[ArtifactMetadataBinding] = []
        required_role_count = 0
        for artifact in build.handoff_artifacts:
            role = str(artifact.get("role") or "").strip().lower()
            if not role:
                continue
            if role == endpoint.required_artifact_role:
                required_role_count += 1
            size_bytes = artifact.get("size_bytes")
            relative_path = _session_relative_reviewed_artifact_path(
                artifact.get("path")
            )
            identity = (
                relative_path,
                str(artifact.get("sha256") or "").strip().lower(),
                role,
            )
            if identity not in reviewed_identities:
                raise ValueError(
                    "terminal artifact lineage is not bound to review evidence: "
                    + relative_path
                )
            bindings.append(
                ArtifactMetadataBinding(
                    key=relative_path,
                    checksum=str(artifact.get("sha256") or ""),
                    artifact_role=role,
                    artifact_stage=artifact_stage,
                    size_bytes=size_bytes,
                    validation_status=validation_status,
                    source_tool=endpoint.stage_skill,
                )
            )
        if required_role_count != 1:
            raise ValueError(
                "approved terminal handoff must contain exactly one required artifact"
            )

        async with async_session() as db:
            bound = await bind_run_artifact_metadata(
                db,
                session_id=self.session_id,
                run_id=self.run_id,
                user_id=self.user_id,
                bindings=bindings,
            )
            if bound != len(bindings):
                raise ValueError("reviewed terminal artifact metadata binding was partial")
            await db.commit()
        return bound

    async def finalize_run(
        self,
        status: RunStatus,
        *,
        stop_reason: Optional[str] = None,
        error_message: Optional[str] = None,
        ended: bool = True,
        biosafety_snapshot: Optional[dict] = None,
        artifact_state: Optional[Mapping[str, Any]] = None,
    ) -> None:
        """Persist the terminal or waiting state of the run.

        Args:
            status: New lifecycle status to persist.
            stop_reason: Optional stop reason recorded for cancellations.
            error_message: Optional terminal error text.
            ended: Whether to stamp `ended_at`. Interrupt waiting states keep
                the run open, but still flush the completed execution segment.
            biosafety_snapshot: Complete state.biosafety snapshot at termination.
                Only non-empty values are written so intermediate states such as
                interrupt_waiting cannot overwrite a newer snapshot.
            artifact_state: Final graph state used to bind exact reviewed
                terminal artifact semantics before a successful status is
                persisted. Ignored for non-completed states.
        """
        if status == RunStatus.COMPLETED and artifact_state is not None:
            await self.persist_trusted_artifact_metadata(artifact_state)

        async with async_session() as db:
            values = {"status": status.value}
            if ended:
                values["ended_at"] = datetime.now(timezone.utc)
            if stop_reason:
                values["stop_reason"] = stop_reason
            if error_message:
                values["error_message"] = error_message
            if biosafety_snapshot is not None:
                values["biosafety_snapshot"] = biosafety_snapshot

            stmt = update(Run).where(Run.id == self.run_id).values(**values)
            await db.execute(stmt)
            await db.commit()

        # Redis mirror for API-side status fallback
        status_key = f"run:status:{self.run_id}"
        await global_redis.set(status_key, status.value, ex=60 * 60 * 24)

        if self.tenant_id and status.value not in {
            RunStatus.PENDING.value,
            RunStatus.RUNNING.value,
            RunStatus.CANCELLING.value,
        }:
            await release_concurrent_run(self.tenant_id, str(self.run_id))

        # Every graph segment ends at either an interrupt or a terminal state.
        # Flush synchronously before the caller emits stream_paused/stream_end,
        # so a resume cannot overwrite/drop the prior segment and final usage is
        # already cumulative when serialized into the terminal event.
        if self.usage is not None:
            await self.usage.flush_to_db()

    async def record_release_attestation(self, attestation: dict) -> Optional[dict]:
        """Persist one immutable worker/sandbox attestation for this run.

        A resumed run can execute on a different worker, so the locked row
        keeps an append-only ``segments`` list while mirroring the newest
        segment at the top level for simple API consumers. Duplicate delivery
        of the same stable queue-segment identity is idempotent.
        """

        if not isinstance(attestation, dict):
            return None
        async with async_session() as db:
            run = await db.get(Run, self.run_id, with_for_update=True)
            if run is None:
                logger.warning(
                    f"[release_attestation] run {self.run_id} disappeared before persistence"
                )
                return None
            existing = run.release_attestation
            current = deepcopy(existing) if isinstance(existing, dict) else {}
            prior_segments = current.get("segments")
            raw_segments = prior_segments if isinstance(prior_segments, list) else []
            segments = [
                deepcopy(item)
                for item in raw_segments
                if isinstance(item, dict)
            ]
            identity = str(attestation.get("attestation_id") or "")
            if not identity:
                logger.warning(
                    f"[release_attestation] segment for run {self.run_id} has no identity"
                )
                return None
            expected_identity = str(getattr(run, "execution_segment_id", None) or "")
            if identity != expected_identity:
                logger.warning(
                    f"[release_attestation] segment identity mismatch for run {self.run_id}"
                )
                return None
            if any(
                str(item.get("attestation_id") or "") == identity
                for item in segments
            ):
                # Duplicate delivery of the same queue segment is idempotent:
                # preserve and return the already-current aggregate instead of
                # replacing its top-level mirror with an older retry.
                return deepcopy(current)
            segments.append(deepcopy(attestation))
            merged = deepcopy(attestation)
            # A paper workflow has a small, bounded number of review resumes.
            # Never silently discard the initial fresh segment: doing so makes
            # the evidence internally unverifiable and contradicts the public
            # first-segment invariant.
            merged["segments"] = segments
            run.release_attestation = merged
            await db.commit()
            return deepcopy(merged)

    async def emit_stream_end(self, reason: str = "completed") -> None:
        """Emit the final `stream_end` event and expire the Redis stream."""
        payload: Dict[str, object] = {"reason": reason}
        if self.usage is not None:
            try:
                payload["usage"] = self.usage.to_summary_dict()
            except Exception as e:
                logger.warning(f"[run_finalizer] build usage summary failed: {e}")

        # Use a richer payload than the low-level producer helper so the UI can
        # read final usage without an extra database round-trip.
        await self.producer.emit("stream_end", payload)
        await global_redis.expire(self.producer.stream_key, 7200)

    async def emit_stream_paused(self) -> None:
        """Emit a `stream_paused` event when the run pauses at an interrupt.

        Distinct from `stream_end` (true terminal) so the SSE consumer can tell
        "paused, will resume" from "done, finalize" — this is the signal that
        lets the frontend show the review card WITHOUT treating the run as over.

        Sets a GENEROUS Redis TTL (not the 2h of `stream_end`): the run may resume
        and append more events onto the same key, and `EventProducer.seed_seq_from_
        stream` reads this stream back to keep `order` monotonic across resume, so
        the TTL must comfortably exceed any human review latency (A1.1: aligned
        with RUN_INTERRUPT_WAITING_GRACE_SECONDS, default 30 days). This
        bounds the Redis stream-key leak from a review card the user never answers —
        without it (and since orphan recovery historically skipped INTERRUPT_WAITING)
        the key persisted forever. Each pause/resume/finalize re-sets an appropriate
        TTL.
        """
        await self.producer.emit("stream_paused", {"reason": "interrupt_waiting"})
        try:
            from infra.config import settings

            # The stream must survive at least as long as the run is still resumable —
            # i.e. the INTERRUPT_WAITING orphan-recovery grace. If the stream expired
            # first, a review answered after expiry would read an empty stream on
            # resume, seed_seq_from_stream would restart order at 0, and the reconnect
            # filter would drop every post-resume event. Floor the TTL at that grace.
            ttl = max(
                3600,
                int(settings.RUN_PAUSED_STREAM_TTL_SECONDS),
                int(settings.RUN_INTERRUPT_WAITING_GRACE_SECONDS),
            )
        except Exception:
            ttl = 604800  # 7d
        try:
            await global_redis.expire(self.producer.stream_key, ttl)
        except Exception as e:  # best-effort; TTL bookkeeping must not break a pause
            logger.warning(f"[run_finalizer] set paused-stream TTL failed: {e}")
