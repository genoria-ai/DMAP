"""
LLM definitions for Planner, Executor, and Summary chains.

Migrated from agent/llm.py — imports rewired to agent_worker/.
"""

import json
import os
from typing import Any

import httpx
from loguru import logger
from langchain_openai import ChatOpenAI
from dotenv import load_dotenv

from langchain_core.messages import SystemMessage
from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder

from agent_worker.tools.tools import all_tools
from agent_worker.tools.search import web_search
from agent_worker.tools.skill_tools import read_skill_file
from agent_worker.tools.workspace_tools import inspect_workspace_file, list_workspace_files
from agent_worker.schema import PlannerDecision, PlanAndAct
from agent_worker.prompts.planner import planner_prompt
from agent_worker.prompts.summary import summary_prompt
from agent_worker.todo_contract import todo_contract
from agent_worker.tool_policy import (
    allowed_tool_names_for_todo as _policy_allowed_tool_names_for_todo,
    execution_contract_bindings_for_todo as _execution_contract_bindings_for_todo,
    is_review_todo as _policy_is_review_todo,
    ordered_todo_skill_names as _policy_ordered_todo_skill_names,
    todo_is_read_only_no_review as _policy_todo_is_read_only_no_review,
)

load_dotenv()

_unsafe_json_object_warning_emitted = False


def _structured_response_format() -> dict | None:
    """Apply API-level JSON enforcement when LLM_JSON_MODE=json_object.

    This applies only to the structured planner, executor, and router paths, not
    chat or summary, so user-visible natural-language output is unaffected.

    The Zhipu coding-compatible endpoint has a more dangerous behavior than an
    occasional format failure. Production A/B probes on 2026-08-23 confirmed
    that ``response_format=json_object`` removes the literal substring ``json``
    from string values, turning ``report.json`` into ``report.`` and
    ``import json`` into ``import ``. This silently corrupts tool arguments while
    leaving the JSON parseable, so that endpoint must use prompt schemas, strict
    local parsing, and bounded format-repair retries.
    """
    mode = os.getenv("LLM_JSON_MODE", "").strip()
    if mode == "json_object":
        base_url = os.getenv("LLM_BASE_URL", "").strip().lower()
        if "open.bigmodel.cn/api/coding/" in base_url:
            global _unsafe_json_object_warning_emitted
            if not _unsafe_json_object_warning_emitted:
                logger.warning(
                    "[llm] disabled response_format=json_object for the BigModel "
                    "coding endpoint because it corrupts literal 'json' tokens"
                )
                _unsafe_json_object_warning_emitted = True
            return None
        return {"type": "json_object"}
    return None


