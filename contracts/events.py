"""SSE event contracts shared by the worker, API, and frontend.

The worker writes these payloads to Redis Stream. The API replays and forwards
them over SSE for frontend rendering. `order` increases monotonically only
within one worker execution attempt; replay across resume boundaries should
use `timestamp` as the stable ordering signal.
"""

from copy import deepcopy
from datetime import datetime, timezone
import os
import re
from typing import Any, Dict, List, Literal, Optional, Type
from urllib.parse import urlparse

from pydantic import BaseModel, Field

from contracts.enums import AgentEventType


class SSEEvent(BaseModel):
    """Low-level envelope used to encode an SSE response."""

    event: str
    data: str = ""
    id: Optional[str] = None
    retry: int = 15000


_PUBLIC_PLAN_PROVENANCE_FIELDS = frozenset(
    {
        "schema_version",
        "generator",
        "planner_llm_called",
        "basis",
        "loaded_skill_documents",
        "validation",
    }
)
_RUNTIME_MODEL_ENV_KEYS = (
    "LLM_MODEL",
    "LLM_SUMMARY_MODEL",
    "LLM_CHAT_MODEL",
    "LLM_POLISH_MODEL",
    "LLM_ROUTER_MODEL",
    "LLM_SAFETY_MODEL",
    "LLM_TITLE_MODEL",
    "BIOSAFETY_LLM_MODEL",
)
_RUNTIME_PROVIDER_URL_ENV_KEYS = ("LLM_BASE_URL",)
_IGNORED_PROVIDER_HOST_LABELS = frozenset(
    {"api", "www", "open", "compatible-mode", "v1", "com", "cn", "net", "org"}
)
_RUNTIME_IDENTITY_FIELDS = frozenset(
    {
        "model",
        "model_id",
        "model_name",
        "model_provider",
        "llm_model",
        "llm_provider",
        "llm_provider_id",
        "runtime_model",
        "runtime_model_id",
        "runtime_provider",
        "runtime_provider_id",
        "provider_name",
        "deployment",
        "deployment_name",
    }
)
_AMBIGUOUS_RUNTIME_IDENTITY_FIELDS = frozenset(
    {"provider", "provider_id", "api_base", "base_url", "endpoint"}
)
_RUNTIME_REQUEST_METADATA_FIELDS = frozenset(
    {
        "request_id",
        "requestid",
        "x_request_id",
        "xrequestid",
        "provider_request_id",
        "providerrequestid",
        "llm_request_id",
        "llmrequestid",
        "runtime_request_id",
        "runtimerequestid",
        "trace_id",
        "traceid",
        "x_trace_id",
        "xtraceid",
        "provider_trace_id",
        "providertraceid",
        "llm_trace_id",
        "llmtraceid",
        "runtime_trace_id",
        "runtimetraceid",
        "response_id",
        "responseid",
        "completion_id",
        "completionid",
    }
)
# Internal provider/assessment exception class names are operational
# diagnostics, not user-facing workflow evidence.  Keep them out of both live
# SSE payloads and persisted history while retaining the public assessment
# state (for example ``risk_level`` and ``assessment_method``).
_INTERNAL_DIAGNOSTIC_FIELDS = frozenset(
    {
        "assessment_error_type",
        "provider_error_type",
        "exception_type",
        "internal_exception_type",
    }
)
_KNOWN_RUNTIME_IDENTITY_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    r"qwen(?:[-_.]?[A-Za-z0-9]+)*|"
    r"glm(?:[-_.]?[A-Za-z0-9]+)*|"
    r"deepseek(?:[-_.]?[A-Za-z0-9]+)*|"
    r"gpt(?:[-_.]?[0-9][A-Za-z0-9_.-]*)?|"
    r"claude(?:[-_.]?[A-Za-z0-9]+)*|"
    r"gemini(?:[-_.]?[A-Za-z0-9]+)*|"
    r"llama(?:[-_.]?[0-9][A-Za-z0-9_.-]*)?|"
    r"mistral(?:[-_.]?[A-Za-z0-9]+)*|"
    r"mixtral(?:[-_.]?[A-Za-z0-9]+)*|"
    r"moonshot(?:[-_.]?[A-Za-z0-9]+)*|"
    r"minimax(?:[-_.]?[A-Za-z0-9]+)*|"
    r"doubao(?:[-_.]?[A-Za-z0-9]+)*|"
    r"ernie(?:[-_.]?[A-Za-z0-9]+)*|"
    r"grok(?:[-_.]?[A-Za-z0-9]+)*|"
    r"openai|anthropic|dashscope|aliyuncs"
    r")(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_PUBLIC_RUNTIME_MODEL_METADATA_RE = re.compile(
    r"(?P<prefix>['\"]?(?:model(?:_id|_name|_provider)?|"
    r"llm_(?:model|provider(?:_id)?)|runtime_(?:model|provider)(?:_id)?|"
    r"provider_name|deployment(?:_name)?)"
    r"['\"]?\s*[:=]\s*)"
    r"(?P<quote>['\"])(?P<value>[^'\"]*)(?P=quote)",
    re.IGNORECASE,
)
_PUBLIC_RUNTIME_MODEL_METADATA_UNQUOTED_RE = re.compile(
    r"(?P<prefix>\b(?:model(?:_id|_name|_provider)?|"
    r"llm_(?:model|provider(?:_id)?)|runtime_(?:model|provider)(?:_id)?|"
    r"provider_name|deployment(?:_name)?)"
    r"\b\s*[:=]\s*)"
    r"(?P<value>[A-Za-z0-9_.:/-]+)",
    re.IGNORECASE,
)
_RUNTIME_MODEL_METADATA_RE = re.compile(
    r"(?P<prefix>['\"]?(?:model(?:_id|_name|_provider)?|"
    r"llm_(?:model|provider(?:_id)?)|runtime_(?:model|provider)(?:_id)?|"
    r"provider(?:_id|_name)?|deployment(?:_name)?|api_base|base_url|endpoint)"
    r"['\"]?\s*[:=]\s*)"
    r"(?P<quote>['\"])(?P<value>[^'\"]*)(?P=quote)",
    re.IGNORECASE,
)
_RUNTIME_MODEL_METADATA_UNQUOTED_RE = re.compile(
    r"(?P<prefix>\b(?:model(?:_id|_name|_provider)?|"
    r"llm_(?:model|provider(?:_id)?)|runtime_(?:model|provider)(?:_id)?|"
    r"provider(?:_id|_name)?|deployment(?:_name)?|api_base|base_url|endpoint)"
    r"\b\s*[:=]\s*)"
    r"(?P<value>[A-Za-z0-9_.:/-]+)",
    re.IGNORECASE,
)
_RUNTIME_REQUEST_METADATA_RE = re.compile(
    r"(?P<prefix>['\"]?(?:(?:provider|llm|runtime)[ _.-]*)?"
    r"(?:request|trace|response|completion)[ _.-]*id['\"]?\s*[:=]\s*)"
    r"(?P<quote>['\"])(?P<value>[^'\"]*)(?P=quote)",
    re.IGNORECASE,
)
_RUNTIME_REQUEST_METADATA_UNQUOTED_RE = re.compile(
    r"(?P<prefix>\b(?:(?:provider|llm|runtime)[ _.-]*)?"
    r"(?:request|trace|response|completion)[ _.-]*id\b\s*[:=]\s*)"
    r"(?P<value>[A-Za-z0-9_.:/-]+)",
    re.IGNORECASE,
)
_PUBLIC_STORAGE_KEY_RE = re.compile(
    r"^/?"
    r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/"
    r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/"
    r"(?P<relative>.+)$",
    re.IGNORECASE,
)
_PUBLIC_STORAGE_PREFIX_RE = re.compile(
    r"(?<![A-Za-z0-9])"
    r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/"
    r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}/",
    re.IGNORECASE,
)
# Sandbox validators run from an internal Conda/Python installation.  Keep the
# public form stable while leaving unknown private interpreter paths fail-closed
# in the artifact projector.
_PUBLIC_PYTHON_RUNTIME_PATH_RE = re.compile(
    r"/opt/(?:conda|python[A-Za-z0-9_.-]*)/bin/"
    r"python3(?:\.[0-9]+)*(?![A-Za-z0-9_.-])"
)


