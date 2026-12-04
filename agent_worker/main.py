"""Worker entry point for dequeuing and executing `Run` records.

The worker intentionally remains stateless between dequeues. Persistent
ownership, checkpoints, history, artifacts, and cancellation signals live in
external systems, allowing execution to recover after interruption or restart
without relying on in-memory state.
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import uuid
from pathlib import Path

from loguru import logger

# Ensure project-root modules import correctly when launched as a script.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from contracts.requests import RunRequest
from infra.redis import global_redis
from infra.r2_client import ensure_global_bucket

from agent_worker.graph import create_checkpointer, get_app
from agent_worker.run_executor import execute_run
from agent_worker.worker_lifecycle import (
    claim_run,
    orphan_recovery_loop,
    recover_orphaned_runs,
    sandbox_cleanup_loop,
    seed_worker_heartbeat,
    worker_heartbeat_loop,
)

# ── Constants ─────────────────────────────────────────────────────────

QUEUE_NAME = "queue:agent_runs"
WORKER_ID = f"worker-{uuid.uuid4().hex[:8]}"
BRPOP_TIMEOUT = 5


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning(f"Invalid int env {name}={raw!r}, fallback to {default}")
        return default


def worker_concurrency_from_env() -> int:
    """Return configured per-process run concurrency, capped for local stability."""

    return max(1, min(_int_env("AGENT_WORKER_CONCURRENCY", 10), 10))


WORKER_CONCURRENCY = worker_concurrency_from_env()

# ── Graceful shutdown ─────────────────────────────────────────────────

_shutdown_event = asyncio.Event()


def _request_shutdown(sig, _frame):
    """Request a graceful shutdown from a process signal handler."""

    logger.info(f"Received signal {sig}, requesting graceful shutdown...")
    _shutdown_event.set()


# ── Core worker loop ─────────────────────────────────────────────────


async def _execute_claimed_run(app, request: RunRequest) -> None:
    claimed = await claim_run(
        request.run_id,
        WORKER_ID,
        request.execution_segment_id,
    )
    if not claimed:
        logger.warning(f"Run {request.run_id} already claimed, skipping.")
        return
    await execute_run(app, request, worker_id=WORKER_ID)


def _collect_finished_tasks(in_flight: set[asyncio.Task]) -> set[asyncio.Task]:
    finished = {task for task in in_flight if task.done()}
    for task in finished:
        try:
            task.result()
        except asyncio.CancelledError:
            logger.info("In-flight run task cancelled.")
        except Exception as exc:
            logger.exception(f"In-flight run task failed: {exc}")
    return in_flight - finished


def _configure_file_logging() -> None:
    """Persist worker logs for P1.1 (`./logs:/app/logs` is mounted by Compose).

    Forensic motivation: five worker_lost crashes left no durable logs because
    only Docker logs existed and container replacement discarded them. When
    WORKER_LOG_DIR is set, rotate persisted logs by day and size; otherwise
    preserve the original behavior.

    Filenames include hostname and WORKER_ID. Compose supports multiple replicas
    sharing `./logs`, while Loguru has no cross-process lock; identical filenames
    would interleave writes and rotations could delete another process's active
    file. Per-replica files eliminate that conflict.
    """
    log_dir = os.getenv("WORKER_LOG_DIR", "").strip()
    if not log_dir:
        return
    try:
        import socket

        Path(log_dir).mkdir(parents=True, exist_ok=True)
        logger.add(
            os.path.join(
                log_dir,
                f"worker_{socket.gethostname()}_{WORKER_ID}_{{time:YYYY-MM-DD}}.log",
            ),
            rotation="50 MB",
            retention="14 days",
            level=os.getenv("WORKER_LOG_LEVEL", "INFO"),
            enqueue=True,
            encoding="utf-8",
        )
        logger.info(f"[worker] file logging enabled: {log_dir}")
    except Exception as e:  # noqa: BLE001 — log persistence must not block startup
        logger.warning(f"[worker] file logging disabled: {e}")


async def worker_loop() -> None:
    """Continuously dequeue, claim, and execute pending `Run` records."""

    _configure_file_logging()
    logger.info(f"Worker {WORKER_ID} starting with concurrency={WORKER_CONCURRENCY}...")

    # Ensure object storage is ready before the first Run that needs artifact sync.
    try:
        ensure_global_bucket()
    except Exception as e:
        logger.warning(f"Failed to ensure global bucket: {e}")

    await create_checkpointer()
    app = get_app()
    logger.info("LangGraph compiled successfully.")

    heartbeat_task = asyncio.create_task(
        worker_heartbeat_loop(_shutdown_event, WORKER_ID)
    )
    await seed_worker_heartbeat(WORKER_ID)
    await recover_orphaned_runs(WORKER_ID)

    cleanup_task = asyncio.create_task(sandbox_cleanup_loop(_shutdown_event))
    orphan_task = asyncio.create_task(
        orphan_recovery_loop(_shutdown_event, WORKER_ID)
    )

    in_flight: set[asyncio.Task] = set()

    while not _shutdown_event.is_set():
        in_flight = _collect_finished_tasks(in_flight)
        if len(in_flight) >= WORKER_CONCURRENCY:
            done, pending = await asyncio.wait(
                in_flight,
                timeout=1,
                return_when=asyncio.FIRST_COMPLETED,
            )
            in_flight = set(pending)
            for task in done:
                try:
                    task.result()
                except asyncio.CancelledError:
                    logger.info("In-flight run task cancelled.")
                except Exception as exc:
                    logger.exception(f"In-flight run task failed: {exc}")
            continue

        try:
            raw = await global_redis.brpop(QUEUE_NAME, timeout=BRPOP_TIMEOUT)
            if raw is None:
                continue

            _queue_name, payload_str = raw
            request = RunRequest.model_validate_json(payload_str)
            logger.info(
                f"Dequeued run {request.run_id} "
                f"(session={request.session_id}, resume={request.is_resume})"
            )

            in_flight.add(asyncio.create_task(_execute_claimed_run(app, request)))

        except asyncio.CancelledError:
            logger.info("Worker loop cancelled.")
            break
        except Exception as e:
            logger.exception(f"Unexpected error in worker loop: {e}")
            await asyncio.sleep(1)

    if in_flight:
        logger.info(f"Waiting for {len(in_flight)} in-flight run(s) to finish...")
        await asyncio.gather(*in_flight, return_exceptions=True)

    for task in (cleanup_task, orphan_task, heartbeat_task):
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    logger.info(f"Worker {WORKER_ID} stopped.")


# ── Entrypoint ────────────────────────────────────────────────────────


async def main() -> None:
    """Install signal handlers and start the worker loop."""

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _request_shutdown, sig, None)
    await worker_loop()


if __name__ == "__main__":
    asyncio.run(main())
