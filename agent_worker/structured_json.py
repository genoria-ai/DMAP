"""Strict helpers for recovering JSON values embedded in model prose."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any


class DuplicateJSONKeyError(ValueError):
    """Raised when a JSON object repeats a key before domain validation."""


def unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise DuplicateJSONKeyError(f"duplicate JSON object key: {key}")
        value[key] = item
    return value


def load_json_strict(text: str) -> Any:
    """Decode JSON while rejecting duplicate object keys at every depth.

    Python's default decoder keeps only the final value for a repeated key. That
    is unsafe for control-plane payloads because two conflicting bindings can be
    collapsed before Pydantic or a contract validator sees them.
    """

    return json.loads(text, object_pairs_hook=unique_json_object)


def strip_markdown_json_fence(text: str) -> str:
    """Strip one outer markdown fence without changing unfenced content."""

    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped

    lines = stripped.split("\n")
    if len(lines) < 2:
        return stripped
    body = "\n".join(lines[1:])
    if body.rstrip().endswith("```"):
        body = body.rstrip()[:-3]
    return body.strip()


def iter_embedded_json_candidates(text: str) -> Iterator[tuple[Any, int, int]]:
    """Yield ``(value, start, end)`` candidates in source order.

    Callers remain responsible for validating every candidate against their
    complete domain schema.  This helper deliberately does not repair partial
    JSON or merge fragments.
    """

    if not isinstance(text, str) or not text:
        return

    decoder = json.JSONDecoder()
    seen_spans: set[tuple[int, int]] = set()
    for index, char in enumerate(text):
        if char not in "{[":
            continue
        try:
            value, end = decoder.raw_decode(text, index)
        except json.JSONDecodeError:
            continue
        span = (index, end)
        if span in seen_spans:
            continue
        seen_spans.add(span)
        if isinstance(value, (dict, list)):
            yield value, index, end


def iter_embedded_json_values(text: str) -> Iterator[Any]:
    """Yield decodable object/array values while hiding source offsets."""

    for value, _start, _end in iter_embedded_json_candidates(text):
        yield value


def json_candidate_is_top_level(text: str, start: int) -> bool:
    """Return whether ``start`` is outside any earlier unmatched JSON value."""

    stack: list[str] = []
    in_string = False
    escaped = False
    for char in text[:start]:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in "{[":
            stack.append(char)
        elif char == "}" and stack and stack[-1] == "{":
            stack.pop()
        elif char == "]" and stack and stack[-1] == "[":
            stack.pop()
    return not stack and not in_string