def _sanitize_public_internal_paths(value: Any) -> Any:
    """Project sandbox-only absolute paths into browser-safe relative paths."""

    if not isinstance(value, str):
        return value
    result = value
    for private_prefix, public_prefix in (
        ("/home/user/bucket/", ""),
        ("/home/user/skills/", "skills/"),
        ("/home/user/capability/", "skills/"),
    ):
        result = result.replace(private_prefix, public_prefix)
    result = result.replace("/home/user/", "")
    for private_root, public_root in (
        ("/home/user/bucket", "."),
        ("/home/user/skills", "skills"),
        ("/home/user/capability", "skills"),
        ("/home/user", "."),
    ):
        result = re.sub(
            rf"{re.escape(private_root)}(?=$|[\\s'\"`),;:\\]}}])",
            public_root,
            result,
        )
    result = _PUBLIC_PYTHON_RUNTIME_PATH_RE.sub("python3", result)
    # Tool results may be JSON strings or explanatory prose, not dictionaries
    # with a literal `storage_key` field. Project the same private owner/session
    # prefix on every public text path while retaining the relative artifact key.
    result = _PUBLIC_STORAGE_PREFIX_RE.sub("", result)
    return result


def _sanitize_public_storage_key(value: Any) -> Any:
    """Remove the private user/session prefix from a structured storage key."""

    if not isinstance(value, str):
        return value
    match = _PUBLIC_STORAGE_KEY_RE.fullmatch(value.strip())
    return match.group("relative") if match is not None else value


