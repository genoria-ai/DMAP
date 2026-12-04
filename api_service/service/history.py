"""Persist and replay conversation history containing messages and events."""

import json
from datetime import datetime, timezone
from typing import List, Optional, Any, Dict
from uuid import UUID
from sqlalchemy import select, desc, asc, func
from sqlalchemy.ext.asyncio import AsyncSession

from loguru import logger

from contracts.enums import MessageRole
from contracts.events import (
    sanitize_public_agent_event,
    sanitize_public_runtime_identity_data,
)
from models.message import Message
from models.run_event import RunEvent
from models.session import Session


class ChatHistoryService:
    """Persist conversation entries and rebuild stable UI replay order."""

    HISTORY_TEXT_PREVIEW_CHARS = 12_000
    HISTORY_SKIPPED_EVENT_TYPES = {"tool_call_chunk", "heartbeat"}

    @staticmethod
    def _dedupe_replay_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Drop byte-equivalent persisted deliveries without merging real events.

        A worker retry or persistence replay can append the same normalized
        event more than once.  Deduplicating only an exact ``seq`` + public
        payload fingerprint preserves legacy resume histories where a sequence
        number was reused for different events, while preventing duplicate
        review cards and side effects during browser history reconstruction.
        """

        unique: list[dict[str, Any]] = []
        seen: set[tuple[int, str]] = set()
        for item in events:
            event = item.get("event")
            try:
                encoded = json.dumps(
                    event,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                    default=str,
                )
            except (TypeError, ValueError):
                # Public events should be JSON serializable.  If a legacy row
                # is not, retain it rather than accidentally merging evidence.
                unique.append(item)
                continue
            fingerprint = (int(item.get("seq") or 0), encoded)
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            unique.append(item)
        return unique

    @staticmethod
    def _sort_replay_events(events: list[dict[str, Any]]) -> None:
        """Sort current events by monotonic sequence, with a legacy fallback.

        New workers preserve positive ``seq`` values across every resume, so
        that database-authored order is authoritative even when workers have
        skewed wall clocks. Duplicate positive sequence values identify legacy
        runs whose producer reset on resume; only those histories fall back to
        timestamp ordering. Order-zero ephemeral notices never participate in
        business-state ordering and are appended chronologically afterward.
        """

        positive = [
            int(item.get("seq") or 0)
            for item in events
            if int(item.get("seq") or 0) > 0
        ]
        legacy_reset = len(positive) != len(set(positive))
        if legacy_reset:
            events.sort(
                key=lambda item: (
                    str(item.get("event", {}).get("timestamp") or ""),
                    int(item.get("seq") or 0),
                )
            )
            return
        events.sort(
            key=lambda item: (
                0 if int(item.get("seq") or 0) > 0 else 1,
                int(item.get("seq") or 0) if int(item.get("seq") or 0) > 0 else 0,
                str(item.get("event", {}).get("timestamp") or ""),
            )
        )

    @staticmethod
    def _public_message_content(role: str, content: Any) -> Any:
        """Redact runtime identity from legacy non-user message rows on replay."""

        if role == MessageRole.USER.value:
            return content
        return sanitize_public_runtime_identity_data(content)

    @staticmethod
    def _compact_history_text(value: Any) -> Any:
        """Cap large replay-only text fields without changing live SSE events."""
        if not isinstance(value, str):
            return value
        if len(value) <= ChatHistoryService.HISTORY_TEXT_PREVIEW_CHARS:
            return value
        omitted = len(value) - ChatHistoryService.HISTORY_TEXT_PREVIEW_CHARS
        return (
            value[: ChatHistoryService.HISTORY_TEXT_PREVIEW_CHARS]
            + f"\n\n[history preview truncated, {omitted} chars omitted]"
        )

    @staticmethod
    def _compact_event_for_history(payload: Dict[str, Any]) -> Dict[str, Any] | None:
        """Return a lightweight event payload suitable for browser history replay."""
        event_type = payload.get("event")
        if event_type in ChatHistoryService.HISTORY_SKIPPED_EVENT_TYPES:
            return None

        compacted = sanitize_public_agent_event(payload)
        compacted.pop("output_chunk", None)

        tool = compacted.get("tool")
        if isinstance(tool, dict):
            compacted_tool = dict(tool)
            for key in ("stdout", "stderr", "output"):
                compacted_tool[key] = ChatHistoryService._compact_history_text(
                    compacted_tool.get(key)
                )
            compacted["tool"] = compacted_tool

        return compacted

    @staticmethod
    async def record_message(
        db: AsyncSession,
        session_id: UUID,
        run_id: UUID,
        role: MessageRole,
        content: Dict[str, Any],
    ) -> Message:
        """Persist a durable message belonging to one run."""
        stmt = (
            select(Message.seq)
            .where(Message.run_id == run_id)
            .order_by(desc(Message.seq))
            .limit(1)
        )
        result = await db.execute(stmt)
        max_seq = result.scalar_one_or_none()
        next_seq = (max_seq or 0) + 1

        msg = Message(
            session_id=session_id,
            run_id=run_id,
            role=role.value,
            content=content,
            seq=next_seq,
        )
        db.add(msg)
        await db.flush()
        return msg

    @staticmethod
    async def record_event(
        db: AsyncSession,
        session_id: UUID,
        run_id: UUID,
        event_dict: Dict[str, Any],
    ) -> RunEvent:
        """Persist a replay-worthy SSE event."""
        event_type = event_dict.get("event")
        seq = event_dict.get("order", 0)

        tool_name = None
        tool_status = None

        if event_type in ["tool_call_start", "tool_call_end"]:
            tool_data = event_dict.get("tool", {})
            tool_name = tool_data.get("name")
            tool_status = tool_data.get("status")

        event = RunEvent(
            run_id=run_id,
            event_type=event_type,
            seq=seq,
            payload=event_dict,
            tool_name=tool_name,
            tool_status=tool_status,
            created_at=datetime.now(timezone.utc),
        )
        db.add(event)
        await db.flush()
        return event

    @staticmethod
    async def get_next_event_seq(
        db: AsyncSession,
        run_id: UUID,
    ) -> int:
        """Return the next local event order value for a run."""
        stmt = (
            select(RunEvent.seq)
            .where(RunEvent.run_id == run_id)
            .order_by(desc(RunEvent.seq))
            .limit(1)
        )
        result = await db.execute(stmt)
        max_seq = result.scalar_one_or_none()
        return (max_seq or 0) + 1

    @staticmethod
    async def load_history(
        db: AsyncSession,
        session_id: UUID,
        run_id: Optional[UUID] = None,
        limit: int = 50,
        cursor: Optional[int] = None,
        user_id: Optional[UUID] = None,
    ) -> List[Dict[str, Any]]:
        """Load mixed message and event history for browser replay.

        Messages and events use different sequence spaces, so replay ordering is
        reconstructed per run. Current positive event sequences remain monotonic
        across resumes and are authoritative; timestamp ordering is retained only
        for legacy runs that contain duplicate positive sequence values.
        """
        if user_id is not None:
            owner_stmt = select(Session.id).where(
                Session.id == session_id,
                Session.user_id == user_id,
                Session.is_deleted.is_(False),
            )
            owner_res = await db.execute(owner_stmt)
            if owner_res.scalar_one_or_none() is None:
                logger.warning(
                    f"[load_history] session {session_id} not owned by user {user_id}"
                )
                return []

        bounded_limit = max(1, min(int(limit or 50), 100))
        offset = max(int(cursor or 0), 0)

        run_stmt = (
            select(Message.run_id, func.max(Message.created_at).label("last_message_at"))
            .where(
                Message.session_id == session_id,
                Message.is_deleted.is_(False),
                Message.run_id.is_not(None),
            )
            .group_by(Message.run_id)
            .order_by(desc("last_message_at"))
        )
        if run_id is not None:
            # An exact replay request is scoped by both session and Run.  The
            # session predicate prevents a caller from using a Run identifier
            # from another conversation, while bypassing run-group pagination
            # ensures a persisted pending card cannot disappear behind an
            # unrelated session cursor during reconnect recovery.
            run_stmt = run_stmt.where(Message.run_id == run_id).limit(1)
        else:
            run_stmt = run_stmt.offset(offset).limit(bounded_limit)
        result = await db.execute(run_stmt)
        rows = result.all()

        run_ids = [r[0] for r in rows if r[0] is not None]
        if not run_ids:
            return []

        msg_stmt = (
            select(Message)
            .where(
                Message.run_id.in_(run_ids),
                Message.is_deleted.is_(False),
            )
            .order_by(asc(Message.seq))
        )
        msg_result = await db.execute(msg_stmt)
        messages = msg_result.scalars().all()

        # Fetch in a deterministic order; per-run replay ordering below detects
        # legacy sequence resets and otherwise treats positive seq as canonical.
        evt_stmt = (
            select(RunEvent)
            .where(
                RunEvent.run_id.in_(run_ids),
            )
            .order_by(asc(RunEvent.seq), asc(RunEvent.created_at))
        )
        evt_result = await db.execute(evt_stmt)
        events = evt_result.scalars().all()

        history_map = {rid: [] for rid in run_ids}

        for m in messages:
            if m.run_id in history_map:
                history_map[m.run_id].append(
                    {
                        "type": "message",
                        "role": m.role,
                        "content": ChatHistoryService._public_message_content(
                            m.role, m.content
                        ),
                        "created_at": m.created_at.isoformat()
                        if m.created_at
                        else None,
                        "run_id": m.run_id,
                        "seq": m.seq,
                    }
                )

        for e in events:
            if e.run_id in history_map:
                payload = dict(e.payload)
                if "timestamp" not in payload and e.created_at:
                    payload["timestamp"] = e.created_at.isoformat()
                payload = ChatHistoryService._compact_event_for_history(payload)
                if payload is None:
                    continue

                history_map[e.run_id].append(
                    {
                        "type": "event",
                        "event": payload,
                        "seq": e.seq,
                    }
                )

        run_ids.reverse()

        final_list = []
        for rid in run_ids:
            items = history_map[rid]
            msgs = [x for x in items if x["type"] == "message"]
            evts = ChatHistoryService._dedupe_replay_events(
                [x for x in items if x["type"] == "event"]
            )

            msgs.sort(key=lambda x: x["seq"])
            ChatHistoryService._sort_replay_events(evts)

            final_list.extend(msgs)
            final_list.extend(evts)

        return final_list

    @staticmethod
    async def get_recent_messages(
        db: AsyncSession,
        session_id: UUID,
        limit: int = 10,
    ) -> List[Message]:
        """Return the newest messages in ascending sequence order."""
        stmt = (
            select(Message)
            .where(
                Message.session_id == session_id,
                Message.is_deleted.is_(False),
            )
            .order_by(desc(Message.seq))
            .limit(limit)
        )
        result = await db.execute(stmt)
        messages = result.scalars().all()
        return sorted(messages, key=lambda m: m.seq)

    @staticmethod
    async def get_last_run_id(
        db: AsyncSession,
        session_id: UUID,
    ) -> Optional[str]:
        """Return the most recent run ID seen in a session, if any."""
        stmt = (
            select(Message.run_id)
            .where(
                Message.session_id == session_id,
                Message.is_deleted.is_(False),
            )
            .order_by(desc(Message.created_at))
            .limit(1)
        )
        result = await db.execute(stmt)
        return result.scalar_one_or_none()
