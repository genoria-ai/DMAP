"""Execution of one claimed LangGraph `Run`.

The queue worker imports this module after the graph is compiled and delegates
the long-running execution body here. Keeping this separate from `main.py`
preserves the worker entrypoint as queue orchestration rather than run internals.
"""

from __future__ import annotations

import asyncio
from typing import Any

from langchain_core.messages import HumanMessage
from langgraph.types import Command
from loguru import logger

from contracts.enums import AgentEventType, RunStatus
from contracts.requests import RunRequest
from contracts.state import AgentState
from infra.release_fingerprint import public_run_attestation
from infra.redis import global_redis

from agent_worker.biosafety import default_biosafety_state
from agent_worker.code_design_context import (
    build_code_design_execution_context,
    code_design_checkpoint_thread_id,
)
from agent_worker.dbtl_memory import new_dbtl_memory
from agent_worker.event_dispatcher import EventDispatcher
from agent_worker.event_producer import (
    EventProducer,
    bind_active_event_producer,
    reset_active_event_producer,
)
from agent_worker.guards.cancel import RunCancelled
from agent_worker.langfuse_ctx import (
    close_langfuse_handler,
    close_langfuse_run_context,
    compact_langfuse_state_metadata,
    compact_langfuse_trace_output,
    create_run_langfuse_handler,
    flush_langfuse,
    start_langfuse_run_context,
)
from agent_worker.run_finalizer import RunFinalizer
from agent_worker.release_attestation import get_run_release_attestation
from agent_worker.terminal_outcome import inspect_terminal_outcome
from agent_worker.usage_collector import RunUsageAccumulator
from agent_worker.user_facing_text import sanitize_user_facing_text


def _format_run_error(exc: Exception) -> str:
    """Normalize an exception into native-English user-facing run copy."""

    name = exc.__class__.__name__
    message = str(exc).strip()

    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        result = "LLM request timed out and exceeded retry attempts."
    elif not message:
        result = name
    elif message.startswith(name):
        result = message
    else:
        result = f"{name}: {message}"
    return sanitize_user_facing_text(
        result,
        lang="en",
        fallback="The run failed because of an internal execution error.",
    )


def _build_fresh_run_state(
    *,
    goal: str,
    message: str,
    code_design: dict[str, Any] | None,
    code_design_context: dict[str, Any] | None,
    artifact_context: dict[str, Any] | None,
) -> AgentState:
    """Build a complete fresh-run delta for a session-scoped checkpoint.

    Normal conversation runs intentionally reuse the session ``thread_id`` so
    the ``messages`` reducer can retain chat history.  Every other AgentState
    field is run-scoped and therefore must be written explicitly: omitting an
    optional key lets LangGraph merge a value left by the previous run into the
    new target's state.
    """

    return {
        "goal": goal,
        # ``messages`` is the sole cross-run reducer-backed field: adding the
        # new user message preserves the intended session conversation.
        "messages": [HumanMessage(content=message)],
        "steps": [],
        "todos": [],
        "current_todo": None,
        "workflow_name": None,
        "phase_plan": [],
        "active_phase": None,
        "plan_action": None,
        "routing_mode": None,
        "routing_plan_action": None,
        "intent": None,
        # The sandbox manager mounts a session-isolated host directory here.
        "workspace": "/home/user/bucket",
        "clarification": None,
        "clarification_resolutions": [],
        "code_design": dict(code_design or {}),
        "code_design_context": dict(code_design_context or {}),
        "artifact_context": dict(artifact_context or {}),
        "document_comparison_guard": None,
        "plan_provenance": {},
        "review_repair_request": None,
        "dbtl_memory": new_dbtl_memory(),
        "biosafety": default_biosafety_state(),
        "workspace_prepared_todos": [],
        "observed_document_drafts": {},
        "automatic_phase_continuation": False,
        # These bounded-completion receipts are run-scoped.  Explicitly clear
        # both on a new Run so a prior checkpoint cannot make a different
        # target look terminal, and so the declared LangGraph keys persist a
        # later Phase-01/02 handoff update.
        "phase01_terminal_handoff": None,
        "phase02_terminal_handoff": None,
        "phase03_terminal_handoff": None,
        "phase04_terminal_handoff": None,
        "phase05_terminal_handoff": None,
        "phase06_terminal_handoff": None,
        "phase07_terminal_handoff": None,
        # Keep the stable state key while making native English authoritative.
        "response_language": "en",
    }