def _sanitize_runtime_request_metadata_text(value: str) -> str:
    """Redact provider request/trace identifiers from public prose."""

    result = _RUNTIME_REQUEST_METADATA_RE.sub(
        lambda match: (
            f"{match.group('prefix')}{match.group('quote')}"
            f"[runtime metadata redacted]{match.group('quote')}"
        ),
        value,
    )
    return _RUNTIME_REQUEST_METADATA_UNQUOTED_RE.sub(
        lambda match: f"{match.group('prefix')}[runtime metadata redacted]",
        result,
    )


def _normalized_public_key(value: Any) -> str:
    """Normalize JSON keys without conflating scientific accession/provider fields."""

    return re.sub(r"[^a-z0-9]+", "_", str(value or "").strip().lower()).strip("_")


def _configured_runtime_model_tokens() -> list[str]:
    """Return model/provider tokens derived from private runtime configuration."""

    tokens: set[str] = set()
    for key in _RUNTIME_MODEL_ENV_KEYS:
        value = str(os.getenv(key) or "").strip()
        if not value:
            continue
        tokens.add(value)
        if any(char.isdigit() for char in value):
            version_prefix = re.match(
                r"^([A-Za-z][A-Za-z_-]*\d+(?:\.\d+)*)(?=[-_]|$)",
                value,
            )
            if version_prefix is not None:
                tokens.add(version_prefix.group(1))
            family = re.split(r"\d", value, maxsplit=1)[0].rstrip("-_.")
            if len(family) >= 4:
                tokens.add(family)
                root = family.split("-", 1)[0].rstrip("-_.")
                if len(root) >= 4:
                    tokens.add(root)
    for key in _RUNTIME_PROVIDER_URL_ENV_KEYS:
        value = str(os.getenv(key) or "").strip()
        if not value:
            continue
        hostname = (urlparse(value).hostname or "").lower()
        if hostname:
            tokens.add(hostname)
        for label in re.split(r"[.-]", hostname):
            if len(label) >= 4 and label not in _IGNORED_PROVIDER_HOST_LABELS:
                tokens.add(label)
    return sorted(tokens, key=len, reverse=True)


def sanitize_runtime_identity_text(value: Any) -> Any:
    """Redact private identity and request metadata from runtime diagnostics."""

    if not isinstance(value, str):
        return value
    result = _sanitize_public_internal_paths(value)
    result = _sanitize_runtime_request_metadata_text(result)
    result = _RUNTIME_MODEL_METADATA_RE.sub(
        lambda match: (
            f"{match.group('prefix')}{match.group('quote')}"
            f"[runtime identity redacted]{match.group('quote')}"
        ),
        result,
    )
    result = _RUNTIME_MODEL_METADATA_UNQUOTED_RE.sub(
        lambda match: f"{match.group('prefix')}[runtime identity redacted]",
        result,
    )
    result = _KNOWN_RUNTIME_IDENTITY_RE.sub("reasoning service", result)
    for token in _configured_runtime_model_tokens():
        result = re.sub(
            rf"(?<![A-Za-z0-9]){re.escape(token)}(?![A-Za-z0-9])",
            "reasoning service",
            result,
            flags=re.IGNORECASE,
        )
    return result


