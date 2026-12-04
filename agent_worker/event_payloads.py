"""Small payload helpers used by `EventDispatcher`.

These functions are pure normalization utilities. Keeping them outside the
dispatcher makes the dispatcher focus on stream orchestration and diff state.
"""

from __future__ import annotations

import json
import re
from typing import Any

from contracts.state import Step


# Match both a concrete sandbox artifact and the workspace root itself.  The
# latter is important because generated completion prose often says
# "workspace under /home/user/bucket:" without naming one file.  Public copy
# must never expose the private mount, even when punctuation follows the root.
_SANDBOX_PATH_RE = re.compile(
    r"`?/home/user/(?:bucket|downloads)(?:/[^\s`)*,;:]+)?/?`?",
    re.IGNORECASE,
)


def redact_sandbox_paths(content: str) -> str:
    """Replace sandbox absolute paths with display-safe filenames."""

    def _replace(m: re.Match[str]) -> str:
        raw = m.group(0).strip("`")
        name = raw.rstrip("/").rsplit("/", 1)[-1]
        if name.casefold() in {"bucket", "downloads"}:
            return "Files panel"
        if name and "." in name:
            return f"`{name}`"
        return name or m.group(0)

    return _SANDBOX_PATH_RE.sub(_replace, content)


def serialize_payload(obj: Any):
    """Serialize nested Pydantic-style objects into plain Python structures."""
    if isinstance(obj, list):
        return [serialize_payload(item) for item in obj]
    if isinstance(obj, dict):
        return {k: serialize_payload(v) for k, v in obj.items()}
    if hasattr(obj, "model_dump"):
        return obj.model_dump()
    return obj


def enrich_tool_payload(tool_run: dict) -> dict:
    """Flatten common tool fields into an event payload suited for the UI."""
    serialized = serialize_payload(tool_run)
    inp = serialized.get("input") or {}
    out = serialized.get("output")

    if isinstance(out, str):
        try:
            out = json.loads(out)
        except (json.JSONDecodeError, TypeError):
            out = {"stdout": out}

    if not isinstance(out, dict):
        out = {}

    enriched = dict(serialized)

    for key in ("command", "code", "language", "cwd"):
        if key in inp and key not in enriched:
            enriched[key] = inp[key]

    for key in ("stdout", "stderr", "exit_code", "error", "duration_ms", "results"):
        if key in out and key not in enriched:
            enriched[key] = out[key]

    logs = out.get("logs")
    if isinstance(logs, str):
        try:
            logs = json.loads(logs)
        except (json.JSONDecodeError, TypeError):
            logs = None
    if isinstance(logs, dict):
        if "stdout" not in enriched:
            stdout_lines = logs.get("stdout", [])
            enriched["stdout"] = (
                "\n".join(stdout_lines)
                if isinstance(stdout_lines, list)
                else stdout_lines
            )
        if "stderr" not in enriched:
            stderr_lines = logs.get("stderr", [])
            enriched["stderr"] = (
                "\n".join(stderr_lines)
                if isinstance(stderr_lines, list)
                else stderr_lines
            )

    return enriched


def todo_to_dict(todo) -> dict:
    """Convert a todo object or model into a plain dictionary."""

    if isinstance(todo, dict):
        return todo
    if hasattr(todo, "model_dump"):
        return todo.model_dump()
    return dict(todo)


def ensure_step_id(step: Step, fallback_index: int) -> str:
    """Return a stable step identifier for event correlation."""

    sid = step.get("step_id")
    return sid if sid else f"step-{fallback_index}"
