from __future__ import annotations

import json
import asyncio
import time
from typing import AsyncGenerator, Dict, Any

from redis.asyncio import RedisError
from loguru import logger

from contracts.events import normalize_agent_event
from infra.redis import global_redis
from api_service.service.run_control import run_control_service


class RedisStreamService:
    """Publish and consume `Run` events through Redis Stream."""

    # Keep-alive interval used when no real events are available.
    HEARTBEAT_INTERVAL = 15

    def __init__(self):
        self.redis = global_redis
        self.MAX_STREAM_LEN = 10000

    async def add_event(self, run_id: str, event: Dict[str, Any]) -> str:
        """Append one event to the run stream and return the Redis message ID."""
        stream_key = f"stream:run:{run_id}"

        try:
            event = normalize_agent_event(event, run_id=run_id)
            payload = {"data": json.dumps(event, ensure_ascii=False)}
            msg_id = await self.redis.xadd(
                stream_key, payload, maxlen=self.MAX_STREAM_LEN
            )
            await self.redis.expire(stream_key, 60 * 60 * 24)
            return msg_id
        except (RedisError, TypeError, ValueError) as e:
            logger.error(f"Failed to push event to Redis Stream {stream_key}: {e}")
            raise e

    async def get_last_order(self, run_id: str) -> int:
        """Read the latest event order from Redis Stream for monotonic ordering."""
        stream_key = f"stream:run:{run_id}"
        try:
            rows = await self.redis.xrevrange(stream_key, count=1)
        except RedisError as e:
            logger.warning(f"Failed to read latest stream event for {stream_key}: {e}")
            return 0

        if not rows:
            return 0

        _, fields = rows[0]
        raw_data = fields.get("data")
        if not raw_data:
            return 0

        try:
            event = json.loads(raw_data)
        except (TypeError, ValueError):
            return 0

        order = event.get("order")
        return order if isinstance(order, int) else 0

    async def get_last_id(self, run_id: str) -> str:
        """Read the latest Redis Stream ID for resume tailing."""
        stream_key = f"stream:run:{run_id}"
        try:
            rows = await self.redis.xrevrange(stream_key, count=1)
        except RedisError as e:
            logger.warning(f"Failed to read latest stream id for {stream_key}: {e}")
            return "0-0"

        if not rows:
            return "0-0"

        msg_id, _fields = rows[0]
        return str(msg_id)

    async def get_pending_interrupt(self, run_id: str) -> Dict[str, Any] | None:
        """Return the most recent `interrupt` event in the run stream, or None.

        Used to re-deliver a still-pending review card on resume-by-order
        reconnects: the interrupt's `order` may be <= the client's `after_order`
        and would otherwise be filtered out, leaving the UI stuck with no card.
        The caller must only use this when the run is actually `interrupt_waiting`.
        """
        stream_key = f"stream:run:{run_id}"
        try:
            rows = await self.redis.xrevrange(stream_key, count=200)
        except RedisError as e:
            logger.warning(f"Failed to scan for pending interrupt {stream_key}: {e}")
            return None

        for _msg_id, fields in rows:
            raw_data = fields.get("data")
            if not raw_data:
                continue
            try:
                event = json.loads(raw_data)
            except (TypeError, ValueError):
                continue
            if event.get("event") == "interrupt":
                return normalize_agent_event(event, run_id=run_id)
        return None

    async def stream_events(
        self,
        run_id: str,
        last_id: str = "0-0",
        block_ms: int = 5000,
        stop_signal: Any = None,
        heartbeat_interval: int | None = None,
        enable_status_fallback: bool = True,
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Yield events after `last_id`, inserting heartbeats when idle."""
        stream_key = f"stream:run:{run_id}"
        current_id = last_id
        last_heartbeat_time = time.monotonic()
        # An interrupt is a PAUSE, not a terminal state. Only these truly end a
        # run; `interrupt_waiting` is handled separately (emit stream_paused, not
        # stream_end) so the consumer knows to wait-and-reconnect rather than
        # finalize. This is the root fix for "must refresh to continue".
        true_terminal_statuses = {"cancelled", "completed", "failed"}

        logger.info(
            f"Starting Redis Stream consumption for {stream_key} from {current_id}"
        )

        try:
            while True:
                if stop_signal and getattr(stop_signal, "is_set", lambda: False)():
                    break

                streams = await self.redis.xread(
                    {stream_key: current_id}, count=50, block=block_ms
                )

                current_time = time.monotonic()

                if not streams:
                    if enable_status_fallback:
                        try:
                            status = await run_control_service.get_status(run_id)
                            if status == "interrupt_waiting":
                                # PAUSE: emit an explicit stream_paused so a client
                                # that reconnected after the real one was consumed
                                # still learns this is a pause (reconnect on resume),
                                # not a terminal close it must finalize on.
                                logger.info(
                                    f"Run {run_id} paused (interrupt_waiting); closing SSE with stream_paused"
                                )
                                yield normalize_agent_event(
                                    {"event": "stream_paused", "reason": "interrupt_waiting"},
                                    run_id=run_id,
                                )
                                break
                            if status in true_terminal_statuses:
                                logger.info(
                                    f"Detected terminal run status={status} for {run_id}, closing stream"
                                )
                                yield normalize_agent_event(
                                    {"event": "stream_end", "reason": status},
                                    run_id=run_id,
                                )
                                break
                        except Exception as e:
                            logger.warning(
                                f"Failed to read run status fallback for {run_id}: {e}"
                            )

                    interval = heartbeat_interval or self.HEARTBEAT_INTERVAL
                    if current_time - last_heartbeat_time >= interval:
                        yield normalize_agent_event(
                            {"event": "heartbeat"},
                            run_id=run_id,
                        )
                        last_heartbeat_time = current_time
                        logger.debug(f"Heartbeat sent for {stream_key}")
                    continue

                _, messages = streams[0]

                for msg_id, fields in messages:
                    current_id = msg_id
                    raw_data = fields.get("data")
                    if raw_data:
                        try:
                            event = json.loads(raw_data)
                            event = normalize_agent_event(event, run_id=run_id)
                            # The stream key is run-scoped, but a malformed or
                            # manually injected payload can still carry a
                            # different explicit run_id.  Never let such an
                            # event cross the protocol boundary into a client
                            # subscribed to this run.  Missing run_id remains
                            # accepted for legacy keep-alives and is filled by
                            # normalize_agent_event above.
                            event_run_id = str(event.get("run_id") or "").strip()
                            if event_run_id and event_run_id != str(run_id):
                                logger.warning(
                                    f"Discarded foreign-run event {event_run_id} "
                                    f"from {stream_key}"
                                )
                                continue
                            yield event
                            last_heartbeat_time = current_time
                        except json.JSONDecodeError:
                            logger.warning(
                                f"Malformed JSON in Redis Stream {stream_key} ID {msg_id}"
                            )
                            continue

        except asyncio.CancelledError:
            logger.info(f"Redis Stream consumption cancelled for {stream_key}")
        except RedisError as e:
            logger.error(f"Redis Stream error for {stream_key}: {e}")
            yield normalize_agent_event(
                {"event": "error", "message": f"Redis Stream Error: {str(e)}"},
                run_id=run_id,
            )

    async def close(self):
        """No-op retained for compatibility with older consumers."""
        pass