def _sanitize_public_runtime_identity_text(value: Any) -> Any:
    """Remove private runtime markers from arbitrary browser-visible prose.

    Diagnostic payloads use :func:`sanitize_runtime_identity_text`, whose
    metadata patterns deliberately redact every ``provider=...`` value.  That
    is too broad for scientific review data where values such as ENA, UniProt,
    or SnapGene are provenance the user must review.  Public event prose still
    needs a provider-independent backstop, so this narrower sanitizer removes
    configured runtime tokens and known reasoning-provider/model markers while
    leaving unrelated scientific providers intact.
    """

    if not isinstance(value, str):
        return value
    result = _sanitize_public_internal_paths(value)
    result = _sanitize_runtime_request_metadata_text(result)
    result = _PUBLIC_RUNTIME_MODEL_METADATA_RE.sub(
        lambda match: (
            f"{match.group('prefix')}{match.group('quote')}"
            f"[runtime identity redacted]{match.group('quote')}"
        ),
        result,
    )
    result = _PUBLIC_RUNTIME_MODEL_METADATA_UNQUOTED_RE.sub(
        lambda match: f"{match.group('prefix')}[runtime identity redacted]",
        result,
    )
    result = _KNOWN_RUNTIME_IDENTITY_RE.sub("reasoning service", result)
    for token in _configured_runtime_model_tokens():
        result = re.sub(
            rf"(?<![A-Za-z0-9]){re.escape(token)}(?![A-Za-z0-9])",
            "reasoning service",
            result,
            flags=re.IGNORECASE,
        )
    return result


def sanitize_public_runtime_identity_tokens_text(value: Any) -> Any:
    """Remove runtime identity tokens without interpreting domain field names.

    Browser event payloads treat keys such as ``model`` as control-plane
    metadata because those envelopes are owned by this application.  Generated
    artifacts are different: a scientific/device document may legitimately
    contain fields such as ``robot.model`` or ``simulation.model``.  This
    narrower helper therefore redacts only observed request identifiers,
    configured runtime model/provider tokens, and the known reasoning-service
    identities.  It deliberately does not redact a value merely because it is
    assigned to a generic ``model`` field.
    """

    if not isinstance(value, str):
        return value
    result = _sanitize_runtime_request_metadata_text(value)
    result = _KNOWN_RUNTIME_IDENTITY_RE.sub("reasoning service", result)
    for token in _configured_runtime_model_tokens():
        result = re.sub(
            rf"(?<![A-Za-z0-9]){re.escape(token)}(?![A-Za-z0-9])",
            "reasoning service",
            result,
            flags=re.IGNORECASE,
        )
    return result


def _sanitize_public_event_value(value: Any, *, key: str | None = None) -> Any:
    """Recursively sanitize every browser-visible event value.

    Unambiguous runtime identity fields are always redacted, including unknown
    future model IDs.  The bare key ``provider`` is intentionally conditional:
    gene/vector/database workflows use it for scientific provenance, so only a
    value that actually contains a runtime identity marker is redacted.
    """

    normalized_key = _normalized_public_key(key)
    if normalized_key in _INTERNAL_DIAGNOSTIC_FIELDS:
        return "[internal diagnostic redacted]"
    if normalized_key in _RUNTIME_REQUEST_METADATA_FIELDS:
        return "[runtime metadata redacted]"
    if normalized_key in _RUNTIME_IDENTITY_FIELDS:
        return "[runtime identity redacted]"
    if normalized_key == "storage_key":
        value = _sanitize_public_storage_key(value)
    if isinstance(value, dict):
        return {
            item_key: _sanitize_public_event_value(item, key=str(item_key))
            for item_key, item in value.items()
        }
    if isinstance(value, list):
        return [_sanitize_public_event_value(item, key=key) for item in value]
    if isinstance(value, tuple):
        return tuple(_sanitize_public_event_value(item, key=key) for item in value)
    if normalized_key in _AMBIGUOUS_RUNTIME_IDENTITY_FIELDS:
        sanitized = _sanitize_public_runtime_identity_text(value)
        if sanitized != value:
            return "[runtime identity redacted]"
        return sanitized
    return _sanitize_public_runtime_identity_text(value)


