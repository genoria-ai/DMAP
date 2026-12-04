"""Shared helpers for encoding agent protocol events as SSE frames."""

from __future__ import annotations

import json
from typing import Any, AsyncIterator
from uuid import UUID

from contracts.events import normalize_agent_event


def encode_sse_event(event: dict[str, Any], *, run_id: str | None = None) -> str:
    """Normalize one protocol event and encode it as an SSE frame."""

    payload = normalize_agent_event(event, run_id=run_id)
    data = json.dumps(payload, ensure_ascii=False)
    return (
        f"event: {payload.get('event', 'message')}\n"
        f"id: {payload.get('order', 0)}\n"
        f"data: {data}\n\n"
    )


# keep-alive / lifecycle frames carry order=0 and must never be filtered out.
_ORDER_EXEMPT = {"heartbeat", "error", "stream_end", "stream_paused"}


async def stream_run_events(
    run_id: UUID,
    last_id: str,
    *,
    after_order: int = 0,
) -> AsyncIterator[str]:
    """Reconnect-aware SSE event stream for one run — the SINGLE source of truth
    shared by BOTH the conversation (/message) and external (/runs) surfaces, so
    the resume/dedup logic can never drift between them (it once did: the fix was
    applied to /message only, leaving /runs replaying from scratch).

    A run that is currently ``interrupt_waiting`` always gets its pending
    interrupt/review card re-sent before the Redis backlog is consumed.  This is
    required for both ordinary reconnects (``after_order > 0``) and a fresh SSE
    connection after an API/worker restart (``after_order == 0``): in the latter
    case the browser has no local cursor, but the persisted review card is still
    the only actionable state.  We then stream from ``last_id`` while filtering
    events the client already applied (``0 < order <= after_order``).  The
    re-sent interrupt's own order is tracked and skipped in the loop so the card
    is delivered exactly once — otherwise, when the client is behind the
    interrupt (interrupt.order > after_order), the up-front re-send and the loop
    both emit it.
    """
    from loguru import logger
    from api_service.service.run_orchestrator import run_orchestrator
    from api_service.service.run_control import run_control_service
    from api_service.service.redis_stream import RedisStreamService

    expected_run_id = str(run_id)
    resent_orders: set[int] = set()
    # ``after_order`` is the reconnect high-water mark supplied by the client,
    # but Redis rows can still be duplicated or returned out of order.  Keep a
    # connection-local high-water mark as well so a newer event can never be
    # followed by an older business-state event that rolls the UI backwards.
    highest_emitted_order = max(int(after_order or 0), 0)

    def belongs_to_requested_run(event: dict[str, Any]) -> bool:
        event_run_id = str(event.get("run_id") or "").strip()
        return not event_run_id or event_run_id == expected_run_id

    try:
        # Do not gate this on ``after_order``.  A service restart can leave the
        # browser with a fresh cursor (0-0/0) while the run remains paused at a
        # persisted review interrupt.  Without this replay the stream only
        # emits a pause marker and the UI has no actionable card to resume.
        try:
            status = await run_control_service.get_status(str(run_id))
        except Exception as e:
            status = None
            logger.warning(f"Pending interrupt status lookup skipped for {run_id}: {e}")
        if status == "interrupt_waiting":
            try:
                pending = await RedisStreamService().get_pending_interrupt(
                    str(run_id)
                )
                if pending is not None:
                    if not belongs_to_requested_run(pending):
                        logger.warning(
                            "Discarded pending interrupt for foreign run "
                            f"{pending.get('run_id')} while streaming {run_id}"
                        )
                        pending = None
                if pending is not None:
                    try:
                        _po = int(pending.get("order") or 0)
                    except (TypeError, ValueError):
                        _po = 0
                    if _po > 0:
                        resent_orders.add(_po)
                        highest_emitted_order = max(highest_emitted_order, _po)
                    yield encode_sse_event(pending, run_id=str(run_id))
            except Exception as e:
                logger.warning(
                    f"Pending interrupt re-delivery skipped for {run_id}: {e}"
                )

        async for event in run_orchestrator.stream_events(
            run_id, last_id=last_id, after_order=after_order
        ):
            if not belongs_to_requested_run(event):
                logger.warning(
                    "Discarded foreign-run SSE event "
                    f"{event.get('run_id')} while streaming {run_id}"
                )
                continue
            if event.get("event") not in _ORDER_EXEMPT:
                try:
                    order = int(event.get("order") or 0)
                except (TypeError, ValueError):
                    order = 0
                # Already applied by the client, older than a newer event seen
                # on this connection, OR already re-sent up front → skip.  The
                # latter keeps a reconnected review card exactly-once.
                if (0 < order <= highest_emitted_order) or order in resent_orders:
                    continue
                if order > 0:
                    highest_emitted_order = order
            yield encode_sse_event(event, run_id=str(run_id))
    except Exception as e:
        logger.error(f"SSE Error for run {run_id}: {e}")
        yield encode_sse_event(
            {"event": "error", "message": "Stream connection lost"},
            run_id=str(run_id),
        )
