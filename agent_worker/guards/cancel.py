"""Cancellation guard that checks Redis for a `Run` cancellation signal.

This module is decoupled from api_service and depends directly on `infra.redis`.
"""

from __future__ import annotations

from typing import Optional

from langchain_core.runnables import RunnableConfig

from infra.redis import global_redis


class RunCancelled(Exception):
    """Raised when the user cancels a `Run`."""

    pass


def extract_run_id(config: Optional[RunnableConfig]) -> Optional[str]:
    if not config:
        return None
    configurable = config.get("configurable", {})
    run_id = configurable.get("run_id")
    if isinstance(run_id, str) and run_id:
        return run_id
    return None


async def raise_if_run_cancelled(config: Optional[RunnableConfig]) -> None:
    run_id = extract_run_id(config)
    if not run_id:
        return
    if await global_redis.exists(f"run:cancel:{run_id}"):
        raise RunCancelled(f"Run cancelled: {run_id}")
