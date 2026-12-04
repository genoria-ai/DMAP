from __future__ import annotations

import json
import os
from collections.abc import Mapping
from typing import Any, Iterable, List, Literal

from loguru import logger
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage


def flatten_tool_history_enabled() -> bool:
    """Return the LLM_FLATTEN_TOOL_HISTORY switch (GLM=1, Qwen=0).

    Production-history experiments on 2026-08-21 used ten rounds per shape:
    - GLM produced prose in 10/10 cases with native tool messages; flattening
      materially improved structured output.
    - Do not enable json_object on the Zhipu coding endpoint. A/B testing on
      2026-08-23 confirmed that it silently removes the literal ``json`` token
      from tool strings.
    - Qwen passed 6/6 production-history checks with native tool messages and
      needs no flattening. Set this to 0 when switching back to Qwen; the path is
      byte-identical to the validated implementation.
    """
    return os.getenv("LLM_FLATTEN_TOOL_HISTORY", "").strip().lower() in ("1", "true", "yes")


HistorySchemaMode = Literal["executor", "planner"]


def _history_tool_call(call: Any) -> dict[str, Any]:
    """Normalize one historical LangChain tool call without executing it."""

    if isinstance(call, Mapping):
        name = call.get("name")
        args = call.get("args")
        call_id = call.get("id")
    else:
        name = getattr(call, "name", None)
        args = getattr(call, "args", None)
        call_id = getattr(call, "id", None)

    if isinstance(args, Mapping):
        normalized_args: dict[str, Any] = dict(args)
    elif isinstance(args, str):
        try:
            decoded = json.loads(args)
        except (TypeError, ValueError):
            decoded = None
        if isinstance(decoded, dict):
            normalized_args = decoded
        else:
            logger.warning(
                "[message_safety] Historical tool call carried unparseable "
                "string arguments; preserving an explicit unavailable marker"
            )
            normalized_args = {"_history_arguments_unavailable": True}
    else:
        logger.warning(
            "[message_safety] Historical tool call carried non-object arguments; "
            "preserving an explicit unavailable marker"
        )
        normalized_args = {"_history_arguments_unavailable": True}

    return {
        "id": str(call_id or ""),
        "name": str(name or ""),
        "args": normalized_args,
    }


