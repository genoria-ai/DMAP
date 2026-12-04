"""Typed helpers for interpreting human review decisions.

Fresh review flows authorize a transition only when the submitted action is an
exact action declared by the card that was shown to the user. Historical
prefix-shaped responses are intentionally isolated in the explicitly named
legacy adapter at the bottom of this module.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any


_CANONICAL_APPROVAL_ACTION = "approved"


def _json_value(value: Any) -> Any:
    """Decode one JSON-encoded response without interpreting free text."""

    if not isinstance(value, str):
        return value
    text = value.strip()
    if not text or text.startswith("feedback:"):
        return text
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return text


def review_decision_action_id(value: Any) -> str | None:
    """Return one unambiguous, exact action identifier.

    ``action``, ``id``, and ``decision`` are accepted transport aliases. When
    more than one is present they must identify the same action. ``status`` is
    consulted only when none of those action fields exists, so a trusted result
    envelope such as ``{"status": "success", "decision": "approved"}``
    remains unambiguous. A bare ``{"approved": true}`` is deliberately not an
    action: fresh authorization must name the action that the current card
    declared.
    """

    payload = _json_value(value)
    if isinstance(payload, str):
        action_id = payload.strip()
        if not action_id or action_id.startswith("feedback:"):
            return None
        return action_id
    if not isinstance(payload, Mapping):
        return None

    action_ids: list[str] = []
    for key in ("action", "id", "decision"):
        raw = payload.get(key)
        if not isinstance(raw, str) or not raw.strip():
            continue
        action_ids.append(raw.strip())
    if not action_ids:
        raw_status = payload.get("status")
        if isinstance(raw_status, str) and raw_status.strip():
            action_ids.append(raw_status.strip())
    if not action_ids or len(set(action_ids)) != 1:
        return None
    return action_ids[0]


def _card_effect_action_ids(
    review_card: Mapping[str, Any],
    *,
    effect: str,
) -> set[str]:
    """Return exact actions carrying one declared control-plane effect.

    ``effect`` is control-plane metadata validated and preserved by the skill
    interaction loader. Button color, label text, and action-name prefixes are
    display concerns and can never grant approval authority.
    """

    options = review_card.get("options")
    if not isinstance(options, list):
        return set()

    effect_ids: set[str] = set()
    seen_ids: set[str] = set()
    for option in options:
        if not isinstance(option, Mapping):
            return set()
        option_id = str(option.get("id") or "").strip()
        option_value = str(option.get("value") or option_id).strip()
        if not option_id or option_value != option_id or option_id in seen_ids:
            return set()
        seen_ids.add(option_id)
        if str(option.get("effect") or "").strip() == effect:
            effect_ids.add(option_id)
    return effect_ids


def review_decision_has_effect(
    value: Any,
    *,
    review_card: Mapping[str, Any],
    effect: str,
) -> bool:
    """Return whether an exact offered action carries ``effect``.

    Labels, button variants, response prefixes, and transport field names do
    not authorize a transition. The action must be present on the exact card
    and carry the requested typed effect.
    """

    action_id = review_decision_action_id(value)
    if action_id is None:
        return False
    return action_id in _card_effect_action_ids(review_card, effect=effect)


def review_decision_is_approved(
    value: Any,
    *,
    review_card: Mapping[str, Any] | None = None,
    allowed_action_ids: Iterable[str] | None = None,
) -> bool:
    """Return whether ``value`` grants the exact requested approval.

    Skill-owned reviews should pass ``review_card``. The selected action must
    be one of that card's offered options and that option must explicitly carry
    ``effect="approve"``. System-owned boundaries such as plan and contextual
    safety review may instead pass their small, explicit
    ``allowed_action_ids`` contract.

    The no-context form recognizes only the canonical ``approved`` action. It
    exists for persisted trusted result envelopes; it does not recognize UI
    aliases, boolean shortcuts, or action-name prefixes.
    """

    action_id = review_decision_action_id(value)
    if action_id is None:
        return False

    if review_card is not None:
        declared = _card_effect_action_ids(review_card, effect="approve")
        if allowed_action_ids is not None:
            explicit = {
                candidate.strip()
                for candidate in allowed_action_ids
                if isinstance(candidate, str) and candidate.strip()
            }
            declared &= explicit
        return action_id in declared

    if allowed_action_ids is not None:
        declared = {
            candidate.strip()
            for candidate in allowed_action_ids
            if isinstance(candidate, str) and candidate.strip()
        }
        return action_id in declared

    return action_id == _CANONICAL_APPROVAL_ACTION


# Compatibility is intentionally opt-in. Do not use this adapter for a fresh
# interrupt or for a card that has an interaction contract.
_LEGACY_APPROVED_VALUES = {
    "approved",
    "approve",
    "approve_continue",
    "accepted",
    "accept",
    "accept_current",
    "confirm",
    "confirmed",
    "confirm_continue",
    "confirm_approved",
}
_LEGACY_APPROVAL_PREFIXES = (
    "approved_",
    "approve_",
    "accepted_",
    "accept_",
    "confirmed_",
    "confirm_",
)


def legacy_review_decision_is_approved(value: Any) -> bool:
    """Interpret an approval-shaped response from a known legacy checkpoint.

    This preserves read compatibility only. Callers must first establish that
    the response belongs to a legacy checkpoint; using this function for a
    fresh review would reintroduce the prefix-based authorization bug.
    """

    payload = _json_value(value)
    if isinstance(payload, Mapping):
        approved = payload.get("approved")
        if isinstance(approved, bool):
            return approved
    action_id = review_decision_action_id(payload)
    if action_id is None:
        return False
    normalized = action_id.casefold()
    return normalized in _LEGACY_APPROVED_VALUES or normalized.startswith(
        _LEGACY_APPROVAL_PREFIXES
    )


__all__ = [
    "legacy_review_decision_is_approved",
    "review_decision_action_id",
    "review_decision_has_effect",
    "review_decision_is_approved",
]
