"""Redis-backed helpers for `Run` cancellation and status mirroring."""

from __future__ import annotations

from typing import Optional

from loguru import logger

from infra.redis import global_redis


class RunCancelled(Exception):
    """Raised when a user requests cancellation of a `Run`."""


class RunControlService:
    """Manage short-lived Redis keys used for API-worker coordination."""

    STATUS_TTL_SEC = 60 * 60 * 24
    CANCEL_TTL_SEC = 60 * 60 * 24

    def __init__(self):
        self.redis = global_redis

    @staticmethod
    def status_key(run_id: str) -> str:
        """Return the Redis key used for mirrored run status."""
        return f"run:status:{run_id}"

    @staticmethod
    def cancel_key(run_id: str) -> str:
        """Return the Redis key used for stop requests."""
        return f"run:cancel:{run_id}"

    async def set_status(self, run_id: str, status: str) -> None:
        """Mirror run status into Redis for stream fallback checks."""
        key = self.status_key(run_id)
        await self.redis.set(key, status, ex=self.STATUS_TTL_SEC)

    async def get_status(self, run_id: str) -> Optional[str]:
        """Read the mirrored run status, if present."""
        return await self.redis.get(self.status_key(run_id))

    async def request_cancel(self, run_id: str) -> None:
        """Register a stop request for the worker to observe cooperatively."""
        await self.redis.set(self.cancel_key(run_id), "1", ex=self.CANCEL_TTL_SEC)
        await self.set_status(run_id, "cancelling")
        logger.info(f"Cancel requested for run_id={run_id}")

    async def is_cancel_requested(self, run_id: str) -> bool:
        """Return whether a cancel flag currently exists for the run."""
        return bool(await self.redis.exists(self.cancel_key(run_id)))

    async def clear_cancel(self, run_id: str) -> None:
        """Remove any pending cancel flag."""
        await self.redis.delete(self.cancel_key(run_id))


run_control_service = RunControlService()