def flatten_tool_history(
    messages: Iterable[BaseMessage],
    *,
    schema_mode: HistorySchemaMode = "executor",
) -> List[BaseMessage]:
    """Flatten AIMessage tool calls and ToolMessage history into plain text.

    The executor uses prompt-guided schemas without native tool declarations,
    while conversation history can still contain role=tool messages. Models such
    as GLM misrender tool messages without declarations, leaking internal
    reasoning protocols, pseudo-results, and special tokens into content. A
    2026-08-21 run produced 3,599 tokens of malformed output. Qwen tolerates this
    shape; GLM does not. Flattening gives every provider a clean sequence of
    alternating user and assistant messages.
    """
    if schema_mode not in ("executor", "planner"):
        raise ValueError(f"Unsupported history schema mode: {schema_mode}")

    out: List[BaseMessage] = []
    tool_result_metadata: dict[str, tuple[int, str]] = {}
    for msg in messages:
        if isinstance(msg, AIMessage) and getattr(msg, "tool_calls", None):
            text = msg.content if isinstance(msg.content, str) else ""
            # The executor request itself deliberately carries no native tool
            # declaration for GLM compatibility.  Keep prior assistant turns as
            # valid PlanAndAct JSON exemplars instead of bare progress prose;
            # otherwise each round teaches the model that prose-only assistant
            # output is acceptable and format compliance degrades with depth.
            historical_calls = [_history_tool_call(tc) for tc in msg.tool_calls]
            for index, call in enumerate(historical_calls, start=1):
                if call["id"]:
                    tool_result_metadata[call["id"]] = (index, call["name"])

            if schema_mode == "planner":
                # PlannerDecision supports one planner tool request per turn.
                # Planner-produced history is single-call by contract; keeping
                # its own schema prevents executor PlanAndAct exemplars from
                # teaching the planner the wrong response shape.
                first = historical_calls[0]
                exemplar = {
                    "thought_title": "tool_call",
                    "thought_detail": text,
                    "phase": "research",
                    "action_type": "tool_call",
                    "tool_name": first["name"],
                    "tool_input": first["args"],
                    "todos": [],
                }
            else:
                exemplar = {
                    "thought_title": "tool_call",
                    "thought_detail": text,
                    "action_type": "tool_call",
                    "tool_calls": [
                        {
                            "tool_name": call["name"],
                            "tool_input": call["args"],
                        }
                        for call in historical_calls
                    ],
                    "final_answer": "",
                }
            out.append(
                AIMessage(
                    content=json.dumps(
                        exemplar,
                        ensure_ascii=False,
                        separators=(",", ":"),
                        default=str,
                    )
                )
            )
        elif isinstance(msg, ToolMessage):
            content = msg.content if isinstance(msg.content, str) else str(msg.content)
            call_id = str(getattr(msg, "tool_call_id", "") or "")
            index, name = tool_result_metadata.get(call_id, (0, "unknown"))
            status = str(getattr(msg, "status", "") or "unknown")
            envelope = (
                f"[tool_result index={index or '?'} id={call_id or '?'} "
                f"name={name} status={status}]"
            )
            out.append(
                HumanMessage(
                    content=f"{envelope}\n{content}",
                    additional_kwargs={
                        "flattened_tool_result": True,
                        "tool_call_id": call_id,
                        "tool_name": name,
                        "tool_status": status,
                        **({"structured_upload_evidence": True} if msg.additional_kwargs.get("structured_upload_evidence") is True else {}),
                    },
                )
            )
        else:
            out.append(msg)
    return out


def _extract_tool_call_ids(msg: AIMessage) -> set[str]:
    tool_calls = getattr(msg, "tool_calls", None) or []
    ids: set[str] = set()
    for call in tool_calls:
        call_id = None
        if isinstance(call, dict):
            call_id = call.get("id")
        else:
            call_id = getattr(call, "id", None)
        if call_id:
            ids.add(str(call_id))
    return ids


def sanitize_openai_tool_messages(messages: Iterable[BaseMessage]) -> List[BaseMessage]:
    """
    Ensure message sequence obeys OpenAI tool-calling constraints:
    - assistant(tool_calls) must be followed by tool messages covering all ids.
    - orphan tool messages are removed.
    """
    src = list(messages)
    out: List[BaseMessage] = []
    dropped = 0
    i = 0

    while i < len(src):
        msg = src[i]

        if isinstance(msg, AIMessage):
            expected_ids = _extract_tool_call_ids(msg)
            if expected_ids:
                j = i + 1
                tool_batch: list[ToolMessage] = []
                provided_ids: set[str] = set()

                while j < len(src) and isinstance(src[j], ToolMessage):
                    tool_msg = src[j]
                    tool_batch.append(tool_msg)
                    tool_call_id = getattr(tool_msg, "tool_call_id", None)
                    if tool_call_id:
                        provided_ids.add(str(tool_call_id))
                    j += 1

                if expected_ids.issubset(provided_ids):
                    out.append(msg)
                    for tool_msg in tool_batch:
                        tool_call_id = str(getattr(tool_msg, "tool_call_id", "") or "")
                        if tool_call_id in expected_ids:
                            out.append(tool_msg)
                        else:
                            dropped += 1
                else:
                    # Drop dangling assistant(tool_calls) and its immediate tool block.
                    dropped += 1 + len(tool_batch)

                i = j
                continue

        if isinstance(msg, ToolMessage):
            # Orphan tool message.
            dropped += 1
            i += 1
            continue

        out.append(msg)
        i += 1

    if dropped:
        logger.warning(
            f"[message_safety] Removed {dropped} malformed tool-call messages before LLM invoke"
        )

    return out