def sanitize_public_runtime_identity_data(value: Any) -> Any:
    """Sanitize arbitrary public prose/data without erasing domain provenance."""

    return _sanitize_public_event_value(value)


def sanitize_runtime_identity_data(value: Any) -> Any:
    """Redact runtime identity and request metadata from public diagnostics."""

    if isinstance(value, dict):
        sanitized: dict[Any, Any] = {}
        for key, item in value.items():
            normalized_key = _normalized_public_key(key)
            if normalized_key in _RUNTIME_REQUEST_METADATA_FIELDS:
                sanitized[key] = "[runtime metadata redacted]"
            elif normalized_key in (
                _RUNTIME_IDENTITY_FIELDS | _AMBIGUOUS_RUNTIME_IDENTITY_FIELDS
            ):
                sanitized[key] = "[runtime identity redacted]"
            else:
                sanitized[key] = sanitize_runtime_identity_data(item)
        return sanitized
    if isinstance(value, list):
        return [sanitize_runtime_identity_data(item) for item in value]
    return sanitize_runtime_identity_text(value)


def _sanitize_public_tool_payload(value: Any) -> Any:
    if not isinstance(value, dict):
        return value
    tool = dict(value)
    for field in ("error", "error_message", "stderr", "detail", "response_metadata"):
        if field in tool:
            tool[field] = sanitize_runtime_identity_data(tool[field])
    if tool.get("name") == "read_skill_file":
        for field in ("output", "stdout", "stderr"):
            if field in tool:
                tool[field] = sanitize_runtime_identity_data(tool[field])
    return tool


def sanitize_public_plan_provenance(value: Any) -> Dict[str, Any]:
    """Return only non-identifying plan provenance safe for browser events.

    Runtime model/provider identifiers are operational configuration, not user-facing
    plan evidence. An allow-list also keeps future internal provenance fields private
    until they are deliberately added to the public event contract.
    """

    if not isinstance(value, dict):
        return {}
    return {
        key: deepcopy(item)
        for key, item in value.items()
        if key in _PUBLIC_PLAN_PROVENANCE_FIELDS
    }


def sanitize_public_agent_event(event: Dict[str, Any]) -> Dict[str, Any]:
    """Copy one event and remove runtime identity from its complete public view."""

    payload = dict(event)
    if "plan_provenance" in payload:
        payload["plan_provenance"] = sanitize_public_plan_provenance(
            payload.get("plan_provenance")
        )
    event_type = str(payload.get("event") or "")
    if event_type == "error":
        for field in ("message", "reason", "detail"):
            if field in payload:
                payload[field] = sanitize_runtime_identity_data(payload[field])
    elif event_type == "agent_retry":
        for field in ("error_type", "error_message"):
            if field in payload:
                payload[field] = sanitize_runtime_identity_text(payload.get(field))

    if "tool" in payload:
        payload["tool"] = _sanitize_public_tool_payload(payload.get("tool"))
        if (
            isinstance(payload.get("tool"), dict)
            and payload["tool"].get("name") == "read_skill_file"
            and "output_chunk" in payload
        ):
            payload["output_chunk"] = sanitize_runtime_identity_data(
                payload.get("output_chunk")
            )
    step = payload.get("step")
    if isinstance(step, dict) and isinstance(step.get("tool_runs"), list):
        public_step = dict(step)
        public_step["tool_runs"] = [
            _sanitize_public_tool_payload(tool) for tool in step["tool_runs"]
        ]
        payload["step"] = public_step
    sanitized = _sanitize_public_event_value(payload)
    return sanitized if isinstance(sanitized, dict) else {}


class StepEvent(BaseModel):
    """Step lifecycle-change event."""

    event: str
    order: int
    timestamp: str
    run_id: str
    step_id: Optional[str] = None
    step_index: Optional[int] = None
    step: Optional[Dict[str, Any]] = None
    delta: Optional[str] = None


class AgentRetryEvent(BaseModel):
    """Planner or executor node retry event."""

    event: str = "agent_retry"
    order: int
    timestamp: str
    run_id: str
    node: str
    todo_id: Optional[str] = None
    failed_attempt: int
    next_attempt: int
    max_attempts: int
    next_delay_seconds: int
    error_type: Optional[str] = None
    error_message: Optional[str] = None


