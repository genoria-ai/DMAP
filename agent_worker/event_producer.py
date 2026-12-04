"""Low-level event producer for Redis Streams and persisted history.

`EventDispatcher` decides which events to emit. This module only enriches event
metadata, writes to Redis, and persists replay-worthy events to Postgres.
"""

from __future__ import annotations

import json
import time
from contextvars import ContextVar, Token
from datetime import datetime, timezone
from typing import Any, Dict, Optional
from uuid import UUID


from contracts.events import normalize_agent_event
from infra.redis import global_redis
from infra.database import async_session
from models.run_event import RunEvent


STREAM_KEY_PREFIX = "stream:run:"


_ACTIVE_EVENT_PRODUCER: ContextVar["EventProducer | None"] = ContextVar(
    "active_event_producer",
    default=None,
)

# Ephemeral keepalive events that are NOT part of the replayable, monotonically
# ordered event sequence: they are SSE-exempt from the reconnect order filter
# (see `_order_exempt`) and are skipped from history persistence. They must NOT
# consume an `order` — otherwise the SEPARATE heartbeat producer created by
# `_run_with_heartbeat` advances the stream past the main dispatcher producer's
# `_seq`, and post-tool events then regress below the client's high-water mark and
# are silently dropped on reconnect. Emitted with `order=0`; the frontend ignores
# `order <= 0` when tracking its applied-order high-water mark.
#
# A1.2 (review fix): `review_expiring_soon` is emitted by orphan recovery with a
# FRESH producer (no seed_seq_from_stream), which would stamp order=1 and get
# dropped by the reconnect filter (0 < order <= after_order) — unreachable in the
# real scenarios (user offline when it fires; paused run has no live reader).
# Marking it ephemeral forces order=0: still persisted to RunEvent (not in the
# persistence-skip list), but never filtered by `0 < order`, so every
# reconnect/replay re-delivers it and the frontend setState is idempotent.
_EPHEMERAL_EVENT_TYPES = {"heartbeat", "review_expiring_soon"}


def _stream_key(run_id: str | UUID) -> str:
    """Build the Redis Stream key for a `Run`."""

    return f"{STREAM_KEY_PREFIX}{run_id}"


