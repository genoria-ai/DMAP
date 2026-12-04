"""Translate raw LangGraph stream updates into Redis Stream events.

The dispatcher maintains per-run diff state above ``EventProducer`` and decides
when to emit step, tool, todo, interrupt, and user-action events.
"""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from loguru import logger
from langchain_core.messages import BaseMessage

from contracts.state import Step, Todo, ToolRun
from infra.artifact_repo import ArtifactRef

from agent_worker.event_producer import EventProducer
from agent_worker.usage_collector import RunUsageAccumulator
from agent_worker.thought_polisher import polish_thought
from agent_worker.user_facing_text import (
    contains_han,
    sanitize_user_facing_text,
)
from agent_worker.biosafety_events import biosafety_changed_fields
from agent_worker.event_payloads import (
    ensure_step_id as _ensure_step_id,
    enrich_tool_payload as _enrich_tool_payload,
    redact_sandbox_paths as _redact_sandbox_paths,
    serialize_payload as _serialize,
    todo_to_dict as _todo_to_dict,
)
from agent_worker.interrupt_events import build_interrupt_event_payload
from agent_worker.user_action_events import summarize_user_action as _summarize_user_action
from agent_worker.prompts.summary import INTERNAL_UPLOAD_SUMMARY_TAG
from infra.public_artifact import sha256_bytes


# ── EventDispatcher ──────────────────────────────────────────────────────


FlushArtifactsFn = Callable[[], Awaitable[List[ArtifactRef]]]

_DISPLAY_TEXT_FALLBACKS = {
    "content": "The workflow produced an update. See the generated artifacts for details.",
    "description": "Additional workflow information is available.",
    "feedback_label": "Suggest changes",
    "label": "Continue",
    "message": "Additional information is required to continue.",
    "name": "Workflow stage",
    "question": "Please provide the information required to continue.",
    "rationale": "The workflow recorded supporting evidence for this decision.",
    "reason": "The workflow recorded an execution condition.",
    "reasoning": "The workflow recorded review evidence for this stage.",
    "result": "Stage result recorded.",
    "result_summary": "Stage result recorded.",
    "submit_label": "Submit and continue",
    "subtitle": "Review the available information before continuing.",
    "summary": "Workflow update available.",
    "note": "Additional workflow information is available.",
    "risk_reasons": "The contextual safety assessment recorded a risk-relevant factor.",
    "thought_detail": "A workflow analysis update was recorded.",
    "thought_title": "Workflow update",
    "title": "Workflow review",
}
_DISPLAY_TEXT_KEYS = frozenset(_DISPLAY_TEXT_FALLBACKS)


def _native_display_text(value: Any, key: str) -> str:
    """Return sanitized native-English copy for a known display field."""

    return sanitize_user_facing_text(
        str(value),
        brand=True,
        lang="en",
        fallback=_DISPLAY_TEXT_FALLBACKS.get(key, "Workflow update available."),
    )


def _sanitize_display_payload(value: Any, *, key: str | None = None) -> Any:
    """Sanitize display fields while preserving machine and scientific values."""

    if isinstance(value, dict):
        if key == "data":
            return deepcopy(value)
        return {
            item_key: _sanitize_display_payload(item_value, key=str(item_key))
            for item_key, item_value in value.items()
        }
    if isinstance(value, list):
        return [_sanitize_display_payload(item, key=key) for item in value]
    if isinstance(value, str) and key in _DISPLAY_TEXT_KEYS:
        return _native_display_text(value, key)
    return value