async def _read_interrupt_value(app, config: dict):
    """Read the current interrupt payload from checkpoint state."""
    snapshot = await app.aget_state(config)
    if snapshot.tasks:
        for task in snapshot.tasks:
            if task.interrupts:
                value = task.interrupts[0].value
                # Tool-level review cards are checkpointed before the transport
                # layer adds ``todo_id``.  Carry the authoritative checkpoint
                # Todo into the resume action metadata so history replay can
                # resolve the exact card instead of matching only by review
                # type (which is ambiguous after repeated optimization or
                # multi-target fan-out).
                current_todo = (
                    snapshot.values.get("current_todo")
                    if isinstance(snapshot.values, dict)
                    else None
                )
                if (
                    isinstance(value, dict)
                    and current_todo
                    and not value.get("todo_id")
                ):
                    value = {**value, "todo_id": str(current_todo)}
                return value
    return None


async def _read_checkpoint_values(app, config: dict) -> dict[str, Any]:
    """Best-effort checkpoint read used for resume tracing metadata."""

    try:
        snapshot = await app.aget_state(config)
        values = snapshot.values
        return dict(values) if isinstance(values, dict) else {}
    except Exception as e:
        logger.debug(f"[checkpoint] failed to read values for tracing metadata: {e}")
        return {}


