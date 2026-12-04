"""Offline-only AlphaTool handoff boundary.

The current product does not own or control a physical AlphaTool device. The
automation chain may build and validate an *offline* export bundle, but it must
never turn a sample/demo endpoint into a real network side effect. Keep this
small compatibility module so historical plans that still call the stateful
tool receive a deterministic, non-error result.
"""

from __future__ import annotations

from typing import Any

from agent_worker.i18n import t


def device_endpoint_configured(endpoint: str | None = None) -> str:
    """Return an empty endpoint because physical delivery is not supported.

    ``endpoint`` is deliberately ignored. This makes the safety property local
    and testable even when a stale environment variable or a model-provided URL
    is present.
    """

    del endpoint
    return ""


async def deliver_to_alphatool(
    protocol_path: str | None = None,
    *,
    protocol: dict[str, Any] | None = None,
    script_text: str | None = None,
    script_path: str | None = None,
    endpoint: str | None = None,
    session_id: str | None = None,
    lang: str = "en",
) -> dict[str, Any]:
    """Return the offline handoff result without file or network I/O.

    Parameters are retained for API compatibility with old checkpoints. They
    are intentionally unused: validation belongs to the offline export build,
    and this legacy delivery boundary cannot contact hardware.
    """

    del protocol_path, protocol, script_text, script_path, endpoint, session_id
    return {
        "status": "no_device",
        "mode": "demo_only",
        "network_attempted": False,
        "message": t("device.no_endpoint", lang),
    }