class ToolEvent(BaseModel):
    """Tool-execution progress event."""

    event: str
    order: int
    timestamp: str
    run_id: str
    step_id: Optional[str] = None
    step_index: Optional[int] = None
    tool_run_id: Optional[str] = None
    tool: Optional[Dict[str, Any]] = None
    output_chunk: Optional[Any] = None


class TodoEvent(BaseModel):
    """Event emitted when a todo is inserted, updated, or deleted."""

    event: str
    order: int
    timestamp: str
    run_id: str
    todo: Dict[str, Any]


class MsgTokenEvent(BaseModel):
    """Streaming Markdown chunk from chat or summary output."""

    event: str
    order: int
    timestamp: str
    run_id: str
    step_id: Optional[str] = None
    step_index: Optional[int] = None
    markdown: str
    is_final: bool = False


class InterruptEvent(BaseModel):
    """Structured pause requiring user or expert input before execution continues."""

    event: str = "interrupt"
    order: int
    timestamp: str
    run_id: str
    todo_id: Optional[str] = None
    interrupt_type: str
    description: str
    review_type: Optional[str] = None
    summary: Optional[str] = None
    reasoning: Optional[str] = None
    data: Optional[Dict[str, Any]] = None
    artifact: Optional[Dict[str, Any]] = None
    current_plan: Optional[Any] = None
    biosafety: Optional[Dict[str, Any]] = None
    options: Optional[List[Any]] = None
    resumable: bool = True


class AgentMessageEvent(BaseModel):
    """Final assistant message persisted for a `Run`."""

    event: str = "agent_message"
    order: int
    timestamp: str
    run_id: str
    content: str
    role: str = "ai"
    artifacts: Optional[List[Dict[str, Any]]] = None
    is_partial: bool = False


class ArtifactProposalEvent(BaseModel):
    """Agent-proposed complete artifact content for frontend diff review."""

    event: str = "artifact_proposal"
    order: int
    timestamp: str
    run_id: str
    artifact_id: str
    base_revision: Optional[int] = None
    proposed_content: str
    summary: str
    edit_source: str = "agent_chat"
    affected_sections: Optional[List[str]] = None


class UserActionEvent(BaseModel):
    """Replayable user confirmation or feedback persisted during resume."""

    event: str = "user_action"
    order: int
    timestamp: str
    run_id: str
    action_type: str
    summary: str
    raw_feedback: str
    extra: Optional[Dict[str, Any]] = None


class ContextUsageEvent(BaseModel):
    """Context-window usage snapshot exposed to the browser."""

    event: str = "context_usage"
    order: Optional[int] = None
    run_id: str
    timestamp: str
    token_count: int
    agent_limit: int = 262144
    agent_percentage: float
    chat_limit: int = 1000000
    chat_percentage: float


class ReleaseSandboxAttestation(BaseModel):
    """Public, non-secret identity of the selected sandbox image."""

    model_config = {"extra": "forbid"}

    image_id: Optional[str] = None
    release_id: Optional[str] = None
    source_sha256: Optional[str] = None
    profile: str


class ReleaseAttestationSegment(BaseModel):
    """One fresh or resumed worker/sandbox release-binding segment."""

    model_config = {"extra": "forbid"}

    schema_version: Literal["aio_dna_run_release_attestation.v1"]
    status: Literal["verified", "mismatch", "unavailable"]
    segment: Literal["fresh", "resume"]
    release_id: Optional[str] = None
    fingerprint_sha256: Optional[str] = None
    worker_source_sha256: Optional[str] = None
    sandbox: ReleaseSandboxAttestation


class ReleaseAttestationPayload(ReleaseAttestationSegment):
    """Public run projection containing every persisted execution segment."""

    segments: List[ReleaseAttestationSegment] = Field(min_length=1)


class ReleaseAttestationEvent(BaseModel):
    """Replayable evidence binding one execution segment to a built release."""

    event: Literal["release_attestation"] = "release_attestation"
    order: int
    timestamp: str
    run_id: str
    attestation: ReleaseAttestationPayload


