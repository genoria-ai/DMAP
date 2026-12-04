"""Redis-backed tenant run concurrency slots.

The API acquires a slot before enqueueing an external tenant run. The worker
releases the same run ID when execution reaches a non-active state.
"""

from __future__ import annotations

from loguru import logger

from infra.redis import global_redis


CONCURRENCY_SLOT_TTL_SECONDS = 6 * 3600

_ACQUIRE_RUN_SLOT_LUA = """
local key = KEYS[1]
local run_id = ARGV[1]
local limit = tonumber(ARGV[2])
local ttl_seconds = tonumber(ARGV[3])

if redis.call('SISMEMBER', key, run_id) == 1 then
    redis.call('EXPIRE', key, ttl_seconds)
    return {1, redis.call('SCARD', key)}
end

local current = redis.call('SCARD', key)
if current >= limit then
    redis.call('EXPIRE', key, ttl_seconds)
    return {0, current}
end

redis.call('SADD', key, run_id)
redis.call('EXPIRE', key, ttl_seconds)
return {1, current + 1}
"""


def _concurrency_key(tenant_id: str) -> str:
    return f"ratelimit:concurrent_runs:{tenant_id}"


async def acquire_concurrent_run(
    tenant_id: str,
    run_id: str,
    limit: int,
) -> bool:
    """Try to reserve one run slot for a tenant.

    The operation is idempotent per `run_id`, so retries for the same run do
    not consume additional capacity.
    """

    if limit <= 0:
        return True

    try:
        result = await global_redis.eval(
            _ACQUIRE_RUN_SLOT_LUA,
            1,
            _concurrency_key(tenant_id),
            run_id,
            str(limit),
            str(CONCURRENCY_SLOT_TTL_SECONDS),
        )
        return bool(result[0])
    except Exception as exc:
        logger.warning(f"[run_concurrency] acquire failed, fail-open: {exc}")
        return True


async def release_concurrent_run(tenant_id: str, run_id: str) -> None:
    """Release a previously reserved tenant run slot.

    `SREM` makes the release idempotent for repeated terminalization, orphan
    recovery, and stop races.
    """

    key = _concurrency_key(tenant_id)
    try:
        await global_redis.srem(key, run_id)
        if await global_redis.scard(key) == 0:
            await global_redis.delete(key)
    except Exception as exc:
        logger.warning(f"[run_concurrency] release failed: {exc}")


async def current_concurrent_run(tenant_id: str) -> int:
    """Return the number of active run slots currently held by a tenant."""

    try:
        return int(await global_redis.scard(_concurrency_key(tenant_id)))
    except Exception:
        return 0
