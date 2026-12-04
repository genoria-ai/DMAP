"""Session context usage estimation for the browser context capsule."""

from __future__ import annotations

import json
import math
from functools import lru_cache
from typing import Any
from uuid import UUID

from loguru import logger
from sqlalchemy import asc, desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.message import Message
from models.run_event import RunEvent


AGENT_CONTEXT_LIMIT = 262_144
CHAT_CONTEXT_LIMIT = 1_000_000
MAX_MESSAGES_FOR_CONTEXT = 100
MAX_EVENTS_FOR_CONTEXT = 300


@lru_cache(maxsize=1)
def _encoding():
    """Return the tokenizer used for rough context accounting."""

    try:
        import tiktoken

        return tiktoken.get_encoding("cl100k_base")
    except Exception as exc:
        logger.warning(f"[context_usage] tiktoken unavailable, using fallback: {exc}")
        return None


def _json_text(value: Any) -> str:
    """Stable compact JSON for non-string payloads."""

    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))
    except Exception:
        return str(value)


def _message_text(message: Message) -> str:
    """Extract the meaningful payload from a persisted chat message."""

    content = message.content or {}
    if isinstance(content, dict):
        text = content.get("text") or content.get("content") or content.get("markdown")
        if text:
            return f"{message.role}: {text}"
    return f"{message.role}: {_json_text(content)}"


def _event_text(event: RunEvent) -> str:
    """Extract replay-worthy event content for context estimation."""

    payload = dict(event.payload or {})
    # Drop volatile envelope fields that do not meaningfully contribute to the
    # language context but would inflate counts across every event.
    for key in ("timestamp", "order", "run_id"):
        payload.pop(key, None)
    return f"{event.event_type}: {_json_text(payload)}"


def count_context_tokens(parts: list[str]) -> int:
    """Count tokens for context-like text chunks with a deterministic fallback."""

    text = "\n".join(part for part in parts if part)
    if not text:
        return 0

    enc = _encoding()
    if enc is not None:
        try:
            return len(enc.encode(text))
        except Exception as exc:
            logger.warning(f"[context_usage] token encode failed, fallback: {exc}")

    # Fallback tuned to avoid returning zero and to treat CJK text less
    # optimistically than ASCII prose.
    cjk_chars = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    non_cjk_chars = max(0, len(text) - cjk_chars)
    return max(1, cjk_chars + math.ceil(non_cjk_chars / 4))


def build_context_usage_payload(
    messages: list[Message],
    events: list[RunEvent],
    *,
    agent_limit: int = AGENT_CONTEXT_LIMIT,
    chat_limit: int = CHAT_CONTEXT_LIMIT,
) -> dict[str, Any]:
    """Build the response payload consumed by the frontend context capsule."""

    parts = [_message_text(message) for message in messages]
    parts.extend(_event_text(event) for event in events)
    token_count = count_context_tokens(parts)

    def pct(limit: int) -> float:
        if limit <= 0:
            return 0.0
        return round((token_count / limit) * 100, 2)

    return {
        "token_count": token_count,
        "agent_limit": agent_limit,
        "agent_percentage": pct(agent_limit),
        "chat_limit": chat_limit,
        "chat_percentage": pct(chat_limit),
        "message_count": len(messages),
        "event_count": len(events),
    }


class ContextUsageService:
    """Read persisted session history and estimate current context usage."""

    @staticmethod
    async def get_session_usage(
        db: AsyncSession,
        *,
        session_id: UUID,
    ) -> dict[str, Any]:
        msg_stmt = (
            select(Message)
            .where(
                Message.session_id == session_id,
                Message.is_deleted.is_(False),
            )
            .order_by(desc(Message.created_at))
            .limit(MAX_MESSAGES_FOR_CONTEXT)
        )
        msg_result = await db.execute(msg_stmt)
        messages = list(reversed(msg_result.scalars().all()))
        run_ids = [m.run_id for m in messages if m.run_id is not None]

        events: list[RunEvent] = []
        if run_ids:
            event_stmt = (
                select(RunEvent)
                .where(RunEvent.run_id.in_(run_ids))
                .order_by(desc(RunEvent.created_at), desc(RunEvent.seq))
                .limit(MAX_EVENTS_FOR_CONTEXT)
            )
            event_result = await db.execute(event_stmt)
            events = list(reversed(event_result.scalars().all()))
            events.sort(key=lambda e: (e.created_at, e.seq))

        return build_context_usage_payload(messages, events)
