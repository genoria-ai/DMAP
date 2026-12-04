"""Loop-safe Redis access shared by the API and worker.

``redis.asyncio`` clients own an ``asyncio.Lock`` in their connection pool.
Reusing one client after its event loop has been closed (which is common in
pytest and can also happen during an application lifecycle restart) makes the
next command fail with ``Future attached to a different loop``.  The old
module-level client therefore acted as an accidental loop affinity boundary.

The public ``global_redis`` name is kept for compatibility with all existing
callers, but it is now a very small proxy that lazily creates one Redis client
per running event loop.  Production normally has one long-lived loop and thus
still uses one pooled client; short-lived loops never borrow another loop's
connections.
"""

from __future__ import annotations

import asyncio
import weakref
from typing import Any

import redis.asyncio as aioredis
from loguru import logger

from infra.config import settings


class _LoopAwareRedis:
    """Resolve Redis commands against the currently running event loop.

    Callers intentionally continue to use the normal redis-py surface, e.g.
    ``await global_redis.exists(key)``.  Attribute lookup is synchronous, so
    selecting/creating the loop-local client cannot race with an async command
    on the same loop.
    """

    def __init__(self, url: str) -> None:
        self._url = url
        self._clients: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, aioredis.Redis
        ] = weakref.WeakKeyDictionary()

    def _client_for_current_loop(self) -> aioredis.Redis:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError as exc:
            raise RuntimeError(
                "Redis commands require a running asyncio event loop"
            ) from exc

        client = self._clients.get(loop)
        if client is not None:
            # A closed loop must never receive a command or a cleanup callback.
            # Drop the stale client and create a fresh pool for this loop.
            pool = getattr(client, "connection_pool", None)
            pool_loop = getattr(getattr(pool, "_lock", None), "_loop", None)
            if not loop.is_closed() and (
                pool_loop is None or pool_loop is loop
            ):
                return client
            self._clients.pop(loop, None)

        client = aioredis.from_url(self._url, decode_responses=True)
        self._clients[loop] = client
        return client

    def __getattr__(self, name: str) -> Any:
        # Do not cache bound methods: each lookup must resolve the client for
        # the loop that is about to await it.
        return getattr(self._client_for_current_loop(), name)

    async def aclose(self) -> None:
        """Close every loop-local pool that is still usable."""

        clients = list(self._clients.values())
        self._clients.clear()
        for client in clients:
            try:
                await client.aclose()
            except Exception as exc:  # pragma: no cover - shutdown best effort
                logger.debug("[redis] loop-local client close failed: {}", exc)

    async def close(self) -> None:
        """Compatibility alias for redis-py's historical ``close`` method."""

        await self.aclose()


global_redis = _LoopAwareRedis(settings.REDIS_URL)


async def check_redis_health() -> bool:
    """Check Redis availability with PING."""
    try:
        pong = await global_redis.ping()
        return bool(pong)
    except Exception as exc:
        logger.warning(f"[health] Redis check failed: {type(exc).__name__}: {exc}")
        return False
