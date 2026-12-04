"""Biosafety SSE transition helpers."""

from __future__ import annotations

from typing import Any


BIOSAFETY_OBSERVED_FIELDS = (
    "risk_level",
    "requires_confirmation",
    "confirmed",
    "blocked_action",
)


def biosafety_changed_fields(
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
) -> list[str]:
    """Return observable biosafety fields that differ between two states."""

    if not isinstance(after, dict):
        return []
    before_dict = before if isinstance(before, dict) else {}
    diffs: list[str] = []
    for key in BIOSAFETY_OBSERVED_FIELDS:
        if before_dict.get(key) != after.get(key):
            diffs.append(key)
    return diffs
