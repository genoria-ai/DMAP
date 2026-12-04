"""Content-free timings for node phases and observable LLM callbacks.

These are worker diagnostics, not workflow/SSE events. Runnable wall time cannot
by itself distinguish provider queueing, network transport, prompt prefill, or
reasoning. First-token timings are available only when text callbacks occur;
OpenAI SDK retries are not assumed to emit LangChain retry callbacks.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.runnables import RunnableConfig
from langchain_core.runnables.config import merge_configs
from loguru import logger


def _run_id(config: RunnableConfig | None) -> str | None:
    configurable = (config or {}).get("configurable") or {}
    value = configurable.get("run_id")
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,120}", value):
        return value
    return None


def _emit(payload: dict[str, Any]) -> None:
    logger.bind(node_latency=payload).info(
        "[node_latency] {}", json.dumps(payload, sort_keys=True)
    )


def log_node_phase(
    *,
    node: str,
    phase: str,
    started_at: float,
    config: RunnableConfig | None,
) -> None:
    """Time a named node phase without logging its inputs or outputs."""
    _emit(
        {
            "event": "node_phase",
            "node": node,
            "phase": phase,
            "run_id": _run_id(config),
            "elapsed_ms": round(max(0.0, time.monotonic() - started_at) * 1000, 3),
        }
    )


def log_retry_wait(
    *,
    node: str,
    attempt: int,
    delay_seconds: float,
    error: BaseException | None,
    config: RunnableConfig | None,
) -> None:
    _emit(
        {
            "event": "retry_wait",
            "node": node,
            "run_id": _run_id(config),
            "attempt": attempt,
            "delay_seconds": delay_seconds,
            "error_type": type(error).__name__ if error is not None else None,
        }
    )


class LLMAttemptDiagnostics(AsyncCallbackHandler):
    """Measure one existing outer attempt; never initiate requests or retries."""

    def __init__(
        self,
        *,
        node: str,
        attempt: int,
        max_attempts: int,
        timeout_seconds: float,
        config: RunnableConfig | None,
        input_sizes: dict[str, int] | None = None,
    ) -> None:
        self.started_at = time.monotonic()
        self.phase = "model_invoke"
        self.model_started_at: float | None = None
        self.first_text_token_at: float | None = None
        self.model_elapsed_ms: float | None = None
        self.model_start_callbacks = 0
        self.text_token_callbacks = 0
        self.retry_callbacks = 0
        self.usage: dict[str, int] = {}
        self.base = {
            "node": node,
            "run_id": _run_id(config),
            "attempt": attempt,
            "max_attempts": max_attempts,
            "timeout_seconds": timeout_seconds,
            "input_sizes": dict(input_sizes or {}),
        }
        self.finished = False
        self._log("attempt_start")

    def with_callbacks(self, config: RunnableConfig | None) -> RunnableConfig:
        # Copy/merge managers as well as callback lists; never replace existing
        # LangGraph streaming/usage handlers or mutate their parent config.
        return merge_configs(config, {"callbacks": [self]})

    def _log(self, event: str, **details: Any) -> None:
        now = time.monotonic()
        elapsed = max(0.0, now - self.started_at)
        first_token_ms = (
            round(max(0.0, self.first_text_token_at - self.started_at) * 1000, 3)
            if self.first_text_token_at is not None
            else None
        )
        _emit(
            {
                **self.base,
                "event": event,
                "phase": self.phase,
                "elapsed_ms": round(elapsed * 1000, 3),
                "model_elapsed_ms": self.model_elapsed_ms,
                "model_start_ms": (
                    round(max(0.0, self.model_started_at - self.started_at) * 1000, 3)
                    if self.model_started_at is not None
                    else None
                ),
                "first_text_token_ms": first_token_ms,
                "after_first_text_token_ms": (
                    round(max(0.0, now - self.first_text_token_at) * 1000, 3)
                    if self.first_text_token_at is not None
                    else None
                ),
                "text_token_callbacks": self.text_token_callbacks,
                "model_start_callbacks": self.model_start_callbacks,
                "retry_callbacks": self.retry_callbacks,
                "usage": dict(self.usage),
                **details,
            }
        )

    async def on_chat_model_start(self, *args: Any, **kwargs: Any) -> None:
        if self.finished:
            return
        self.model_start_callbacks += 1
        if self.model_started_at is None:
            self.model_started_at = time.monotonic()

    async def on_llm_new_token(self, token: str, **kwargs: Any) -> None:
        if self.finished or not token:
            return
        self.text_token_callbacks += 1
        if self.first_text_token_at is None:
            self.first_text_token_at = time.monotonic()
            self._log("first_text_token")

    async def on_retry(self, *args: Any, **kwargs: Any) -> None:
        if self.finished:
            return
        self.retry_callbacks += 1
        self._log("retry_callback")

    def model_returned(self, response: Any, *, next_phase: str) -> None:
        self.model_elapsed_ms = round(
            max(0.0, time.monotonic() - self.started_at) * 1000, 3
        )
        usage = getattr(response, "usage_metadata", None)
        if isinstance(usage, dict):
            self.usage = {
                key: value
                for key in ("input_tokens", "output_tokens", "total_tokens")
                if isinstance((value := usage.get(key)), int)
                and not isinstance(value, bool)
                and value >= 0
            }
        self.phase = next_phase
        self._log("model_returned")

    def finish(self, outcome: str, *, error: BaseException | None = None) -> None:
        if self.finished:
            return
        self.finished = True
        self._log(
            "attempt_end",
            outcome=outcome,
            error_type=type(error).__name__ if error is not None else None,
            timing_scope="runnable_wall_time_and_observable_callbacks",
        )