def _parse_tool_output_payload(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        return None
    try:
        parsed = json.loads(value)
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


class EventDispatcher:
    """
    Translates LangGraph astream events into Redis Stream events.

    Owns per-run mutable state for diff-based event emission.
    """

    def __init__(
        self,
        *,
        producer: EventProducer,
        run_id: str,
        session_id: str,
        user_id: str,
        flush_artifacts: FlushArtifactsFn,
        usage_accumulator: Optional[RunUsageAccumulator] = None,
    ) -> None:
        self.producer = producer
        self.run_id = run_id
        self.session_id = session_id
        self.user_id = user_id
        self._flush_artifacts = flush_artifacts
        self.usage = usage_accumulator

        self.seen_status: Dict[int, str] = {}
        self.tool_snapshots: Dict[Tuple[int, str], ToolRun] = {}
        self.todo_snapshots: Dict[str, Todo] = {}
        # Track the active todo so message and tool events remain associated.
        self.current_todo_id: Optional[str] = None
        # Once an interrupt is emitted, no later async cosmetic patch should
        # make the UI believe the run is still actively executing.
        self._interrupt_emitted = False
        # Thought polishing is cosmetic and intentionally asynchronous. Track
        # every task so a terminal run can fence and cancel it before emitting
        # ``stream_end``; otherwise a slow polish can append ``step_updated``
        # events after the terminal boundary.
        self._async_patch_tasks: set[asyncio.Task[Any]] = set()
        self._async_patches_sealed = False
        # Last biosafety view, used to emit only genuine state transitions.
        self._last_biosafety_snapshot: Optional[Dict[str, Any]] = None
        # Legacy checkpoints may store zh, but runtime display copy is English.
        self.response_language: str = "en"

    # ── State bootstrapping ──────────────────────────────────────────────

    def init_todo_snapshots(self, todos: List[Any]) -> None:
        """Seed todo cache from the initial graph state.

        This method is side-effect free: it primes diff state without emitting
        synthetic replay events.
        """
        for t in todos or []:
            td = _todo_to_dict(t)
            for field in ("description", "name", "result"):
                if isinstance(td.get(field), str):
                    td[field] = _native_display_text(td[field], field)
            tid = td.get("id")
            if isinstance(tid, str):
                self.todo_snapshots[tid] = deepcopy(td)

    def prime_execution_snapshots(self, checkpoint_values: Dict[str, Any]) -> None:
        """Hydrate step/tool/todo diff caches from a resume checkpoint.

        Resume creates a new dispatcher process object.  Without this snapshot,
        the first post-resume update re-emits old starts (and can charge old tool
        calls again).  Priming records observed state only; durable/live events
        remain driven by actual post-resume transitions.
        """

        if not isinstance(checkpoint_values, dict):
            return
        steps = checkpoint_values.get("steps") or []
        if isinstance(steps, list):
            for step_index, raw_step in enumerate(steps):
                if not isinstance(raw_step, dict):
                    continue
                status = raw_step.get("status")
                self.seen_status[step_index] = str(status or "")
                step_id = _ensure_step_id(raw_step, step_index)
                for run_index, tool_run in enumerate(raw_step.get("tool_runs") or []):
                    if not isinstance(tool_run, dict):
                        continue
                    tool_run_id = tool_run.get("id") or f"{step_id}-tool-{run_index}"
                    self.tool_snapshots[(step_index, str(tool_run_id))] = deepcopy(
                        tool_run
                    )

        self.init_todo_snapshots(checkpoint_values.get("todos") or [])
        current_todo = checkpoint_values.get("current_todo")
        self.current_todo_id = current_todo if isinstance(current_todo, str) else None
        self.prime_biosafety_snapshot(checkpoint_values.get("biosafety"))

    def prime_biosafety_snapshot(self, biosafety: Optional[Dict[str, Any]]) -> None:
        """Seed the biosafety baseline so resumed runs do not emit a fake initial change.

        Resume flows rehydrate a checkpoint that already has a biosafety state.
        Without priming, the next node update would treat the existing baseline
        as a brand-new state and emit a misleading transition event.
        """

        if isinstance(biosafety, dict):
            self._last_biosafety_snapshot = dict(biosafety)

    # ── Stream mode handlers ─────────────────────────────────────────────

    async def handle_messages_mode(self, event_data: Any) -> None:
        """Translate LangGraph `messages` mode into token or final message events."""
        if not (isinstance(event_data, tuple) and len(event_data) == 2):
            return

        msg_chunk, metadata = event_data
        node_name = (
            metadata.get("langgraph_node", "")
            if isinstance(metadata, dict)
            else ""
        )

        # Probe every chunk for usage. The accumulator is a no-op when the chunk
        # does not carry token metadata.
        if self.usage is not None:
            try:
                self.usage.record_llm_from_message(msg_chunk, node_name=node_name)
            except Exception as e:
                logger.warning(f"[usage_collector] record_llm_from_message failed: {e}")

        if node_name not in ("summarize", "chat"):
            return
        # A verified report is emitted by the node after review; individual
        # model drafts and the private verdict still contribute to usage.
        if INTERNAL_UPLOAD_SUMMARY_TAG in (metadata.get("tags") or []):
            return
        if not hasattr(msg_chunk, "content") or not msg_chunk.content:
            return

        is_chunk = msg_chunk.__class__.__name__.endswith("Chunk")

        if not is_chunk:
            # Completed assistant messages become durable transcript entries.
            artifacts = await self._flush_artifacts()
            content = _redact_sandbox_paths(str(msg_chunk.content))
            # Keep verified values and file labels verbatim, including non-English
            # labels. The summary node already reviewed the path-redacted text.
            verified_report = (
                node_name == "summarize"
                and msg_chunk.additional_kwargs.get("verified_upload_report") is True
                and msg_chunk.additional_kwargs.get("is_summary") is True
            )
            if not verified_report:
                content = _native_display_text(content, "content")
            receipt = msg_chunk.additional_kwargs.get("document_audit_receipt") if verified_report else None
            if receipt is not None:
                if (not isinstance(receipt, dict) or receipt.get("run_id") != self.run_id
                        or receipt.get("session_id") != self.session_id
                        or receipt.get("sha256") != sha256_bytes(content.encode("utf-8"))):
                    raise ValueError("Final document report receipt does not match the message.")
                artifacts = [ref for ref in artifacts if ref.id == receipt.get("artifact_id")
                             and ref.key == receipt.get("key") and ref.size_bytes == receipt.get("size_bytes")]
                if len(artifacts) != 1:
                    raise ValueError("Final document report is missing its registered attachment.")
                draft_keys = msg_chunk.additional_kwargs.get("document_audit_draft_keys") or []
                if draft_keys:
                    from agent_worker.document_audit_delivery import reconcile_document_audit_receipt
                    receipt = await reconcile_document_audit_receipt(receipt, draft_keys, run_id=self.run_id)
            await self.producer.emit(
                "agent_message",
                {
                    "content": content,
                    "role": "ai",
                    "artifacts": [
                        {
                            "id": item.id,
                            "run_id": self.run_id,
                            "file_name": item.file_name,
                            "key": item.key,
                            "storage_key": item.storage_key,
                            "size_bytes": item.size_bytes,
                            "content_type": item.content_type,
                            **({"sha256": receipt["sha256"], "supersedes": receipt.get("supersedes", [])}
                               if receipt is not None else {}),
                        }
                        for item in artifacts
                    ],
                },
            )
            return

        # Partial chat/summary output stays ephemeral until the final message is emitted.
        # Suppress a non-English model chunk; the durable final message receives
        # a professional English fallback at the same event boundary.
        if contains_han(msg_chunk.content):
            return
        await self.producer.emit(
            "msg_token",
            {
                "markdown": sanitize_user_facing_text(
                    str(msg_chunk.content), brand=True, lang="en"
                ),
                "todo_id": self.current_todo_id,
            },
        )

    async def handle_updates_mode(
        self,
        event_data: Any,
        *,
        raise_if_cancelled: Callable[[], Awaitable[None]],
    ) -> None:
        """Translate LangGraph `updates` mode into step, todo, and control events."""
        if not isinstance(event_data, dict):
            return

        for payload in event_data.values():
            if not isinstance(payload, dict):
                continue

            # Keep current todo in sync so later token/tool events can be
            # associated with the right task in the UI.
            if "current_todo" in payload:
                ct = payload["current_todo"]
                self.current_todo_id = ct if isinstance(ct, str) else None

            # Accept the legacy state field without allowing it to change output copy.
            if payload.get("response_language"):
                self.response_language = "en"

            await self._handle_steps(payload)
            await self._handle_todos(payload)
            await self._handle_messages(payload, raise_if_cancelled)
            await self._handle_biosafety(payload)

    async def _handle_biosafety(self, payload: dict) -> None:
        """Emit biosafety_state_changed when an update payload moves observable fields.

        Each LangGraph node update may include a refreshed `biosafety` snapshot;
        emitting once per real change keeps the SSE stream noise-free while still
        letting the frontend react to upgrades, downgrades and confirmation flips.
        """

        if "biosafety" not in payload:
            return
        new_state = payload.get("biosafety")
        if not isinstance(new_state, dict):
            return
        diffs = self.biosafety_changed_fields(self._last_biosafety_snapshot, new_state)
        if not diffs:
            self._last_biosafety_snapshot = dict(new_state)
            return
        await self.emit_biosafety_state_changed(
            self._last_biosafety_snapshot,
            new_state,
            changed_fields=diffs,
        )
        self._last_biosafety_snapshot = dict(new_state)

    async def _handle_steps(self, payload: dict) -> None:
        """Diff step snapshots and emit step/tool lifecycle events."""
        steps = payload.get("steps")
        if not steps:
            return

        step_index = len(steps) - 1
        step: Step = steps[step_index]
        step_id = _ensure_step_id(step, step_index)
        last_status = self.seen_status.get(step_index)
        status = step.get("status")

        if step_index not in self.seen_status:
            event_type = (
                "step_started"
                if status in ("planned", "running")
                else "step_updated"
            )
        elif status in ("done", "error") and status != last_status:
            event_type = "step_finished"
        else:
            event_type = "step_updated"
        self.seen_status[step_index] = status or ""

        serialized_step = _serialize(step)
        # Strip raw tool errors / internal jargon from the user-facing timeline
        # and rebrand the display token AIO -> AlphaTool.
        if isinstance(serialized_step.get("result_summary"), str):
            serialized_step["result_summary"] = _native_display_text(
                serialized_step["result_summary"], "result_summary"
            )
        if isinstance(serialized_step.get("thought_title"), str):
            serialized_step["thought_title"] = _native_display_text(
                serialized_step["thought_title"], "thought_title"
            )
        raw_thought_detail = serialized_step.get("thought_detail", "")
        if isinstance(raw_thought_detail, str) and raw_thought_detail:
            raw_thought_detail = _native_display_text(
                raw_thought_detail, "thought_detail"
            )
            serialized_step["thought_detail"] = raw_thought_detail
        thought_title = serialized_step.get("thought_title", "")

        # Emit a lightweight first paint so the UI can show the step title
        # immediately, then patch in the polished detail asynchronously.
        step_for_emit = {**serialized_step, "thought_detail": ""}
        await self.producer.emit(
            event_type,
            {
                "step_id": step_id,
                "step_index": step_index,
                "step": step_for_emit,
            },
        )

        # Thought polishing must never block the live step timeline.
        if raw_thought_detail and len(raw_thought_detail.strip()) > 20:
            task = asyncio.create_task(
                self._polish_and_emit_detail(
                    step_id, step_index, serialized_step,
                    raw_thought_detail, thought_title,
                )
            )
            self._async_patch_tasks.add(task)
            task.add_done_callback(self._async_patch_tasks.discard)

        # Tool events are diffed per step/tool pair so replay and live streams
        # share the same semantics.
        tool_runs = step.get("tool_runs") or []
        for run_idx, tr in enumerate(tool_runs):
            tool_run_id = tr.get("id") or f"{step_id}-tool-{run_idx}"
            key = (step_index, tool_run_id)
            prev = self.tool_snapshots.get(key)
            tr_status = tr.get("status")
            tool_event_type: Optional[str] = None
            output_chunk = None

            if prev is None:
                if tr_status:
                    tool_event_type = "tool_call_start"
            else:
                prev_status = prev.get("status")
                if tr_status in ("done", "error") and tr_status != prev_status:
                    tool_event_type = "tool_call_end"
                elif tr_status == "running" and tr.get("output") != prev.get("output"):
                    tool_event_type = "tool_call_chunk"
                    output_chunk = tr.get("output")

            if tool_event_type:
                tool_payload: dict = {
                    "step_id": step_id,
                    "step_index": step_index,
                    "tool_run_id": tool_run_id,
                    "tool": _enrich_tool_payload(tr),
                }
                # Only chunk events carry incremental output; start/end rely on
                # the enriched tool payload.
                if tool_event_type == "tool_call_chunk":
                    tool_payload["output_chunk"] = output_chunk
                await self.producer.emit(tool_event_type, tool_payload)
                if tool_event_type == "tool_call_end":
                    await self._emit_artifact_proposal_if_present(tr)

                # Charge tool usage only once the run reaches a terminal state.
                if tool_event_type == "tool_call_end" and self.usage is not None:
                    try:
                        enriched = tool_payload["tool"]
                        self.usage.record_tool_call(
                            tool_name=enriched.get("name"),
                            duration_ms=int(enriched.get("duration_ms") or 0),
                            sandbox_compute_ms=int(enriched.get("duration_ms") or 0)
                            if enriched.get("name") in ("run_code", "run_shell")
                            else 0,
                        )
                    except Exception as e:
                        logger.warning(f"[usage_collector] record_tool_call failed: {e}")
            self.tool_snapshots[key] = deepcopy(tr)

    async def _emit_artifact_proposal_if_present(self, tool_run: ToolRun) -> None:
        if tool_run.get("name") != "propose_artifact_revision":
            return
        if tool_run.get("status") != "done":
            return
        payload = _parse_tool_output_payload(tool_run.get("output"))
        if not payload or payload.get("status") != "proposal_ready":
            return

        proposed_content = str(payload.get("proposed_content") or "")
        artifact_id = str(payload.get("artifact_id") or "")
        if not proposed_content or not artifact_id:
            return
        await self.producer.emit(
            "artifact_proposal",
            {
                "artifact_id": artifact_id,
                "base_revision": payload.get("base_revision"),
                "proposed_content": proposed_content,
                "summary": _native_display_text(
                    str(payload.get("summary") or "Agent proposed artifact changes."),
                    "summary",
                ),
                "edit_source": str(payload.get("edit_source") or "agent_chat"),
                "affected_sections": payload.get("affected_sections"),
            },
        )

    async def _handle_todos(self, payload: dict) -> None:
        """Diff todo snapshots and emit upsert/delete events."""
        todos = payload.get("todos")
        if todos is None:
            return

        new_snapshot: Dict[str, Todo] = {}
        for t in todos:
            td = _todo_to_dict(t)
            for _f in ("description", "name", "result"):
                if isinstance(td.get(_f), str):
                    td[_f] = _native_display_text(td[_f], _f)
            tid = td.get("id")
            if not tid:
                continue
            new_snapshot[tid] = deepcopy(td)
            prev = self.todo_snapshots.get(tid)
            if prev != td:
                # Observe terminal-to-active regressions without hiding the real
                # state stream from the frontend.
                _TERMINAL_TODO = ("done", "failed", "cancelled", "superseded")
                _prev_status = str((prev or {}).get("status") or "")
                _new_status = str(td.get("status") or "")
                if _prev_status in _TERMINAL_TODO and _new_status not in _TERMINAL_TODO:
                    logger.warning(
                        f"[todo_state_regression] todo {tid}: "
                        f"{_prev_status} -> {_new_status} "
                        f"(run_id={self.producer.run_id}); inspect the upstream writer"
                    )
                await self.producer.emit("todo_upsert", {"todo": td})

        for tid, prev in self.todo_snapshots.items():
            if tid not in new_snapshot:
                await self.producer.emit("todo_delete", {"todo": prev})
        self.todo_snapshots = new_snapshot

    async def _handle_messages(
        self,
        payload: dict,
        raise_if_cancelled: Callable[[], Awaitable[None]],
    ) -> None:
        """Emit final token markers for completed chat or summary messages."""
        messages = payload.get("messages")
        if not messages:
            return

        for msg in messages:
            await raise_if_cancelled()
            if not isinstance(msg, BaseMessage):
                continue

            is_summary = msg.additional_kwargs.get("is_summary")
            is_chat = msg.additional_kwargs.get("is_chat")

            if is_summary or is_chat:
                await self.producer.emit(
                    "msg_token",
                    {
                        "markdown": "",
                        "is_final": True,
                        "todo_id": self.current_todo_id,
                    },
                )

    # ── Final todo flush (catch todos not yielded by streaming) ──────────

    async def flush_final_todos(self, final_todos: List[Any]) -> None:
        """Emit final todo states that were not surfaced during streaming."""
        for t in final_todos or []:
            td = _todo_to_dict(t)
            for _f in ("description", "name", "result"):
                if isinstance(td.get(_f), str):
                    td[_f] = _native_display_text(td[_f], _f)
            tid = td.get("id")
            if tid and self.todo_snapshots.get(tid) != td:
                await self.producer.emit("todo_upsert", {"todo": td})

    # ── Interrupt events ─────────────────────────────────────────────────

    async def emit_interrupt(
        self,
        interrupt_value: Any,
        current_todos: List[Any],
        plan_provenance: dict[str, Any] | None = None,
    ) -> None:
        """Emit the normalized interrupt event expected by the frontend."""
        self._interrupt_emitted = True
        if (
            isinstance(interrupt_value, dict)
            and interrupt_value.get("type") == "clarification"
        ):
            logger.info(
                f"[emit_interrupt] Clarification interrupt: "
                f"{len((interrupt_value.get('clarification', {}) or {}).get('questions', []))} questions"
            )
        payload = build_interrupt_event_payload(
            interrupt_value,
            current_todos,
            self.current_todo_id,
            "en",
            plan_provenance,
        )
        payload = _sanitize_display_payload(payload)
        # Native English is authoritative even for resumed legacy zh checkpoints.
        payload["response_language"] = "en"
        await self.producer.emit(
            "interrupt",
            payload,
        )

    # ── Biosafety state transitions (P5-4) ──────────────────────────────

    @classmethod
    def biosafety_changed_fields(
        cls,
        before: dict | None,
        after: dict | None,
    ) -> list[str]:
        """Return the subset of observable fields that differ between two states.

        Used both to decide whether an event is worth emitting and to surface to
        the UI which slot of the biosafety card actually moved.
        """

        return biosafety_changed_fields(before, after)

    async def emit_biosafety_state_changed(
        self,
        before: dict | None,
        after: dict | None,
        *,
        changed_fields: list[str] | None = None,
    ) -> bool:
        """Emit a biosafety_state_changed event when key fields move.

        The caller is responsible for snapshotting `before` and `after`. If no
        observable field changed we skip the emit so the SSE stream does not get
        flooded by every node-level state pass-through.
        """

        if not isinstance(after, dict):
            return False
        diffs = (
            list(changed_fields)
            if changed_fields
            else self.biosafety_changed_fields(before, after)
        )
        if not diffs:
            return False
        await self.producer.emit(
            "biosafety_state_changed",
            {
                "before": (
                    _sanitize_display_payload(dict(before))
                    if isinstance(before, dict)
                    else None
                ),
                "after": _sanitize_display_payload(dict(after)),
                "changed_fields": diffs,
            },
        )
        return True

    # ── Asynchronous thought polishing ───────────────────────────

    async def _polish_and_emit_detail(
        self,
        step_id: str,
        step_index: int,
        original_step: dict,
        raw_detail: str,
        title: str,
    ) -> None:
        """Polish long reasoning text and patch it into the step asynchronously."""
        try:
            polished = await polish_thought(raw_detail, title, "en")
            if (
                polished
                and not self._interrupt_emitted
                and not self._async_patches_sealed
            ):
                updated_step = {
                    **original_step,
                    "thought_detail": _native_display_text(polished, "thought_detail"),
                }
                await self.producer.emit(
                    "step_updated",
                    {
                        "step_id": step_id,
                        "step_index": step_index,
                        "step": updated_step,
                    },
                )
        except Exception as e:
            logger.debug(f"[EventDispatcher] thought polish failed, skipping: {e}")

    async def seal_async_patches(self) -> None:
        """Prevent cosmetic patches from crossing a pause or terminal fence."""

        if self._async_patches_sealed:
            return
        self._async_patches_sealed = True
        pending = [task for task in self._async_patch_tasks if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._async_patch_tasks.clear()

    # ── Transcript-visible user action events ──────────────────────────────

    async def emit_user_action(
        self,
        interrupt_value: dict | str | None,
        resume_value: str,
    ) -> None:
        """Persist a resume action as a transcript-visible `user_action` event."""
        action_type, summary, extra = _summarize_user_action(
            interrupt_value, resume_value, "en"
        )
        # Preserve the runtime-owned review binding alongside the human
        # response.  The old event only carried the review type/decision, so a
        # replay containing two cards of the same type could attach the action
        # to the wrong Todo.  These fields are metadata, never scientific
        # authority; the worker still validates the response against the
        # checkpointed interrupt on resume.
        if isinstance(interrupt_value, dict):
            review_metadata = interrupt_value.get("review")
            review_metadata = (
                review_metadata if isinstance(review_metadata, dict) else {}
            )
            bound_todo_id = str(
                interrupt_value.get("todo_id") or self.current_todo_id or ""
            ).strip()
            bound_review_type = str(
                interrupt_value.get("review_type")
                or review_metadata.get("review_type")
                or ""
            ).strip()
            if bound_todo_id:
                extra["todo_id"] = bound_todo_id
            if bound_review_type:
                extra["review_type"] = bound_review_type
            # Preserve an explicitly supplied stable identity when a future
            # interrupt producer provides one.  Do not synthesize an identity
            # from display text, since the frontend's resolver treats this
            # value as exact.
            for key in ("review_identity", "interrupt_identity"):
                identity = str(interrupt_value.get(key) or "").strip()
                if identity:
                    extra[key] = identity
                    break
        summary = _native_display_text(summary, "summary")
        await self.producer.emit(
            "user_action",
            {
                "action_type": action_type,
                "summary": summary,
                "raw_feedback": resume_value,
                "extra": extra,
            },
        )
        logger.info(f"[user_action] type={action_type} summary={summary}")