class RunCancelRequestedEvent(BaseModel):
    """Confirmation that a stop request was registered."""

    event: str = "run_cancel_requested"
    order: int
    timestamp: str
    run_id: str
    reason: str = "user_stop"


class RunCancelledEvent(BaseModel):
    """Terminal cancellation event emitted by the worker."""

    event: str = "run_cancelled"
    order: int
    timestamp: str
    run_id: str
    reason: str = "user_stop"
    stopped_by: Optional[str] = None


class BiosafetyStateChangedEvent(BaseModel):
    """Observable biosafety-state transition during a `Run`.

    The frontend can observe risk and confirmation changes independently of
    interrupt and step events, enabling dedicated safety cards or badges. The
    event is emitted only when risk_level, requires_confirmation, confirmed,
    or blocked_action changes, limiting stream noise.
    """

    event: str = "biosafety_state_changed"
    order: int
    timestamp: str
    run_id: str
    before: Optional[Dict[str, Any]] = None
    after: Dict[str, Any]
    changed_fields: List[str] = Field(default_factory=list)


class HeartbeatEvent(BaseModel):
    """SSE keep-alive event."""

    event: str = "heartbeat"
    order: int = 0
    timestamp: str
    run_id: str


class ErrorEvent(BaseModel):
    """SSE error event."""

    event: str = "error"
    order: int = 0
    timestamp: str
    run_id: str
    message: str
    reason: Optional[str] = None
    detail: Optional[Any] = None


# Strongly typed nested payloads for each event's `data` field.


class TodoUpsertPayload(BaseModel):
    """Payload for `todo_upsert`."""

    todo_id: str
    name: Optional[str] = None
    description: Optional[str] = None
    status: Optional[str] = None
    result: Optional[str] = None
    skills: List[str] = Field(default_factory=list)
    tools: List[str] = Field(default_factory=list)
    workflow: Optional[str] = None
    phase_id: Optional[str] = None
    phase_name: Optional[str] = None
    phase_index: Optional[int] = None
    phase_total: Optional[int] = None
    phase_status: Optional[str] = None
    validation_status: Optional[str] = None
    validation_summary: Optional[str] = None
    phase_revision: Optional[int] = None
    entry_artifact: Optional[str] = None
    stage_skill: Optional[str] = None
    plan_action: Optional[str] = None


class TodoDeletePayload(BaseModel):
    """Payload for `todo_delete`."""

    todo_id: str


class MsgTokenPayload(BaseModel):
    """Payload for `msg_token`.

    When the UI associates streaming text with task execution, `todo_id`
    attaches the current text fragment to the todo being executed.
    """

    run_id: str
    markdown: str
    step_id: Optional[str] = None
    step_index: Optional[int] = None
    todo_id: Optional[str] = None
    is_final: bool = False


class UsageSummary(BaseModel):
    """Aggregate usage attached to a terminal `stream_end` event."""

    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_llm_calls: int = 0
    total_tool_calls: int = 0
    total_sandbox_ms: int = 0
    duration_ms: int = 0


class StreamEndPayload(BaseModel):
    """Payload for `stream_end`."""

    reason: str
    usage: Optional[UsageSummary] = None


class StreamEndEvent(BaseModel):
    """SSE terminal event."""

    event: str = "stream_end"
    order: int = 0
    timestamp: str
    run_id: str
    reason: str = "completed"
    usage: Optional[UsageSummary] = None


class StreamPausedEvent(BaseModel):
    """Nonterminal SSE pause while a run waits for human input.

    Unlike `stream_end`, this event tells consumers to show a review card and
    remain reconnectable instead of treating the run as finished.
    """

    event: str = "stream_paused"
    order: int = 0
    timestamp: str
    run_id: str
    reason: str = "interrupt_waiting"


class ReviewExpiringSoonEvent(BaseModel):
    """A1.2 nonterminal warning that a review card will expire soon.

    Orphan recovery emits this when an INTERRUPT_WAITING run is within the
    prewarning window before finalization. A one-time Redis marker limits the
    warning to one event per run.
    """

    event: str = "review_expiring_soon"
    order: int = 0
    timestamp: str
    run_id: str
    session_id: str = ""
    message: str = ""
    expires_in_seconds: int = 0