def _llm_extra_body() -> dict:
    """Return provider-specific request-body parameters, such as reasoning mode.

    The default is DashScope-style `enable_thinking=false`. Configure
    LLM_EXTRA_BODY as JSON when switching providers. For example, for Zhipu GLM:
    LLM_EXTRA_BODY='{"thinking": {"type": "disabled"}}'
    """
    raw = os.getenv("LLM_EXTRA_BODY", "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except (json.JSONDecodeError, ValueError):
            logger.warning(f"[llm] invalid LLM_EXTRA_BODY JSON; using defaults: {raw[:100]}")
    return {"enable_thinking": False}


def _float_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        logger.warning(f"Invalid float env {name}={raw!r}, fallback to {default}")
        return default


def _bounded_int_env(name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        return max(minimum, min(maximum, int(raw)))
    except ValueError:
        logger.warning(f"Invalid int env {name}={raw!r}, fallback to {default}")
        return default


def is_llm_timeout_exception(exc: BaseException) -> bool:
    """Recognize outer asyncio and provider/transport timeout wrappers."""

    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, TimeoutError):
            return True
        # OpenAI-compatible clients expose APITimeoutError while httpx uses a
        # TimeoutException family. Avoid binding retry policy to either SDK.
        if "timeout" in current.__class__.__name__.lower():
            return True
        current = current.__cause__ or current.__context__
    return False


LLM_CONNECT_TIMEOUT_SECONDS = _float_env("LLM_CONNECT_TIMEOUT_SECONDS", 15.0)
LLM_READ_TIMEOUT_SECONDS = _float_env("LLM_READ_TIMEOUT_SECONDS", 180.0)
LLM_WRITE_TIMEOUT_SECONDS = _float_env("LLM_WRITE_TIMEOUT_SECONDS", 60.0)
LLM_POOL_TIMEOUT_SECONDS = _float_env("LLM_POOL_TIMEOUT_SECONDS", 60.0)
LLM_REQUEST_TIMEOUT_SECONDS = _float_env("LLM_REQUEST_TIMEOUT_SECONDS", 180.0)

# Outer planner/executor loops own the visible retry budgets. Defaults of zero
# make their hard attempt caps physical provider-request caps as well; operators
# may explicitly allow one SDK retry for transient transport failures.
PLANNER_PROVIDER_MAX_RETRIES = _bounded_int_env(
    "PLANNER_PROVIDER_MAX_RETRIES", 0, minimum=0, maximum=1
)
EXECUTOR_PROVIDER_MAX_RETRIES = _bounded_int_env(
    "EXECUTOR_PROVIDER_MAX_RETRIES", 0, minimum=0, maximum=1
)

LLM_HTTP_TIMEOUT = httpx.Timeout(
    connect=LLM_CONNECT_TIMEOUT_SECONDS,
    read=LLM_READ_TIMEOUT_SECONDS,
    write=LLM_WRITE_TIMEOUT_SECONDS,
    pool=LLM_POOL_TIMEOUT_SECONDS,
)


def _log_request_id(response: httpx.Response):
    try:
        req_id = response.headers.get("x-request-id")
        if req_id:
            logger.info(f"[LLM] Request ID: {req_id}")
    except Exception:
        pass


async def _alog_request_id(response: httpx.Response):
    try:
        req_id = response.headers.get("x-request-id")
        if req_id:
            logger.info(f"[LLM] Request ID: {req_id}")
    except Exception:
        pass


shared_http_client = httpx.Client(
    event_hooks={"response": [_log_request_id]},
    timeout=LLM_HTTP_TIMEOUT,
)
shared_async_client = httpx.AsyncClient(
    event_hooks={"response": [_alog_request_id]},
    timeout=LLM_HTTP_TIMEOUT,
)

# LLM configuration supports provider selection through environment variables.
LLM_API_KEY = os.getenv("LLM_API_KEY") or os.getenv("DASHSCOPE_API_KEY")
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")
LLM_MODEL = os.getenv("LLM_MODEL", "qwen3-max")
LLM_SUMMARY_MODEL = os.getenv("LLM_SUMMARY_MODEL", "qwen-turbo")

if not LLM_API_KEY:
    raise ValueError("LLM_API_KEY (or DASHSCOPE_API_KEY) is not set in environment variables.")

# Preserve the legacy variable name for compatibility.
DASHSCOPE_API_KEY = LLM_API_KEY


# Tests on 2026-08-20 showed that bind_tools with response_format(strict) breaks
# structured output on the DashScope-compatible endpoint (0/6 valid). Prompt-only
# PlannerDecision schema guidance was stable (5/6). Planner tool calls already use
# PlannerDecision.tool_name rather than native tool calling, so removing bind_tools
# loses no functionality. _ensure_planner_decision provides content-JSON fallback.
_planner_chat = ChatOpenAI(
    api_key=LLM_API_KEY,
    base_url=LLM_BASE_URL,
    model_name=LLM_MODEL,
    # Planner output is a strict JSON control-plane contract. Explicitly use a
    # deterministic sampling setting instead of inheriting the provider default,
    # which otherwise makes malformed envelopes and native tool-call metadata
    # appear intermittently across otherwise identical runs.
    temperature=_float_env("PLANNER_TEMPERATURE", 0.0),
    extra_body=_llm_extra_body(),
    http_client=shared_http_client,
    http_async_client=shared_async_client,
    timeout=LLM_REQUEST_TIMEOUT_SECONDS,
    max_retries=PLANNER_PROVIDER_MAX_RETRIES,
    stream_usage=True,
)
_if_rf = _structured_response_format()
if _if_rf:
    _planner_chat = _planner_chat.bind(response_format=_if_rf)
planner_llm = planner_prompt | _planner_chat

summary_chat = ChatOpenAI(
    api_key=LLM_API_KEY,
    base_url=LLM_BASE_URL,
    model_name=LLM_SUMMARY_MODEL,
    extra_body=_llm_extra_body(),
    http_client=shared_http_client,
    http_async_client=shared_async_client,
    streaming=True,
    stream_usage=True,
    timeout=LLM_REQUEST_TIMEOUT_SECONDS,
    max_retries=3,
)
summary_llm = summary_prompt | summary_chat


# Dynamic subagent construction

_EXPERT_REVIEW_INSTRUCTION = (
    "\n\n[Typed review boundary] Tool availability does not create a review "
    "requirement. Follow only the explicit review contract and the assigned skill's "
    "SKILL.md. request_expert_review may be called only when that contract declares "
    "the review type, evidence shape, and completion boundary. remaining_iterations "
    "in dbtl_iteration_policy counts validation checkpoints rather than ordinary tool "
    "calls; complete useful contract-permitted iteration before review, and do not "
    "invent an additional review sequence. Recover agent-owned identifiers from "
    "verified typed artifacts instead of asking the user for runtime metadata."
    "\n\n[Non-retryable tool results] If a typed tool result declares "
    "retryable=false or fallback_allowed=false, do not perform an equivalent retry "
    "through another wrapper. Follow the assigned skill's declared recovery boundary "
    "and the Todo failure policy."
)

# Tool allowlists live in agent_worker.tool_policy.  Keep the private aliases
# above for compatibility with local helper code and older tests.


def _format_assigned_skills(skill_names: list) -> str:
    """Build a progressive-disclosure prompt from skill-manager summaries."""
    if not skill_names:
        return (
            "No skill is assigned. Do not infer a familiar workflow from the Todo "
            "name or description; use only the explicit execution contract and tools."
        )
    from agent_worker.skill_manager import skill_manager
    lines: list[str] = []
    for raw_name in skill_names[:24]:
        name = str(raw_name).strip()[:160]
        if not name:
            continue
        meta = skill_manager.skills.get(name)
        raw_desc = meta.description if meta else "Skill metadata is unavailable."
        desc = str(raw_desc).strip()
        if len(desc) > 400:
            desc = desc[:378] + "... [description truncated]"
        lines.append(f"- {name}: {desc}")
    if len(skill_names) > 24:
        lines.append(f"- [plus {len(skill_names) - 24} additional assigned skills]")
    return (
        "These skills are the progressive-disclosure execution authority. Before "
        "acting, load SKILL.md for every assigned skill with read_skill_file, then "
        "load only the references that SKILL.md routes for this Todo. Python has not "
        "added provider, method, command, or review instructions for any named skill:\n"
        + "\n".join(lines)
    )


def _format_upstream_context(todo: dict) -> str:
    """Combine upstream facts without classifying prose or filenames."""

    max_chars = _bounded_int_env(
        "EXECUTOR_UPSTREAM_CONTEXT_MAX_CHARS",
        32000,
        minimum=4000,
        maximum=100000,
    )
    input_text = str(todo.get("input") or "")
    deps_text = str(todo.get("dependencies") or "")
    if not input_text and not deps_text:
        return "This is the first task; no upstream result is available."
    parts: list[str] = []
    if deps_text:
        parts.append(f"Completed upstream tasks:\n{deps_text}")
    if input_text:
        parts.append(f"Previous-step output:\n{input_text}")
    rendered = "\n\n".join(parts)
    if len(rendered) <= max_chars:
        return rendered
    suffix = "\n[upstream context truncated by runtime]"
    return rendered[: max_chars - len(suffix)] + suffix


def _compact_prompt_value(
    value: Any,
    *,
    depth: int = 0,
    max_depth: int = 10,
    max_items: int = 40,
    max_string_chars: int = 1200,
) -> Any:
    """Return a bounded, JSON-serializable projection of typed runtime facts."""

    if depth >= max_depth:
        return "[nested value omitted]"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        if len(value) <= max_string_chars:
            return value
        return value[: max_string_chars - 22] + "... [value truncated]"
    if isinstance(value, dict):
        compact: dict[str, Any] = {}
        items = list(value.items())
        for raw_key, item in items[:max_items]:
            key = str(raw_key)[:160]
            compact[key] = _compact_prompt_value(
                item,
                depth=depth + 1,
                max_depth=max_depth,
                max_items=max_items,
                max_string_chars=max_string_chars,
            )
        if len(items) > max_items:
            compact["_omitted_fields"] = len(items) - max_items
        return compact
    if isinstance(value, (list, tuple, set)):
        items = list(value)
        compact_items = [
            _compact_prompt_value(
                item,
                depth=depth + 1,
                max_depth=max_depth,
                max_items=max_items,
                max_string_chars=max_string_chars,
            )
            for item in items[:max_items]
        ]
        if len(items) > max_items:
            compact_items.append({"_omitted_items": len(items) - max_items})
        return compact_items
    return _compact_prompt_value(
        str(value),
        depth=depth,
        max_depth=max_depth,
        max_items=max_items,
        max_string_chars=max_string_chars,
    )


def _artifact_binding_context(context: dict[str, Any]) -> dict[str, Any]:
    """Select typed artifact, hash, receipt, and manifest bindings generically.

    Selection uses context field names, never skill names, file extensions, Todo
    prose, target names, or workflow keywords.  This lets a newly installed skill
    carry the same immutable artifact facts as every existing skill.
    """

    selected: dict[str, Any] = {}
    keys = {str(key) for key in context}
    typed_suffixes = (
        "_artifact",
        "_artifacts",
        "_sha256",
        "_receipt",
        "_receipts",
        "_binding",
        "_bindings",
        "_manifest",
        "_manifests",
    )
    for key in sorted(keys):
        normalized = key.lower()
        if (
            "artifact" in normalized
            or normalized.endswith(typed_suffixes)
            or normalized in {"entry_artifact", "parameter_manifest"}
        ):
            selected[key] = context.get(key)

    # A path paired with an immutable digest is part of the same typed binding.
    for key in sorted(keys):
        if not key.lower().endswith("_sha256"):
            continue
        paired_path = key[: -len("_sha256")] + "_path"
        if paired_path in context:
            selected[paired_path] = context.get(paired_path)

    return selected


def _immutable_input_context(
    todo: dict[str, Any],
    context: dict[str, Any],
) -> dict[str, str]:
    """Expose exact typed inputs that tool/review arguments must copy verbatim.

    These values already belong to the Planner/runtime Todo contract.  This
    projection does not infer a target from prose or a Skill name; it prevents
    the executor from losing case or substituting an alias while translating a
    typed Todo into command-line and review arguments.
    """

    def exact_value(field: str) -> str:
        for source in (todo, context):
            value = source.get(field)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""

    requested_target = exact_value("requested_target")
    requested_variant = exact_value("requested_variant")
    immutable: dict[str, str] = {}
    if requested_target:
        immutable["requested_target"] = requested_target
    if requested_variant:
        immutable["requested_variant"] = requested_variant
    return immutable


def _bounded_contract_json(payload: dict[str, Any]) -> str:
    """Serialize an executor contract without allowing unbounded prompt growth."""

    max_chars = _bounded_int_env(
        "EXECUTOR_CONTRACT_CONTEXT_MAX_CHARS",
        12000,
        minimum=2000,
        maximum=30000,
    )
    compact = _compact_prompt_value(payload)
    rendered = json.dumps(
        compact,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    if len(rendered) <= max_chars:
        return rendered

    # Preserve the contract envelope and explicit truncation state rather than
    # slicing JSON into an invalid object. Artifact detail is the only optional
    # high-volume section; immutable paths/digests also remain available through
    # the verified upstream/workspace context.
    reduced = dict(payload)
    artifact_bindings = reduced.get("artifact_bindings")
    if isinstance(artifact_bindings, dict):
        reduced["artifact_bindings"] = {
            "_truncated": True,
            "_available_binding_count": len(artifact_bindings),
        }
    reduced["_prompt_projection_truncated"] = True
    rendered = json.dumps(
        _compact_prompt_value(
            reduced,
            max_items=24,
            max_string_chars=600,
        ),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    if len(rendered) <= max_chars:
        return rendered

    minimal = {
        "schema": payload.get("schema"),
        "todo_contract": payload.get("todo_contract"),
        "assigned_skills": payload.get("assigned_skills"),
        "skill_execution_contracts": payload.get("skill_execution_contracts"),
        "declared_tools": payload.get("declared_tools"),
        "effective_allowed_tools": payload.get("effective_allowed_tools"),
        "immutable_inputs": payload.get("immutable_inputs"),
        "immutable_input_policy": payload.get("immutable_input_policy"),
        "_prompt_projection_truncated": True,
    }
    rendered = json.dumps(
        _compact_prompt_value(minimal, max_items=20, max_string_chars=400),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    if len(rendered) <= max_chars:
        return rendered

    todo_contract_payload = payload.get("todo_contract")
    todo_contract_payload = (
        todo_contract_payload if isinstance(todo_contract_payload, dict) else {}
    )
    strict_minimal = {
        "schema": payload.get("schema"),
        "todo_contract": {
            key: todo_contract_payload.get(key)
            for key in ("todo_type", "stage", "mode")
        },
        "assigned_skill_count": len(payload.get("assigned_skills") or []),
        "declared_tool_count": len(payload.get("declared_tools") or []),
        "effective_allowed_tool_count": len(
            payload.get("effective_allowed_tools") or []
        ),
        "immutable_inputs": payload.get("immutable_inputs"),
        "immutable_input_policy": payload.get("immutable_input_policy"),
        "_prompt_projection_truncated": True,
    }
    # The configured minimum is 2,000 characters; this fixed envelope remains
    # well below it and therefore never returns sliced or malformed JSON.
    return json.dumps(
        _compact_prompt_value(strict_minimal, max_items=10, max_string_chars=200),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _build_execution_contract(todo: dict) -> str:
    """Serialize only generic, typed executor facts.

    Scientific method, provider order, script paths/flags, phase guidance, and
    review-card wording belong to assigned skills and their referenced resources.
    Python binds machine-visible identifiers and policy facts but does not author
    a hidden workflow for familiar skill names.
    """

    context = todo.get("context") or {}
    if not isinstance(context, dict):
        context = {}

    contract = todo_contract(todo)
    declared_tools = [
        str(item).strip()
        for item in (todo.get("tools") or [])
        if str(item).strip()
    ]
    effective_allowed_tools = _policy_allowed_tool_names_for_todo(todo)
    skill_execution_contracts = _execution_contract_bindings_for_todo(todo)
    assigned_skills = _policy_ordered_todo_skill_names(todo)
    immutable_inputs = _immutable_input_context(todo, context)

    execution_flags = {
        key: context.get(key)
        for key in (
            "must_call_tools",
            "read_only",
            "build_only",
            "no_expert_review",
            "review_only",
            "repair_only",
        )
        if key in context
    }
    review_contract = {
        key: context.get(key)
        for key in (
            "review_type",
            "review_contract_id",
            "input_contract_id",
            "source_review_tool_call_id",
        )
        if context.get(key) not in (None, "")
    }
    workflow_coordinates = {
        key: (
            todo.get(key)
            if todo.get(key) not in (None, "")
            else context.get(key)
        )
        for key in (
            "workflow",
            "workflow_id",
            "workflow_instance_id",
            "phase_id",
            "phase_index",
            "phase_total",
            "phase_revision",
            "entry_artifact",
        )
        if (
            todo.get(key) not in (None, "")
            or context.get(key) not in (None, "")
        )
    }

    expected_outputs = context.get("expected_outputs") or []
    safety_context = (
        context.get("biosafety")
        if isinstance(context.get("biosafety"), dict)
        else None
    )
    iteration_policy = (
        context.get("dbtl_iteration_policy")
        if isinstance(context.get("dbtl_iteration_policy"), dict)
        else None
    )

    payload: dict[str, Any] = {
        "schema": "executor_typed_context.v1",
        "todo_contract": contract,
        "assigned_skills": assigned_skills,
        "skill_execution_contracts": skill_execution_contracts,
        "declared_tools": declared_tools,
        "effective_allowed_tools": (
            sorted(effective_allowed_tools)
            if effective_allowed_tools is not None
            else None
        ),
        "expected_outputs": expected_outputs,
        "execution_flags": execution_flags,
        "review_contract": review_contract,
        "workflow_coordinates": workflow_coordinates,
        "artifact_bindings": _artifact_binding_context(context),
        "immutable_inputs": immutable_inputs,
        "immutable_input_policy": "copy_verbatim_case_sensitive",
    }
    if iteration_policy is not None:
        payload["dbtl_iteration_policy"] = iteration_policy
    if safety_context is not None:
        payload["authoritative_safety_context"] = safety_context

    has_material_fact = any(
        (
            contract.get("todo_type"),
            contract.get("stage"),
            contract.get("mode"),
            contract.get("required_artifacts"),
            contract.get("allowed_artifacts"),
            contract.get("forbidden_outputs"),
            contract.get("failure_policy"),
            assigned_skills,
            skill_execution_contracts,
            declared_tools,
            effective_allowed_tools is not None,
            expected_outputs,
            execution_flags,
            review_contract,
            workflow_coordinates,
            payload["artifact_bindings"],
            immutable_inputs,
            iteration_policy,
            safety_context,
        )
    )
    if not has_material_fact:
        return ""

    return "\n".join(
        [
            "<execution_contract>",
            _bounded_contract_json(payload),
            "</execution_contract>",
        ]
    )



def _is_read_only_no_review_todo(todo: dict) -> bool:
    """Return True for executor tasks that must not trigger expert review."""

    return _policy_todo_is_read_only_no_review(todo)


def _compact_tool_schema_type(schema: dict[str, Any]) -> str:
    """Render one JSON-schema property as a short executor-facing type."""

    enum_values = schema.get("enum")
    if isinstance(enum_values, list) and enum_values:
        rendered = ",".join(
            json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            for value in enum_values
        )
        return f"enum[{rendered}]"

    variants = schema.get("anyOf") or schema.get("oneOf")
    if isinstance(variants, list) and variants:
        variant_types = [
            _compact_tool_schema_type(item)
            for item in variants
            if isinstance(item, dict) and item.get("type") != "null"
        ]
        compact = list(dict.fromkeys(item for item in variant_types if item))
        if compact:
            return " | ".join(compact)

    schema_type = str(schema.get("type") or "").strip()
    if schema_type == "array":
        items = schema.get("items")
        item_type = (
            _compact_tool_schema_type(items)
            if isinstance(items, dict) and items
            else "any"
        )
        return f"array[{item_type}]"
    if schema_type:
        return schema_type

    ref = str(schema.get("$ref") or "").strip()
    if ref:
        return ref.rsplit("/", 1)[-1]
    return "any"


def _tool_input_schema(tool: Any) -> dict[str, Any]:
    """Return a tool's Pydantic input schema across v1/v2 LangChain shapes."""

    schema_model = getattr(tool, "args_schema", None)
    if schema_model is None:
        get_input_schema = getattr(tool, "get_input_schema", None)
        if callable(get_input_schema):
            try:
                schema_model = get_input_schema()
            except Exception:
                schema_model = None
    if isinstance(schema_model, dict):
        return schema_model
    if schema_model is None:
        return {}
    try:
        model_json_schema = getattr(schema_model, "model_json_schema", None)
        if callable(model_json_schema):
            payload = model_json_schema()
        else:
            legacy_schema = getattr(schema_model, "schema", None)
            payload = legacy_schema() if callable(legacy_schema) else {}
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def _format_allowed_tool_signatures(tools: list[Any]) -> str:
    """Expose exact prompt-mode tool argument names without native bind_tools.

    The executor intentionally emits ``PlanAndAct`` JSON instead of provider
    native tool calls.  That keeps GLM/DashScope structured output stable, but
    it also means the provider does not otherwise see each tool's args_schema.
    A compact signature prevents guesses such as ``file_path`` for a tool whose
    required field is actually ``server_path``.
    """

    lines = [
        "<allowed_tool_signatures>",
        "- `tool_input` must use only the exact argument keys shown below; "
        "do not rename fields or invent aliases.",
    ]
    for tool in tools:
        name = str(getattr(tool, "name", "") or "").strip()
        if not name:
            continue
        schema = _tool_input_schema(tool)
        properties = schema.get("properties")
        required = {
            str(item)
            for item in (schema.get("required") or [])
            if str(item).strip()
        }
        if not isinstance(properties, dict):
            lines.append(f"- {name}(schema unavailable)")
            continue

        arguments: list[str] = []
        for field_name, raw_field_schema in properties.items():
            field_schema = (
                raw_field_schema if isinstance(raw_field_schema, dict) else {}
            )
            field_type = _compact_tool_schema_type(field_schema)
            if field_name in required:
                qualifier = "required"
            elif "default" in field_schema:
                default_text = json.dumps(
                    field_schema.get("default"),
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                if len(default_text) > 120:
                    default_text = default_text[:117] + "..."
                qualifier = f"optional, default={default_text}"
            else:
                qualifier = "optional"
            arguments.append(
                f"{field_name}: {field_type} [{qualifier}]"
            )
        lines.append(f"- {name}({'; '.join(arguments)})")
        # Prompt-mode executors never receive native tool schemas. Keep all
        # referenced definitions together; a model name or plain `object` is
        # not enough to author a nested, closed argument contract.
        def structured(value: Any) -> bool:
            if isinstance(value, dict):
                return bool(value.get("$ref") or value.get("properties")) or any(
                    structured(child) for child in value.values()
                )
            return isinstance(value, list) and any(structured(child) for child in value)

        if schema.get("$defs") or schema.get("definitions") or any(
            structured(value) for value in properties.values()
        ):
            lines.extend([
                f'<tool_input_schema name="{name}">',
                json.dumps(schema, ensure_ascii=False, separators=(",", ":")),
                "</tool_input_schema>",
            ])
    lines.append("</allowed_tool_signatures>")
    return "\n".join(lines)


def build_subagent_chain(workspace: str, current_todo: dict, response_language: str | None = None):
    """Build a subagent execution chain dynamically from Todo fields.

    The planner defines the subagent capability boundary through Todo description,
    skills, and tools. Preset SUBAGENT_CONFIGS are no longer used; each Todo is an
    independent subagent definition.
    """
    from agent_worker.prompts.executor import SYSTEM_PROMPT as EXECUTOR_SYSTEM_PROMPT, USER_PROMPT
    from agent_worker.i18n import language_directive

    tools_list = current_todo.get("tools", [])
    name = current_todo.get("name", "")
    logger.info(f"[build_subagent_chain] name={name}, tools={tools_list}, "
                f"skills={current_todo.get('skills', [])}")
    todo_context = (
        current_todo.get("context")
        if isinstance(current_todo.get("context"), dict)
        else {}
    )
    is_build_only_todo = bool(
        todo_context.get("build_only") and todo_context.get("no_expert_review")
    )
    is_review_todo = _policy_is_review_todo(current_todo)
    no_review_todo = _is_read_only_no_review_todo(current_todo)

    # Native bind_tools is intentionally disabled for this structured executor,
    # so resolve the authoritative Todo allowlist here and render its compact
    # args_schema into the prompt instead.
    policy_allowed = _policy_allowed_tool_names_for_todo(current_todo)
    if policy_allowed is not None:
        allowed = policy_allowed
        filtered_tools = [tool for tool in all_tools if tool.name in allowed]
        known_names = {tool.name for tool in all_tools}
        unknown = set(tools_list) - known_names
        if unknown:
            logger.warning(
                f"[build_subagent_chain] Unknown tool names in todo: {unknown}"
            )
    elif tools_list:
        filtered_tools = [tool for tool in all_tools if tool.name in set(tools_list)]
        known_names = {tool.name for tool in all_tools}
        unknown = set(tools_list) - known_names
        if unknown:
            logger.warning(
                f"[build_subagent_chain] Unknown tool names in todo: {unknown}"
            )
    else:
        filtered_tools = [
            tool
            for tool in all_tools
            if not no_review_todo or tool.name != "request_expert_review"
        ]

    # 1. Build the system prompt from the base executor prompt and workspace.
    system = EXECUTOR_SYSTEM_PROMPT.replace("{workspace}", workspace)
    execution_contract = _build_execution_contract(current_todo)
    if execution_contract:
        system += "\n\n" + execution_contract

    # 2. Add the expert-review tool only for artifact-producing or decision Todos.
    #    Tool availability must not turn read-only upload inspection into review.
    if policy_allowed == set():
        system += (
            "\n\nThis Todo has no authorized tools. Use the existing evidence to return "
            "a final_answer string with an empty tool_calls list. State any missing evidence."
        )
    elif no_review_todo:
        if is_build_only_todo:
            system += (
                "\n\n[Typed no-review boundary] execution_flags declare this Todo "
                "build-only and no_expert_review. Do not call request_expert_review. "
                "Complete the outputs and validation evidence declared by the assigned "
                "skill and execution contract, then emit final_answer."
            )
        else:
            system += (
                "\n\n[Typed no-review boundary] The effective Todo contract does "
                "not permit request_expert_review. Satisfy its declared outputs and "
                "evidence requirements, then emit final_answer without inventing a "
                "review or downstream workflow."
            )
    else:
        system += _EXPERT_REVIEW_INSTRUCTION

    # Output-language directive: all user-facing text this executor produces
    # (step summaries, final answer, any clarification it authors) must follow the
    # run's language. The system message is injected as a SystemMessage VALUE below
    # (not parsed as a template), so the directive's literal `{gene}` examples and
    # any todo-derived placeholders in the execution contract are safe as-is.
    _directive = language_directive(response_language)
    system += _directive
    system += "\n\n" + _format_allowed_tool_signatures(filtered_tools)

    # 3. Build the prompt. Inject system as a SystemMessage value so template
    #    parsing applies only to USER_PROMPT placeholders. Literal braces in
    #    dynamic Todo fields, execution contracts, and language directives are
    #    never treated as template variables, preventing KeyError by construction.
    prompt = ChatPromptTemplate.from_messages([
        SystemMessage(content=system),
        MessagesPlaceholder("conversation"),
        ("user", USER_PROMPT),
        # Parse/timeout recovery instructions must be the final instruction the
        # provider sees.  Putting them in ``conversation`` placed the generic
        # USER_PROMPT after the repair request, which invited the model to plan
        # again instead of repairing the exact malformed response.
        MessagesPlaceholder("retry_directive", optional=True),
    ])

    # 4. Build the LLM. As with planner_llm, bind_tools plus
    # response_format(strict) breaks structured output on DashScope (0/6 valid,
    # with empty tool_input or malformed JSON, causing 40–50% malformed calls in
    # the investigation). Prompt schema guidance with content-JSON parsing and
    # _ensure_plan_and_act fallback was stable (5/6). PlanAndAct.tool_calls already
    # drives tools_node, so execution does not depend on native tool calling.
    subagent_llm = ChatOpenAI(
        api_key=LLM_API_KEY,
        base_url=LLM_BASE_URL,
        model_name=LLM_MODEL,
        # Executor output is structured; low temperature materially reduces
        # long-context degradation (a 2026-08-20 case produced 81 malformed
        # tokens from 29k context at the default temperature).
        temperature=_float_env("EXECUTOR_TEMPERATURE", 0.2),
        extra_body=_llm_extra_body(),
        http_client=shared_http_client,
        http_async_client=shared_async_client,
        timeout=LLM_REQUEST_TIMEOUT_SECONDS,
        # `todo_agent_node` owns visible, error-class-specific retries. With
        # the default zero SDK retries, its outer hard cap is also the maximum
        # number of physical provider requests.
        max_retries=EXECUTOR_PROVIDER_MAX_RETRIES,
        stream_usage=True,
    )
    _rf = _structured_response_format()
    if _rf:
        subagent_llm = subagent_llm.bind(response_format=_rf)

    return prompt | subagent_llm