class EventProducer:
    """Write ordered events for one `Run` execution attempt."""

    def __init__(self, run_id: str | UUID) -> None:
        self.run_id = str(run_id)
        self.stream_key = _stream_key(run_id)
        self._seq = 0
        # Monotonic clock of the last time we bumped the run's activity
        # timestamp. Throttled so high-frequency events (tokens/heartbeats) do
        # not hammer the DB. 0.0 forces the first event to refresh.
        self._last_activity_bump = 0.0

    async def seed_seq_from_stream(self) -> int:
        """Continue `order` monotonically across a resume.

        A resume constructs a NEW producer whose `_seq` restarts at 0, so
        post-resume events would get `order=1,2,3…`. The reconnect SSE filter
        (`_sse_from_orchestrator`, after_order) then drops every event whose
        `order <= pre-interrupt max`, so all post-resume events vanish on a
        reconnect and only a full `/history` reload recovers. Seeding `_seq`
        from the last event already on this run's Redis stream keeps `order`
        monotonic across the whole run, making that filter correct. No-op for a
        fresh run (empty stream). Redis and Postgres are independent recovery
        sources; failure of one must never prevent consulting the other.
        """
        stream_ok = False
        db_ok = False
        errors: list[str] = []
        try:
            # Scan past order=0 ephemeral tails (for example a review-expiry
            # reminder) so Redis can still provide the positive high-water mark
            # when the database is temporarily unavailable.
            rows = await global_redis.xrevrange(self.stream_key, count=100)
            stream_ok = True
            for _, fields in rows:
                raw = fields.get("data")
                if raw:
                    last = json.loads(raw)
                    order = last.get("order")
                    if isinstance(order, int) and order > self._seq:
                        self._seq = order
        except Exception as e:
            from loguru import logger

            logger.warning(f"seed_seq_from_stream failed for {self.stream_key}: {e}")
            errors.append(f"redis:{type(e).__name__}")

        # The stream may have expired, and its tail is not authoritative when
        # ephemeral order=0 events exist. Always consult the persisted maximum,
        # even when Redis lookup itself failed.
        db_ok = await self._seed_seq_from_db()
        if not stream_ok and not db_ok:
            raise RuntimeError(
                "unable to recover event order from Redis or Postgres"
                + (f" ({', '.join(errors)})" if errors else "")
            )
        return self._seq

    async def _seed_seq_from_db(self) -> bool:
        """Read the maximum persisted t_run_event seq when the stream has expired."""
        try:
            from sqlalchemy import func, select

            from infra.database import async_session
            from models.run_event import RunEvent

            async with async_session() as db:
                result = await db.execute(
                    select(func.max(RunEvent.seq)).where(
                        RunEvent.run_id == UUID(self.run_id)
                    )
                )
                max_seq = result.scalar()
            if isinstance(max_seq, int) and max_seq > self._seq:
                self._seq = max_seq
            return True
        except Exception as e:
            from loguru import logger

            logger.warning(f"_seed_seq_from_db failed for {self.run_id}: {e}")
            return False

    async def emit(
        self,
        event_type: str,
        data: Dict[str, Any] | None = None,
        *,
        step_id: Optional[str] = None,
        step_index: Optional[int] = None,
        persist_required: bool = False,
    ) -> None:
        """Emit an event to Redis and optionally persist it for replay.

        Notes:
            `order` increases monotonically within one producer instance. A
            resumed `Run` creates a new producer, so the resume path calls
            `seed_seq_from_stream()` first to preserve monotonic order across
            resumes and prevent reconnect filtering from dropping events.
        """
        self._seq += 1
        # Capture the order before the first await. Cosmetic dispatcher tasks
        # may emit concurrently; reading ``self._seq`` again during persistence
        # can otherwise store event N with event N+1's database sequence.
        event_order = self._seq
        payload: Dict[str, Any] = {
            "event": event_type,
            "order": event_order,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "run_id": self.run_id,
        }
        if event_type in _EPHEMERAL_EVENT_TYPES:
            # Do NOT let an ephemeral keepalive consume a monotonic order (see
            # _EPHEMERAL_EVENT_TYPES). Roll back the increment and stamp order=0.
            self._seq -= 1
            event_order = 0
            payload["order"] = 0
        if step_id is not None:
            payload["step_id"] = step_id
        if step_index is not None:
            payload["step_index"] = step_index
        if data:
            payload.update(data)
        payload = normalize_agent_event(payload, run_id=self.run_id)

        await global_redis.xadd(
            self.stream_key,
            {"data": json.dumps(payload, default=str)},
        )

        # Every event, including heartbeat and token events, proves the run is
        # active. Refresh t_run.updated_at with throttling so orphan recovery and
        # idle detection never misclassify a streaming run, without writing every
        # high-frequency token event to the database.
        await self._refresh_run_activity()

        # Do not persist high-frequency transient events to Postgres; retain them
        # in Redis during the live stream while keeping replay volume bounded.
        if event_type in ["heartbeat", "msg_token", "tool_call_chunk", "summary"]:
            return

        # Persist replay-worthy events for history reconstruction.
        try:
            async with async_session() as db:
                event = RunEvent(
                    run_id=UUID(self.run_id),
                    event_type=event_type,
                    seq=event_order,
                    payload=payload,
                    created_at=datetime.now(timezone.utc),
                )
                if event_type in [
                    "tool_call_start",
                    "tool_call_end",
                ]:
                    tool_data = payload.get("tool", {})
                    event.tool_name = tool_data.get("name")
                    event.tool_status = tool_data.get("status")

                db.add(event)
                await db.commit()
        except Exception as e:
            # History persistence is best effort. Temporary replay-storage
            # failures must not prevent live execution from continuing.
            from loguru import logger

            logger.error(
                f"Failed to persist event {event_type} for run {self.run_id}: {e}"
            )
            if persist_required:
                raise RuntimeError(
                    f"required event persistence failed for {event_type}"
                ) from e

    async def _refresh_run_activity(self) -> None:
        """Throttled bump of ``t_run.updated_at`` to mark the run as active.

        ``t_run.updated_at`` otherwise only moves on status transitions, so a
        long streaming step (only tokens/heartbeats) looks idle to
        orphan-recovery / idle detection. We refresh it as events flow, but at
        most once per ``RUN_ACTIVITY_REFRESH_SECONDS`` so high-frequency tokens
        never hammer the DB. Best-effort: an activity write must never break a
        live run.
        """
        now_m = time.monotonic()
        try:
            from infra.config import settings

            interval = max(1, int(settings.RUN_ACTIVITY_REFRESH_SECONDS))
        except Exception:
            interval = 20
        if now_m - self._last_activity_bump < interval:
            return
        self._last_activity_bump = now_m
        try:
            from sqlalchemy import update

            from models.run import Run

            async with async_session() as db:
                await db.execute(
                    update(Run)
                    .where(Run.id == UUID(self.run_id))
                    .values(updated_at=datetime.now(timezone.utc))
                )
                await db.commit()
        except Exception as e:
            from loguru import logger

            logger.debug(
                f"Failed to refresh run activity for run {self.run_id}: {e}"
            )

    async def emit_stream_end(self, reason: str = "completed") -> None:
        """Emit the terminal event and set the stream TTL."""
        await self.emit("stream_end", {"reason": reason})
        # Set a TTL to prevent streams from accumulating indefinitely.
        # review_abandoned is a resumable finalization state (A1.3 in-place
        # revival), so retain the stream through the grace period; otherwise a
        # revival must seed exclusively from t_run_event after stream expiry.
        if reason == "review_abandoned":
            from infra.config import settings

            await global_redis.expire(
                self.stream_key,
                max(7200, settings.RUN_INTERRUPT_WAITING_GRACE_SECONDS),
            )
        else:
            await global_redis.expire(self.stream_key, 7200)

    async def emit_error(self, error_message: str) -> None:
        """Emit an error event followed by `stream_end`."""
        await self.emit("error", {"message": error_message})
        await self.emit_stream_end(reason="error")

    async def emit_heartbeat(self) -> None:
        """Emit a heartbeat to keep the SSE connection active."""
        await self.emit("heartbeat")


