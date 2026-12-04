"""
RunUsageAccumulator — in-memory accumulator with asynchronous DB persistence.

Collection points:
- LLM: input/output tokens from `AIMessage.usage_metadata` or `response_metadata.token_usage`
- Tool: duration_ms from `tool_call_end` and sandbox_compute_ms from tool results

Each execution segment (initial execution or one resume) persists at the
interrupt/terminal boundary:
- t_run — aggregate fields (llm_input_tokens / llm_output_tokens / llm_calls / tool_calls / sandbox_compute_ms / duration_ms)
- t_usage_log — details for each LLM or tool call

Failure policy (Q10): flush_to_db catches failures, logs the full snapshot with
logger.error, and does not raise.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, List, Optional
from uuid import UUID

from loguru import logger
from sqlalchemy import func, select, update

from infra.database import async_session
from models.run import Run
from models.usage_log import UsageLog


@dataclass
class _LLMCallRecord:
    model: Optional[str]
    node_name: Optional[str]
    input_tokens: int
    output_tokens: int


@dataclass
class _ToolCallRecord:
    tool_name: Optional[str]
    duration_ms: int
    sandbox_compute_ms: int = 0


class RunUsageAccumulator:
    """Aggregate LLM and tool usage in memory during a `Run`."""

    def __init__(self, run_id: UUID) -> None:
        self.run_id = run_id
        self.started_at = datetime.now(timezone.utc)

        # Persisted totals from earlier resume segments.  The public
        # ``total_*`` counters below are deltas for this process segment only.
        self._baseline_input_tokens = 0
        self._baseline_output_tokens = 0
        self._baseline_llm_calls = 0
        self._baseline_tool_calls = 0
        self._baseline_sandbox_ms = 0
        self._baseline_duration_ms = 0
        self._hydrated = False
        self._hydrate_lock = asyncio.Lock()
        self._flush_lock = asyncio.Lock()
        # Even a segment with no charged calls contributes active duration once.
        self._segment_pending = True

        self.total_input_tokens = 0
        self.total_output_tokens = 0
        self.total_llm_calls = 0
        self.total_tool_calls = 0
        self.total_sandbox_ms = 0

        self._llm_records: List[_LLMCallRecord] = []
        self._tool_records: List[_ToolCallRecord] = []

    # ── Recording ────────────────────────────────────────────────────────

    def record_llm_from_message(
        self,
        msg: Any,
        *,
        node_name: Optional[str] = None,
    ) -> bool:
        """Extract and record token usage from AIMessage or AIMessageChunk.

        Returns:
            bool: `True` when usage was recorded, otherwise `False`.

        Notes:
            Supports both LangChain 0.2+ `usage_metadata` and legacy
            `response_metadata.token_usage` from the DashScope OpenAI-compatible API.
        """
        input_tokens = 0
        output_tokens = 0
        model: Optional[str] = None

        # New standard: usage_metadata {input_tokens, output_tokens, total_tokens}
        usage_meta = getattr(msg, "usage_metadata", None)
        if isinstance(usage_meta, dict):
            input_tokens = int(usage_meta.get("input_tokens") or 0)
            output_tokens = int(usage_meta.get("output_tokens") or 0)

        # Legacy: response_metadata.token_usage {prompt_tokens, completion_tokens}
        if input_tokens == 0 and output_tokens == 0:
            resp_meta = getattr(msg, "response_metadata", None)
            if isinstance(resp_meta, dict):
                tok = resp_meta.get("token_usage") or {}
                if isinstance(tok, dict):
                    input_tokens = int(tok.get("prompt_tokens") or 0)
                    output_tokens = int(tok.get("completion_tokens") or 0)
                model = resp_meta.get("model_name") or resp_meta.get("model")

        if input_tokens == 0 and output_tokens == 0:
            return False

        self.record_llm_call(
            model=model,
            node_name=node_name,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )
        return True

    def record_llm_call(
        self,
        *,
        model: Optional[str],
        node_name: Optional[str],
        input_tokens: int,
        output_tokens: int,
    ) -> None:
        self._segment_pending = True
        self.total_input_tokens += input_tokens
        self.total_output_tokens += output_tokens
        self.total_llm_calls += 1
        self._llm_records.append(
            _LLMCallRecord(
                model=model,
                node_name=node_name,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
            )
        )

    def record_tool_call(
        self,
        *,
        tool_name: Optional[str],
        duration_ms: int = 0,
        sandbox_compute_ms: int = 0,
    ) -> None:
        self._segment_pending = True
        self.total_tool_calls += 1
        self.total_sandbox_ms += max(0, int(sandbox_compute_ms or 0))
        self._tool_records.append(
            _ToolCallRecord(
                tool_name=tool_name,
                duration_ms=max(0, int(duration_ms or 0)),
                sandbox_compute_ms=max(0, int(sandbox_compute_ms or 0)),
            )
        )

    # ── Serialization ────────────────────────────────────────────────────

    def _duration_ms(self) -> int:
        return int((datetime.now(timezone.utc) - self.started_at).total_seconds() * 1000)

    def to_summary_dict(self) -> dict:
        """Return statistics aligned with `contracts.events.UsageSummary`."""
        segment_duration_ms = self._duration_ms() if self._segment_pending else 0
        return {
            "total_input_tokens": self._baseline_input_tokens
            + self.total_input_tokens,
            "total_output_tokens": self._baseline_output_tokens
            + self.total_output_tokens,
            "total_llm_calls": self._baseline_llm_calls + self.total_llm_calls,
            "total_tool_calls": self._baseline_tool_calls + self.total_tool_calls,
            "total_sandbox_ms": self._baseline_sandbox_ms
            + self.total_sandbox_ms,
            "duration_ms": self._baseline_duration_ms + segment_duration_ms,
        }

    # Database persistence

    async def hydrate_from_db(self) -> None:
        """Load totals persisted by earlier interrupt/resume segments once."""

        async with self._hydrate_lock:
            if self._hydrated:
                return
            try:
                async with async_session() as db:
                    result = await db.execute(select(Run).where(Run.id == self.run_id))
                    run = result.scalar_one_or_none()
                if run is not None:
                    self._baseline_input_tokens = max(
                        0, int(run.llm_input_tokens or 0)
                    )
                    self._baseline_output_tokens = max(
                        0, int(run.llm_output_tokens or 0)
                    )
                    self._baseline_llm_calls = max(0, int(run.llm_calls or 0))
                    self._baseline_tool_calls = max(0, int(run.tool_calls or 0))
                    self._baseline_sandbox_ms = max(
                        0, int(run.sandbox_compute_ms or 0)
                    )
                    self._baseline_duration_ms = max(0, int(run.duration_ms or 0))
                self._hydrated = True
            except Exception as e:
                # Leave `_hydrated` false so finalization can retry the read.
                logger.warning(
                    f"[usage_collector] hydrate failed for run={self.run_id}: {e}"
                )

    async def flush_to_db(self) -> None:
        """Atomically add this execution segment to persisted run totals.

        Process:
        1. Update aggregate fields in `t_run`.
        2. Insert `t_usage_log` details, one row per LLM or tool call.

        Failure policy:
            Catch persistence failures, log the snapshot, and do not re-raise.
        """
        async with self._flush_lock:
            if not self._segment_pending:
                return
            if not self._hydrated:
                await self.hydrate_from_db()
            if not self._hydrated:
                return

            delta_input = self.total_input_tokens
            delta_output = self.total_output_tokens
            delta_llm_calls = self.total_llm_calls
            delta_tool_calls = self.total_tool_calls
            delta_sandbox_ms = self.total_sandbox_ms
            delta_duration_ms = self._duration_ms()
            llm_record_count = len(self._llm_records)
            tool_record_count = len(self._tool_records)
            llm_records = list(self._llm_records[:llm_record_count])
            tool_records = list(self._tool_records[:tool_record_count])
            summary = self.to_summary_dict()

            try:
                async with async_session() as db:
                    await db.execute(
                        update(Run)
                        .where(Run.id == self.run_id)
                        .values(
                            llm_input_tokens=func.coalesce(Run.llm_input_tokens, 0)
                            + delta_input,
                            llm_output_tokens=func.coalesce(Run.llm_output_tokens, 0)
                            + delta_output,
                            llm_calls=func.coalesce(Run.llm_calls, 0)
                            + delta_llm_calls,
                            tool_calls=func.coalesce(Run.tool_calls, 0)
                            + delta_tool_calls,
                            sandbox_compute_ms=func.coalesce(
                                Run.sandbox_compute_ms, 0
                            )
                            + delta_sandbox_ms,
                            duration_ms=func.coalesce(Run.duration_ms, 0)
                            + delta_duration_ms,
                        )
                    )

                    for rec in llm_records:
                        db.add(
                            UsageLog(
                                run_id=self.run_id,
                                event_type="llm_call",
                                model=rec.model,
                                node_name=rec.node_name,
                                input_tokens=rec.input_tokens,
                                output_tokens=rec.output_tokens,
                                duration_ms=0,
                            )
                        )

                    for rec in tool_records:
                        db.add(
                            UsageLog(
                                run_id=self.run_id,
                                event_type="tool_call",
                                tool_name=rec.tool_name,
                                duration_ms=rec.duration_ms,
                            )
                        )

                    await db.commit()
            except Exception as e:
                logger.error(
                    f"[usage_collector] flush_to_db failed for run={self.run_id}: {e}. "
                    f"Snapshot: {summary} | llm_records={llm_record_count} "
                    f"tool_records={tool_record_count}"
                )
                return

            self._baseline_input_tokens += delta_input
            self._baseline_output_tokens += delta_output
            self._baseline_llm_calls += delta_llm_calls
            self._baseline_tool_calls += delta_tool_calls
            self._baseline_sandbox_ms += delta_sandbox_ms
            self._baseline_duration_ms += delta_duration_ms

            self.total_input_tokens -= delta_input
            self.total_output_tokens -= delta_output
            self.total_llm_calls -= delta_llm_calls
            self.total_tool_calls -= delta_tool_calls
            self.total_sandbox_ms -= delta_sandbox_ms
            del self._llm_records[:llm_record_count]
            del self._tool_records[:tool_record_count]
            self.started_at = datetime.now(timezone.utc)
            self._segment_pending = bool(
                self.total_input_tokens
                or self.total_output_tokens
                or self.total_llm_calls
                or self.total_tool_calls
                or self.total_sandbox_ms
                or self._llm_records
                or self._tool_records
            )
            logger.info(
                f"[usage_collector] flushed run={self.run_id} "
                f"llm_delta={delta_llm_calls} tools_delta={delta_tool_calls} "
                f"in_delta={delta_input} out_delta={delta_output}"
            )