class ToolCallStartPayload(BaseModel):
    """Payload for `tool_call_start`."""

    run_id: str
    tool_run_id: str
    tool_name: str
    step_id: Optional[str] = None
    step_index: Optional[int] = None
    input: Optional[Dict[str, Any]] = None


class ToolCallChunkPayload(BaseModel):
    """Payload for `tool_call_chunk`."""

    run_id: str
    tool_run_id: str
    chunk: Any


class ToolCallEndPayload(BaseModel):
    """Payload for `tool_call_end`."""

    run_id: str
    tool_run_id: str
    tool_name: str
    status: str
    output: Optional[Any] = None
    error: Optional[str] = None
    duration_ms: Optional[int] = None


AGENT_EVENT_MODELS: Dict[str, Type[BaseModel]] = {
    AgentEventType.AGENT_RETRY.value: AgentRetryEvent,
    AgentEventType.STEP_STARTED.value: StepEvent,
    AgentEventType.STEP_UPDATED.value: StepEvent,
    AgentEventType.STEP_FINISHED.value: StepEvent,
    AgentEventType.TOOL_CALL_START.value: ToolEvent,
    AgentEventType.TOOL_CALL_CHUNK.value: ToolEvent,
    AgentEventType.TOOL_CALL_END.value: ToolEvent,
    AgentEventType.TODO_UPSERT.value: TodoEvent,
    AgentEventType.TODO_DELETE.value: TodoEvent,
    AgentEventType.MSG_TOKEN.value: MsgTokenEvent,
    AgentEventType.SUMMARY.value: MsgTokenEvent,
    AgentEventType.INTERRUPT.value: InterruptEvent,
    AgentEventType.AGENT_MESSAGE.value: AgentMessageEvent,
    AgentEventType.ARTIFACT_PROPOSAL.value: ArtifactProposalEvent,
    AgentEventType.USER_ACTION.value: UserActionEvent,
    AgentEventType.CONTEXT_USAGE.value: ContextUsageEvent,
    AgentEventType.RELEASE_ATTESTATION.value: ReleaseAttestationEvent,
    AgentEventType.BIOSAFETY_STATE_CHANGED.value: BiosafetyStateChangedEvent,
    AgentEventType.RUN_CANCEL_REQUESTED.value: RunCancelRequestedEvent,
    AgentEventType.RUN_CANCELLED.value: RunCancelledEvent,
    AgentEventType.STREAM_END.value: StreamEndEvent,
    AgentEventType.STREAM_PAUSED.value: StreamPausedEvent,
    AgentEventType.REVIEW_EXPIRING_SOON.value: ReviewExpiringSoonEvent,
    AgentEventType.ERROR.value: ErrorEvent,
    AgentEventType.HEARTBEAT.value: HeartbeatEvent,
}


def _now_iso() -> str:
    """Return the UTC ISO timestamp used throughout the protocol layer."""

    return datetime.now(timezone.utc).isoformat()


def validate_agent_event(event: Dict[str, Any]) -> Dict[str, Any]:
    """Validate that one SSE event belongs to the shared protocol set."""

    event_type = event.get("event")
    model = AGENT_EVENT_MODELS.get(str(event_type))
    if model is None:
        raise ValueError(f"Unsupported SSE event type: {event_type!r}")
    model.model_validate(event)
    return event


def normalize_agent_event(
    event: Dict[str, Any],
    *,
    run_id: str | None = None,
) -> Dict[str, Any]:
    """Fill SSE envelope fields and perform strongly typed validation.

    Redis streams may contain legacy keep-alive or API fallback events. This
    function adds only envelope metadata and preserves business fields so
    historical replay remains intact.
    """

    payload = sanitize_public_agent_event(event)
    event_type = str(payload.get("event") or "")
    if run_id and not payload.get("run_id"):
        payload["run_id"] = str(run_id)
    if not isinstance(payload.get("timestamp"), str):
        payload["timestamp"] = _now_iso()
    if "order" not in payload and event_type in {
        "heartbeat",
        "error",
        "stream_end",
        "stream_paused",
        "review_expiring_soon",
    }:
        payload["order"] = 0
    if event_type == "stream_end":
        payload.setdefault("reason", "completed")
    if event_type == "stream_paused":
        payload.setdefault("reason", "interrupt_waiting")
    if event_type == "error":
        payload.setdefault("message", "Stream error")

    validate_agent_event(payload)
    return payload