def bind_active_event_producer(producer: EventProducer) -> Token:
    """Bind the run's canonical producer for graph-node side events.

    A node must not create an independently sequenced producer while the main
    dispatcher is alive: doing so lets both emit the same next ``order``.  A
    context variable keeps concurrent runs isolated while allowing retry events
    emitted inside LangGraph tasks to share the dispatcher's sequence counter.
    """

    return _ACTIVE_EVENT_PRODUCER.set(producer)


def reset_active_event_producer(token: Token) -> None:
    _ACTIVE_EVENT_PRODUCER.reset(token)


def get_active_event_producer(run_id: str | UUID) -> EventProducer | None:
    producer = _ACTIVE_EVENT_PRODUCER.get()
    if producer is None or producer.run_id != str(run_id):
        return None
    return producer



def _retry_run_id(
    config: Any | None,
    run_id: str | UUID | None,
) -> str | UUID | None:
    """Resolve a run id without confusing a session/thread id for a run."""

    if run_id is not None and str(run_id).strip():
        return run_id
    if not isinstance(config, dict):
        return None
    configurable = config.get("configurable")
    if not isinstance(configurable, dict):
        return None
    configured_run_id = configurable.get("run_id")
    if configured_run_id is None or not str(configured_run_id).strip():
        return None
    return configured_run_id


def _public_retry_error_type(error: BaseException) -> str:
    """Return a stable public retry category, never an exception class.

    Exception class names are runtime implementation details and can leak
    provider/framework information into the persisted public event.  Keep the
    small category vocabulary useful to the UI while leaving the raw error in
    worker logs only.
    """

    name = error.__class__.__name__.casefold()
    if "timeout" in name:
        return "retry_timeout"
    if any(token in name for token in ("connection", "network", "http", "url", "socket")):
        return "retry_network"
    if any(token in name for token in ("validation", "value", "type", "schema", "assert")):
        return "retry_validation"
    return "retry_external"


def _public_retry_error_message(
    error: BaseException,
    *,
    max_len: int = 200,
) -> str:
    """Return a bounded, implementation-neutral message for public history."""

    category = _public_retry_error_type(error)
    messages = {
        "retry_timeout": "A retryable timeout occurred.",
        "retry_network": "A retryable network error occurred.",
        "retry_validation": "A retryable validation error occurred.",
        "retry_external": "A retryable execution error occurred.",
    }
    return messages.get(category, "A retryable execution error occurred.")[:max_len]


async def emit_agent_retry_event(
    config: Any | None = None,
    *,
    run_id: str | UUID | None = None,
    node: str,
    todo_id: str | None = None,
    failed_attempt: int,
    max_attempts: int,
    next_delay_seconds: int,
    error: BaseException,
) -> bool:
    """Emit one replayable retry event through the run's canonical producer.

    Normal graph execution reuses the producer bound by ``run_executor`` so
    retry evidence shares the same monotonic order as dispatcher events. The
    fallback exists only for direct node/unit invocation and first recovers the
    persisted/stream high-water mark. A retry is release-gate evidence, so its
    history write is required rather than best effort.
    """

    resolved_run_id = _retry_run_id(config, run_id)
    if resolved_run_id is None:
        return False

    producer = get_active_event_producer(resolved_run_id)
    if producer is None:
        producer = EventProducer(resolved_run_id)
        await producer.seed_seq_from_stream()
    await producer.emit(
        "agent_retry",
        {
            "node": str(node),
            "todo_id": str(todo_id) if todo_id is not None else None,
            "failed_attempt": int(failed_attempt),
            "next_attempt": int(failed_attempt) + 1,
            "max_attempts": int(max_attempts),
            "next_delay_seconds": int(next_delay_seconds),
            "error_type": _public_retry_error_type(error),
            "error_message": _public_retry_error_message(error),
        },
        persist_required=True,
    )
    return True