async def execute_run(
    app, request: RunRequest, *, worker_id: str = "worker-unidentified"
) -> None:
    """Execute one claimed run until a terminal state or interrupt."""

    run_id = str(request.run_id)
    session_id = str(request.session_id)
    user_id_str = str(request.user_id)
    code_design_metadata = (
        request.code_design.model_dump(mode="json") if request.code_design else None
    )
    artifact_context = request.artifact_context if isinstance(request.artifact_context, dict) else None
    code_design_context = (
        build_code_design_execution_context(code_design=request.code_design)
        if request.code_design
        else None
    )
    thread_id = code_design_checkpoint_thread_id(
        session_id=session_id,
        run_id=run_id,
        code_design=request.code_design,
    )
    producer = EventProducer(request.run_id)
    usage = RunUsageAccumulator(run_id=request.run_id)
    finalizer = RunFinalizer(
        run_id=request.run_id,
        session_id=request.session_id,
        user_id=user_id_str,
        tenant_id=str(request.tenant_id) if request.tenant_id else None,
        producer=producer,
        usage_accumulator=usage,
    )
    langfuse_handler = None
    langfuse_run_context = None
    producer_context_token = None
    dispatcher: EventDispatcher | None = None
    final_state_values: dict[str, Any] = {}
    base_configurable = {
        "thread_id": thread_id,
        "run_id": run_id,
        "session_id": session_id,
        "user_id": user_id_str,
        "ui_locale": getattr(request, "ui_locale", None),
        "locale_is_manual": getattr(request, "locale_is_manual", None),
    }
    if code_design_metadata is not None:
        base_configurable["code_design"] = code_design_metadata
    if code_design_context is not None:
        base_configurable["code_design_context"] = code_design_context
    if artifact_context is not None:
        base_configurable["artifact_context"] = artifact_context
    config: dict[str, Any] = {
        "configurable": base_configurable,
        "recursion_limit": request.recursion_limit,
    }

    async def _seal_dispatcher_patches() -> None:
        if dispatcher is None:
            return
        seal = getattr(dispatcher, "seal_async_patches", None)
        if callable(seal):
            await seal()

    try:
        producer_context_token = bind_active_event_producer(producer)
        if request.is_resume:
            # Keep event `order` monotonic across the resume boundary so a
            # reconnect does not filter post-resume events.  Binding and seeding
            # live inside this try so constructor/seed failures cannot leak a
            # producer into a reused worker task context.
            seeded_order = await producer.seed_seq_from_stream()
            if not isinstance(seeded_order, int) or seeded_order <= 0:
                raise RuntimeError(
                    "resume event order could not be recovered from prior evidence"
                )
        collected_attestation = await get_run_release_attestation(
            worker_id=worker_id,
            is_resume=request.is_resume,
            execution_segment_id=request.execution_segment_id,
        )
        release_attestation = await finalizer.record_release_attestation(
            collected_attestation
        )
        public_attestation = public_run_attestation(release_attestation)
        if public_attestation is None:
            raise RuntimeError("run release attestation was not persisted")
        await producer.emit(
            AgentEventType.RELEASE_ATTESTATION.value,
            {"attestation": public_attestation},
            persist_required=True,
        )
        # Resume segments must add to, and report, totals already persisted at
        # the previous interrupt boundary.
        await usage.hydrate_from_db()
        checkpoint_values = (
            await _read_checkpoint_values(app, {"configurable": base_configurable})
            if request.is_resume
            else {}
        )
        effective_goal = request.goal or str(checkpoint_values.get("goal") or "")
        state_trace_metadata = compact_langfuse_state_metadata(
            checkpoint_values,
            fallback_goal=effective_goal,
            is_resume=request.is_resume,
            resume_value=request.resume_value,
        )

        # Build tracing metadata so retries and resumes stay on one trace.
        langfuse_handler, langfuse_metadata, langfuse_trace_name = (
            create_run_langfuse_handler(
                run_id=run_id,
                session_id=session_id,
                user_id=user_id_str,
                goal=effective_goal,
                state_metadata=state_trace_metadata,
            )
        )
        langfuse_run_context = start_langfuse_run_context(
            trace_name=langfuse_trace_name,
            metadata=langfuse_metadata,
            goal=effective_goal,
        )

        config.update(
            {
                "run_name": langfuse_trace_name,
                "tags": langfuse_metadata.get("langfuse_tags", []),
                "callbacks": [langfuse_handler] if langfuse_handler else [],
                "metadata": langfuse_metadata,
            }
        )

        await finalizer.capture_baseline()

        dispatcher = EventDispatcher(
            producer=producer,
            run_id=run_id,
            session_id=session_id,
            user_id=user_id_str,
            flush_artifacts=finalizer.flush_run_artifacts,
            usage_accumulator=usage,
        )
        # Resumed legacy checkpoints can still carry response_language=zh. The
        # dispatcher boundary is authoritative and always emits native English.
        dispatcher.response_language = "en"

        # Resume restores checkpointed state. Fresh runs construct a new state bag.
        if request.is_resume:
            logger.info(f"Resuming run {run_id} with value: {request.resume_value}")
            dispatcher.prime_execution_snapshots(checkpoint_values)
            # Persist the resume action into the event stream before graph execution
            # continues so history replay sees the same conversation boundary.
            try:
                interrupt_value = await _read_interrupt_value(app, config)
                await dispatcher.emit_user_action(
                    interrupt_value=interrupt_value,
                    resume_value=request.resume_value or "approved",
                )
            except Exception as e:
                logger.warning(f"[emit_user_action] failed: {e}")
            state_or_command = Command(resume=request.resume_value or "approved")
        else:
            initial_goal = (
                code_design_context["initial_goal"]
                if code_design_context is not None
                else request.goal
            )
            initial_message = (
                code_design_context["prompt_brief"]
                if code_design_context is not None
                else request.goal
            )
            state_or_command = _build_fresh_run_state(
                goal=initial_goal,
                message=initial_message,
                code_design=code_design_metadata,
                code_design_context=code_design_context,
                artifact_context=artifact_context,
            )
            dispatcher.init_todo_snapshots(state_or_command.get("todos", []))
            dispatcher.prime_biosafety_snapshot(state_or_command.get("biosafety"))

        async def _raise_if_cancelled():
            if await global_redis.exists(f"run:cancel:{run_id}"):
                raise RunCancelled(f"Run cancelled: {run_id}")

        await _raise_if_cancelled()

        # Stream LangGraph output modes through the high-level event translator.
        async for event in app.astream(
            state_or_command,
            stream_mode=["updates", "messages", "values"],
            config=config,
        ):
            await _raise_if_cancelled()

            if not (isinstance(event, tuple) and len(event) == 2):
                continue

            mode_name, event_data = event

            if mode_name == "messages":
                await dispatcher.handle_messages_mode(event_data)
            elif mode_name == "updates":
                await dispatcher.handle_updates_mode(
                    event_data,
                    raise_if_cancelled=_raise_if_cancelled,
                )
            # `values` mode is intentionally ignored here. Durable history and UI
            # rendering are driven by `updates` and `messages`.

        # After the stream exhausts, LangGraph may still be paused at an
        # interrupt boundary. That is a resumable checkpoint, not completion.
        snapshot = await app.aget_state(config)
        final_state_values = (
            dict(snapshot.values) if isinstance(snapshot.values, dict) else {}
        )
        if snapshot.next and snapshot.tasks:
            for task in snapshot.tasks:
                if task.interrupts:
                    interrupt_value = task.interrupts[0].value
                    current_todos = snapshot.values.get("todos", [])
                    await _seal_dispatcher_patches()
                    await dispatcher.emit_interrupt(
                        interrupt_value,
                        current_todos,
                        snapshot.values.get("plan_provenance")
                        if isinstance(snapshot.values, dict)
                        else None,
                    )
                    await finalizer.flush_run_artifacts()
                    interrupt_biosafety = (
                        snapshot.values.get("biosafety")
                        if isinstance(snapshot.values, dict)
                        else None
                    )
                    await finalizer.finalize_run(
                        RunStatus.INTERRUPT_WAITING,
                        ended=False,
                        biosafety_snapshot=interrupt_biosafety,
                    )
                    await finalizer.emit_stream_paused()
                    close_langfuse_handler(
                        langfuse_handler,
                        status_message="Run interrupted waiting for review.",
                    )
                    close_langfuse_run_context(
                        langfuse_run_context,
                        status_message="Run interrupted waiting for review.",
                        output=compact_langfuse_trace_output(
                            status=RunStatus.INTERRUPT_WAITING.value,
                            state_values=snapshot.values
                            if isinstance(snapshot.values, dict)
                            else {},
                        ),
                    )
                    flush_langfuse()
                    logger.info(f"Run {run_id} interrupted, waiting for review.")
                    return

        # Final todo flush ensures history replay sees terminal todo states even
        # if the last update was not emitted through streaming callbacks.
        try:
            final_state = await app.aget_state(config)
            final_state_values = (
                dict(final_state.values) if isinstance(final_state.values, dict) else {}
            )
        except Exception as exc:
            # The post-stream snapshot above is authoritative enough to derive
            # an outcome.  Never replace it with an empty dict (which is a
            # legitimate chat-only success shape) merely because the optional
            # second read failed.
            logger.warning(
                "Final checkpoint refresh failed; using the post-stream "
                "snapshot for terminal classification: {}",
                repr(exc),
            )
        try:
            await dispatcher.flush_final_todos(final_state_values.get("todos", []))
        except Exception as exc:
            logger.warning("Final todo event flush failed: {}", repr(exc))
        await _seal_dispatcher_patches()

        terminal_outcome = inspect_terminal_outcome(final_state_values)
        if not terminal_outcome.succeeded:
            reason = (
                "A required workflow step failed"
                if terminal_outcome.kind == "failed"
                else "The workflow ended with an unfinished required step"
            )
            if terminal_outcome.item_label:
                reason = f"{reason}: {terminal_outcome.item_label}"
            if terminal_outcome.detail:
                reason = f"{reason}. {terminal_outcome.detail}"
            reason = sanitize_user_facing_text(
                reason,
                lang="en",
                fallback="A required workflow step did not complete successfully.",
            )

            await finalizer.flush_run_artifacts()
            await finalizer.finalize_run(
                RunStatus.FAILED,
                error_message=reason,
                biosafety_snapshot=final_state_values.get("biosafety"),
            )
            await producer.emit("error", {"message": reason})
            await finalizer.emit_stream_end(reason="error")
            close_langfuse_handler(langfuse_handler, status_message=reason)
            close_langfuse_run_context(
                langfuse_run_context,
                status_message=reason,
                output=compact_langfuse_trace_output(
                    status=RunStatus.FAILED.value,
                    state_values=final_state_values,
                    error=reason,
                ),
            )
            flush_langfuse()
            logger.error(f"Run {run_id} ended with an invalid terminal state: {reason}")
            return

        await finalizer.flush_run_artifacts()
        await finalizer.finalize_run(
            RunStatus.COMPLETED,
            biosafety_snapshot=final_state_values.get("biosafety"),
            artifact_state=final_state_values,
        )
        await finalizer.emit_stream_end(reason="completed")
        close_langfuse_handler(langfuse_handler, status_message="Run completed.")
        close_langfuse_run_context(
            langfuse_run_context,
            status_message="Run completed.",
            output=compact_langfuse_trace_output(
                status=RunStatus.COMPLETED.value,
                state_values=final_state_values,
            ),
        )
        flush_langfuse()
        logger.info(f"Run {run_id} completed successfully.")

    except RunCancelled:
        logger.info(f"Run {run_id} cancelled by user.")
        await _seal_dispatcher_patches()
        await finalizer.flush_run_artifacts()
        # Capture the latest biosafety view; the graph may have escalated before cancel.
        try:
            cancel_snapshot = await app.aget_state(config)
            cancel_state_values = (
                dict(cancel_snapshot.values)
                if isinstance(cancel_snapshot.values, dict)
                else final_state_values
            )
        except Exception:
            cancel_state_values = final_state_values
        await finalizer.finalize_run(
            RunStatus.CANCELLED,
            stop_reason="user_stop",
            biosafety_snapshot=cancel_state_values.get("biosafety"),
        )
        await producer.emit("run_cancelled", {"reason": "user_stop"})
        await finalizer.emit_stream_end(reason="cancelled")
        close_langfuse_handler(langfuse_handler, status_message="Run cancelled.")
        close_langfuse_run_context(
            langfuse_run_context,
            status_message="Run cancelled.",
            output=compact_langfuse_trace_output(
                status=RunStatus.CANCELLED.value,
                state_values=final_state_values,
            ),
        )
        flush_langfuse()

    except Exception as e:
        error_message = _format_run_error(e)
        logger.exception(f"Run {run_id} failed: {error_message}")
        await _seal_dispatcher_patches()
        await finalizer.flush_run_artifacts()
        # Preserve the latest biosafety view for failure auditing.
        try:
            fail_snapshot = await app.aget_state(config)
            fail_state_values = (
                dict(fail_snapshot.values)
                if isinstance(fail_snapshot.values, dict)
                else final_state_values
            )
        except Exception:
            fail_state_values = final_state_values
        await finalizer.finalize_run(
            RunStatus.FAILED,
            error_message=error_message,
            biosafety_snapshot=fail_state_values.get("biosafety"),
        )
        # Emit the terminal error before the usage-bearing stream_end event.
        await producer.emit("error", {"message": error_message})
        await finalizer.emit_stream_end(reason="error")
        close_langfuse_handler(langfuse_handler, status_message=error_message)
        close_langfuse_run_context(
            langfuse_run_context,
            status_message=error_message,
            output=compact_langfuse_trace_output(
                status=RunStatus.FAILED.value,
                state_values=final_state_values,
                error=error_message,
            ),
        )
        flush_langfuse()
    finally:
        await _seal_dispatcher_patches()
        if producer_context_token is not None:
            reset_active_event_producer(producer_context_token)
