"""Structured output schemas shared by router, planner, and executor."""

from typing import Any, Dict, List, Literal, Optional
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from agent_worker.todo_contract import coerce_string_list, coerce_string_mapping


def normalize_planner_target_aliases(context: dict[str, Any]) -> dict[str, Any]:
    """Normalize one closed target alias, rejecting any discarded constraint."""

    result = dict(context)
    if "requested_target_or_targets" not in result:
        return result
    alias = result.pop("requested_target_or_targets")
    values = [alias] if isinstance(alias, str) else alias
    if not isinstance(values, list) or not values:
        raise ValueError("requested_target_or_targets must be a nonempty target list or string")
    for value in values:
        if isinstance(value, str) and value.strip():
            continue
        if (
            isinstance(value, dict)
            and set(value) in ({"name", "accession"}, {"name", "requested_sequence_accession"})
            and all(isinstance(item, str) and item.strip() for item in value.values())
        ):
            continue
        raise ValueError("requested_target_or_targets contains an invalid target entry")
    for field in ("targets", "requested_targets"):
        if field in result and result[field] != values:
            raise ValueError(f"requested_target_or_targets conflicts with {field}")
    if len(values) == 1:
        entry = values[0]
        local = {"requested_target": entry} if isinstance(entry, str) else {
            "requested_target": entry["name"],
            "requested_sequence_accession": entry.get("accession", entry.get("requested_sequence_accession")),
        }
        for field, value in local.items():
            if field in result and result[field] != value:
                raise ValueError(f"requested_target_or_targets conflicts with {field}")
            result[field] = value
    else:
        targets = []
        raw_bindings = result.get("target_accession_bindings", {})
        if not isinstance(raw_bindings, dict):
            raise ValueError("target_accession_bindings must be an object")
        bindings = dict(raw_bindings)
        for entry in values:
            if isinstance(entry, str):
                targets.append(entry)
                continue
            name = entry["name"]
            accession = entry.get("accession", entry.get("requested_sequence_accession"))
            if name in bindings and bindings[name] != accession:
                raise ValueError("requested_target_or_targets has conflicting accessions")
            bindings[name] = accession
            targets.append(name)
        result["targets"] = targets
        if bindings:
            result["target_accession_bindings"] = bindings
    return result


_TODO_TARGET_TRANSPORT_FIELDS = (
    "target", "requested_target", "requested_target_raw", "target_intent", "targets",
    "requested_targets", "requested_target_or_targets", "requested_sequence_accession",
    "requested_sequence_accessions", "target_accession_bindings",
    # Input declarations are semantic data, not runtime approval receipts.
    # Preserve the closed vector-source vocabulary before extra=ignore, just
    # as for target/accession transport; conflicting mirrors still fail.
    "vector_name", "vector_source", "vector_path", "vector_length_bp",
    "five_prime_site", "five_prime_position_0based", "three_prime_site",
    "three_prime_position_0based", "n_terminal_fusion_tag", "c_terminal_fusion_tag",
    "bases_before_insert", "retain_start_codon", "retain_stop_codon",
    "selection_marker", "antibiotic", "antibiotic_concentration_ug_ml",
)


def _normalize_todo_context_transport(data: Any, parent_context: Any = None) -> Any:
    """Keep provider-authored semantic fields before extra=ignore runs.

    `workflow_context` on a Todo is a legacy object alias, not permission to
    invent scientific values. The only scope projection allowed here is an
    exact copy of the parent's target list beside an explicit singleton local
    selection. Conflicting objects/values are rejected, never selected by order.
    """

    if not isinstance(data, dict):
        return data
    result = dict(data)
    context = result.get("context", {})
    legacy = result.get("workflow_context", {})
    if not isinstance(context, dict) or not isinstance(legacy, dict):
        raise ValueError("Todo context and workflow_context must be objects")
    context, legacy = dict(context), dict(legacy)
    parent_context = parent_context if isinstance(parent_context, dict) else {}
    parent_targets = parent_context.get("targets", parent_context.get("requested_targets"))
    local_alias = legacy.get("requested_target_or_targets")
    local_target = result.get("requested_target", context.get("requested_target"))
    singleton = [local_target] if isinstance(local_target, str) and local_target.strip() else local_alias
    if (
        "targets" in legacy
        and isinstance(singleton, list) and len(singleton) == 1
        and isinstance(singleton[0], str)
        and isinstance(parent_targets, list) and len(parent_targets) > 1
    ):
        # Do not reinterpret ordinary context.targets as a global echo. This
        # exemption applies only to the legacy workflow-context envelope whose
        # exact global list is still retained on the parent PlannerDecision.
        if legacy["targets"] != parent_targets:
            raise ValueError("Todo workflow_context.targets conflicts with parent targets")
        members = [v.get("name") if isinstance(v, dict) else v for v in parent_targets]
        if singleton[0] not in members:
            raise ValueError("Todo requested_target is outside parent targets")
        legacy.pop("targets")
    legacy = normalize_planner_target_aliases(legacy)
    for field, value in legacy.items():
        if field in context and context[field] != value:
            raise ValueError(f"Todo context conflicts with workflow_context.{field}")
        context[field] = value
    # A review Todo may declare its requested card at the top level. Keep that
    # declaration before extra=ignore drops it. It carries no decision or receipt.
    if result.get("todo_type", context.get("todo_type")) == "review" and result.get("review_type") is not None:
        review_type = result.pop("review_type")
        if not isinstance(review_type, str) or not review_type.strip():
            raise ValueError("Review Todo requires a nonempty review_type")
        if "review_type" in context and context["review_type"] != review_type:
            raise ValueError("Todo context conflicts with top-level review_type")
        context["review_type"] = review_type
    for field in _TODO_TARGET_TRANSPORT_FIELDS:
        if field not in result:
            continue
        if field in context and context[field] != result[field]:
            raise ValueError(f"Todo context conflicts with top-level {field}")
        context[field] = result.pop(field)
    result.pop("workflow_context", None)
    result["context"] = normalize_planner_target_aliases(context)
    local = result["context"]
    local_target = local.get("requested_target", local.get("target"))
    local_accession = local.get("requested_sequence_accession")
    local_bindings = local.get("target_accession_bindings", {})
    parent_bindings = parent_context.get("target_accession_bindings", {})
    if isinstance(local_bindings, dict) and isinstance(parent_bindings, dict):
        for target, accession in local_bindings.items():
            if target in parent_bindings and parent_bindings[target] != accession:
                raise ValueError("Todo target_accession_bindings conflicts with parent")
        if isinstance(local_target, str) and local_accession is not None:
            for bindings in (local_bindings, parent_bindings):
                if local_target in bindings and bindings[local_target] != local_accession:
                    raise ValueError("Todo requested_sequence_accession conflicts with target binding")
    return result


class TodoItemModel(BaseModel):
    """Normalized todo item produced by the planner."""

    model_config = ConfigDict(extra="ignore")

    @model_validator(mode="before")
    @classmethod
    def preserve_semantic_transport_fields(cls, data: Any) -> Any:
        return _normalize_todo_context_transport(data)

    id: Optional[str] = None
    description: str
    name: str = ""

    @field_validator("id", mode="before")
    @classmethod
    def coerce_id_to_str(cls, v: Any) -> Optional[str]:
        """Normalize planner-provided identifiers to strings."""

        if v is None:
            return None
        return str(v)
    # Keep planner materialization aligned with contracts.state and the UI. The
    # runtime already uses cancelled/superseded for terminal phase gates; refusing
    # them here made deterministic planners unable to represent a disabled phase.
    status: Literal[
        "planned",
        "pending",
        "running",
        "done",
        "failed",
        "cancelled",
        "superseded",
    ] = "pending"
    result: Optional[str] = None
    skills: List[str] = Field(default_factory=list)
    tools: List[str] = Field(default_factory=list)
    context: Dict[str, Any] = Field(default_factory=dict)
    todo_type: Optional[str] = None
    stage: Optional[str] = None
    mode: Optional[str] = None
    required_artifacts: List[str] = Field(default_factory=list)
    allowed_artifacts: List[str] = Field(default_factory=list)
    forbidden_outputs: List[str] = Field(default_factory=list)
    failure_policy: Dict[str, str] = Field(default_factory=dict)
    workflow: Optional[str] = None
    phase_id: Optional[str] = None
    phase_name: Optional[str] = None
    phase_index: Optional[int] = None
    phase_total: Optional[int] = None
    phase_status: Optional[
        Literal[
            "planned",
            "pending",
            "running",
            "done",
            "failed",
            "cancelled",
            "superseded",
        ]
    ] = None
    validation_status: Optional[
        Literal[
            "unknown",
            "pass",
            "warn",
            "fail",
            "error",
            "accepted_with_risk",
        ]
    ] = None
    validation_summary: Optional[str] = None
    phase_revision: Optional[int] = None
    entry_artifact: Optional[str] = None
    stage_skill: Optional[str] = None
    plan_action: Optional[
        Literal[
            "resume_existing",
            "activate_next_phase",
            "revise_phase",
            "replace_future_phases",
            "create_new_plan",
        ]
    ] = None

    @field_validator(
        "required_artifacts",
        "allowed_artifacts",
        "forbidden_outputs",
        mode="before",
    )
    @classmethod
    def normalize_contract_lists(cls, v: Any) -> list[str]:
        """Normalize v9 Todo artifact and output fields to string lists."""

        return coerce_string_list(v)

    @field_validator("failure_policy", mode="before")
    @classmethod
    def normalize_failure_policy(cls, v: Any) -> dict[str, str]:
        """Normalize the failure policy to a compact persistable dictionary."""

        return coerce_string_mapping(v)

    @field_validator("todo_type", "stage", "mode", mode="before")
    @classmethod
    def normalize_optional_contract_string(cls, v: Any) -> Optional[str]:
        """Normalize empty contract fields to `None`."""

        if v is None or v == "":
            return None
        text = str(v).strip()
        return text or None

    @model_validator(mode="after")
    def fill_defaults(self):
        """Fill required defaults even when the LLM omits fields."""
        if not isinstance(self.context, dict):
            self.context = {}
        context = dict(self.context)
        if not self.todo_type and context.get("todo_type"):
            self.todo_type = str(context.get("todo_type")).strip() or None
        if not self.stage:
            self.stage = (
                str(
                    context.get("stage")
                    or context.get("code_design_stage")
                    or context.get("stage_id")
                    or ""
                ).strip()
                or None
            )
        if not self.mode:
            self.mode = (
                str(
                    context.get("mode")
                    or context.get("execution_mode")
                    or context.get("run_kind")
                    or ""
                ).strip()
                or None
            )
        if not self.required_artifacts and context.get("required_artifacts"):
            self.required_artifacts = coerce_string_list(context.get("required_artifacts"))
        if not self.allowed_artifacts:
            self.allowed_artifacts = coerce_string_list(
                context.get("allowed_artifacts") or context.get("input_artifacts")
            )
        if not self.forbidden_outputs and context.get("forbidden_outputs"):
            self.forbidden_outputs = coerce_string_list(context.get("forbidden_outputs"))
        if not self.failure_policy and context.get("failure_policy"):
            self.failure_policy = coerce_string_mapping(context.get("failure_policy"))

        if self.todo_type:
            context.setdefault("todo_type", self.todo_type)
        if self.stage:
            context.setdefault("stage", self.stage)
        if self.mode:
            context.setdefault("mode", self.mode)
            context.setdefault("execution_mode", self.mode)
        if self.required_artifacts:
            context.setdefault("required_artifacts", self.required_artifacts)
        if self.allowed_artifacts:
            context.setdefault("allowed_artifacts", self.allowed_artifacts)
        if self.forbidden_outputs:
            context.setdefault("forbidden_outputs", self.forbidden_outputs)
        if self.failure_policy:
            context.setdefault("failure_policy", self.failure_policy)
        self.context = context
        if not self.id:
            self.id = str(uuid4())
        if not self.status:
            self.status = "pending"
        if not self.phase_status:
            self.phase_status = self.status
        if self.phase_revision is None:
            self.phase_revision = 1
        return self


class PhasePlanItemModel(BaseModel):
    """Workflow phase snapshot produced by the planner."""

    model_config = ConfigDict(extra="ignore")

    workflow_name: str = ""
    phase_id: str
    phase_name: str
    phase_index: int
    phase_total: int
    phase_status: Literal[
        "planned",
        "pending",
        "running",
        "done",
        "failed",
        "cancelled",
        "superseded",
    ] = "planned"
    validation_status: Optional[
        Literal[
            "unknown",
            "pass",
            "warn",
            "fail",
            "error",
            "accepted_with_risk",
        ]
    ] = None
    validation_summary: Optional[str] = None
    phase_revision: int = 1
    entry_artifact: Optional[str] = None
    stage_skill: Optional[str] = None
    review_type: Optional[str] = None
    expected_outputs: List[str] = Field(default_factory=list)
    is_active: bool = False
    plan_action: Optional[
        Literal[
            "resume_existing",
            "activate_next_phase",
            "revise_phase",
            "replace_future_phases",
            "create_new_plan",
        ]
    ] = None


class ClarificationOption(BaseModel):
    """One option in a clarification question."""
    value: str
    label: str
    description: str = ""

    @model_validator(mode="before")
    @classmethod
    def normalize_option_value_alias(cls, value: Any) -> Any:
        """Normalize Qwen's option ``id`` alias to canonical ``value``."""

        if not isinstance(value, dict) or value.get("value") not in (None, ""):
            return value
        normalized = dict(value)
        option_id = normalized.get("id")
        if option_id not in (None, ""):
            normalized["value"] = str(option_id)
        return normalized


class ClarificationQuestion(BaseModel):
    """Structured question that must be answered before planning continues."""
    id: str
    title: str
    subtitle: str = ""
    type: Literal["single_choice", "multi_choice", "free_text", "number"] = "single_choice"
    options: List[ClarificationOption] = Field(default_factory=list)
    allow_other: bool = False
    required: bool = True
    default: Optional[Any] = None
    resolution_source: Optional[str] = Field(
        default=None,
        description=(
            "Stable authority identifier declared by the active Skill planning "
            "contract. The runtime validates whether that authority may interrupt."
        ),
    )
    semantic_context_key: Optional[str] = Field(
        default=None,
        description=(
            "Exact workflow-context field resolved by this question. Protected "
            "workflow dimensions are declared by the active Skill contract."
        ),
    )

    @field_validator("type", mode="before")
    @classmethod
    def normalize_question_type_aliases(cls, v: Any) -> Any:
        """Normalize common provider aliases to the public UI vocabulary.

        Structured-output providers occasionally emit HTML/form terminology
        such as ``single_select`` or ``text`` even when the prompt lists the
        canonical values.  These aliases do not change the interaction's
        meaning, so normalize them once at the shared schema boundary and keep
        every persisted/frontend payload canonical.
        """

        if not isinstance(v, str):
            return v
        normalized = v.strip().lower().replace("-", "_").replace(" ", "_")
        aliases = {
            # Some providers use the generic form ``choice`` for a one-of
            # question.  It is unambiguous in this schema (multi-select has
            # its own explicit aliases), so normalize it at the shared
            # boundary instead of forcing a planner retry.
            "choice": "single_choice",
            "single_select": "single_choice",
            "select": "single_choice",
            "dropdown": "single_choice",
            "radio": "single_choice",
            "multi_select": "multi_choice",
            "checkboxes": "multi_choice",
            "text": "free_text",
            "text_input": "free_text",
            "textarea": "free_text",
            "string": "free_text",
            "numeric": "number",
            "number_input": "number",
            "integer": "number",
            "float": "number",
        }
        return aliases.get(normalized, normalized)

    @field_validator("resolution_source", mode="before")
    @classmethod
    def normalize_resolution_source(cls, v: Any) -> Optional[str]:
        """Keep authority vocabulary extensible while rejecting prose values."""

        if v is None or v == "":
            return None
        text = str(v).strip()
        if (
            len(text) > 128
            or not text[0].isalpha()
            or any(
                character not in "abcdefghijklmnopqrstuvwxyz0123456789_.-"
                for character in text
            )
        ):
            raise ValueError("resolution_source must be a stable lowercase identifier")
        return text

    @field_validator("semantic_context_key", mode="before")
    @classmethod
    def normalize_semantic_context_key(cls, v: Any) -> Optional[str]:
        if v is None or v == "":
            return None
        text = str(v).strip()
        if (
            len(text) > 128
            or not text[0].isalpha()
            or any(
                character not in "abcdefghijklmnopqrstuvwxyz0123456789_"
                for character in text
            )
        ):
            raise ValueError(
                "semantic_context_key must be a stable lowercase context key"
            )
        return text

    @model_validator(mode="before")
    @classmethod
    def normalize_question_title_aliases(cls, value: Any) -> Any:
        """Accept common provider aliases without weakening the UI contract.

        Qwen can emit an otherwise valid clarification question with ``prompt``
        (or, less commonly, ``question``) where the canonical planner schema
        requires ``title``.  Normalize that display-only alias at the shared
        boundary so the production retry loop does not repeat the same
        semantically complete response.  The stored/runtime shape remains
        canonical: downstream consumers still receive ``title`` only.
        """

        if not isinstance(value, dict) or value.get("title"):
            return value
        normalized = dict(value)
        for alias in ("prompt", "question"):
            candidate = normalized.get(alias)
            if isinstance(candidate, str) and candidate.strip():
                normalized["title"] = candidate.strip()
                break
        return normalized

    @field_validator("options", mode="before")
    @classmethod
    def normalize_options(cls, v: Any) -> list:
        """Normalize LLM-generated options into structured objects."""

        if v is None:
            return []
        result = []
        for item in v:
            if isinstance(item, str):
                result.append({"value": item, "label": item, "description": ""})
            elif isinstance(item, dict):
                result.append(item)
            else:
                result.append(item)
        return result

    @field_validator("default", mode="before")
    @classmethod
    def normalize_default(cls, v: Any) -> Any:
        """Normalize an empty default to `None`."""

        if v is None or v == "":
            return None
        return v


class ClarificationPayload(BaseModel):
    """Structured clarification request returned by the planner."""
    message: str = ""
    questions: List[ClarificationQuestion] = Field(default_factory=list)


def _normalize_uploaded_input_disposition_alias(value: Any) -> Any:
    """Normalize the sole supported provider alias without dropping fields."""

    if not isinstance(value, dict):
        return value
    normalized = dict(value)
    allowed_fields = {"source_key", "handling", "disposition", "reason"}
    unknown_fields = set(normalized) - allowed_fields
    if unknown_fields:
        raise ValueError(
            "uploaded_input_handling disposition contains unknown fields"
        )
    if "disposition" not in normalized:
        return normalized

    disposition = normalized.get("disposition")
    if not isinstance(disposition, str) or not disposition.strip():
        raise ValueError(
            "uploaded_input_handling disposition alias must be a non-empty string"
        )
    handling = normalized.get("handling")
    if handling is not None and (
        not isinstance(handling, str)
        or handling.strip() != disposition.strip()
    ):
        raise ValueError(
            "uploaded_input_handling disposition conflicts with handling"
        )
    normalized["handling"] = disposition.strip()
    normalized.pop("disposition", None)
    return normalized


class UploadedInputHandling(BaseModel):
    """Model-authored disposition for one typed uploaded-input fact."""

    model_config = ConfigDict(extra="forbid")

    source_key: str = Field(min_length=1)
    handling: str = Field(min_length=2, max_length=128)
    reason: str = Field(
        default="",
        description=(
            "Contextual reason derived from the current request, available file "
            "facts, and loaded skill guidance."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def normalize_disposition_alias(cls, value: Any) -> Any:
        """Accept ``disposition`` only as an exact alias for ``handling``."""

        return _normalize_uploaded_input_disposition_alias(value)

    @field_validator("handling", mode="before")
    @classmethod
    def normalize_handling(cls, v: Any) -> str:
        """Accept Skill-declared dispositions without embedding their ids here."""

        text = str(v or "").strip()
        if (
            len(text) < 2
            or len(text) > 128
            or not text[0].isalpha()
            or any(
                character not in "abcdefghijklmnopqrstuvwxyz0123456789_.-"
                for character in text
            )
        ):
            raise ValueError("handling must be a stable lowercase identifier")
        return text


class PlannerDecision(BaseModel):
    """Structured output from one planner iteration."""

    @model_validator(mode="before")
    @classmethod
    def preserve_todo_context_transport(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        result = dict(data)
        context = result.get("workflow_context", {})
        if isinstance(context, dict):
            context = normalize_planner_target_aliases(context)
            result["workflow_context"] = context
        if isinstance(result.get("todos"), list):
            result["todos"] = [_normalize_todo_context_transport(todo, context) for todo in result["todos"]]
        return result

    thought_title: str
    thought_detail: str
    phase: Literal["clarify_goal", "research", "decompose", "finalize"]
    action_type: Literal["tool_call", "propose_plan", "continue_thinking"]
    tool_name: str = ""
    tool_input: Dict[str, Any] = Field(default_factory=dict)
    todos: List[TodoItemModel] = Field(default_factory=list)
    workflow_name: Optional[str] = None
    workflow_context: Dict[str, Any] = Field(default_factory=dict)
    active_phase: Optional[str] = None
    plan_action: Optional[
        Literal[
            "resume_existing",
            "activate_next_phase",
            "revise_phase",
            "replace_future_phases",
            "create_new_plan",
        ]
    ] = None
    phase_plan: List[PhasePlanItemModel] = Field(default_factory=list)
    clarification: Optional[ClarificationPayload] = None
    uploaded_input_handling: List[UploadedInputHandling] = Field(
        default_factory=list,
        description=(
            "One contextual disposition for every source_key exposed in the typed "
            "uploaded-input planning context. This field is control-plane metadata, "
            "not user-visible plan copy."
        ),
    )

    @field_validator("uploaded_input_handling", mode="before")
    @classmethod
    def normalize_uploaded_input_handling(cls, v: Any) -> list[Any]:
        """Canonicalize only unambiguous provider upload-disposition shapes.

        The public Planner contract is an array, but some compatible structured
        output providers collapse a one-item array into its object. Normalize
        that lossless shape once at the schema boundary. Source-key mappings are
        intentionally not accepted here: after a provider has decoded JSON into
        a dictionary, duplicate source keys have already been collapsed and a
        conflicting disposition can no longer be detected. The raw-message
        parser may translate a mapping only while it still has the original JSON
        bytes and can reject duplicate keys first. Empty values mean that no
        uploaded-input facts were supplied. Whether a disposition is permitted
        for a file remains the Skill-bound planner contract's responsibility.
        """

        if v is None or v == "" or v == {}:
            return []
        if isinstance(v, list):
            return v
        if isinstance(v, dict):
            normalized_item = _normalize_uploaded_input_disposition_alias(v)
            if (
                isinstance(normalized_item.get("source_key"), str)
                and normalized_item["source_key"].strip()
                and isinstance(normalized_item.get("handling"), str)
                and normalized_item["handling"].strip()
                and (
                    "reason" not in normalized_item
                    or isinstance(normalized_item.get("reason"), str)
                )
            ):
                return [normalized_item]
            raise ValueError(
                "uploaded_input_handling must be an array or one complete disposition"
            )
        raise ValueError("uploaded_input_handling must be an array")

    @model_validator(mode="after")
    def reject_duplicate_uploaded_input_sources(self) -> "PlannerDecision":
        """Keep conflicting dispositions visible instead of choosing by order."""

        seen: set[str] = set()
        for item in self.uploaded_input_handling:
            source_key = item.source_key.strip()
            if source_key in seen:
                raise ValueError(
                    f"uploaded_input_handling repeats source_key: {source_key}"
                )
            seen.add(source_key)
        return self

    @field_validator("tool_name", mode="before")
    @classmethod
    def normalize_tool_name(cls, v: Any) -> str:
        """Normalize a missing tool name to an empty string."""

        if v is None:
            return ""
        return v

    @field_validator("tool_input", mode="before")
    @classmethod
    def normalize_tool_input(cls, v: Any) -> Dict[str, Any]:
        """Normalize empty tool input to an empty dictionary."""

        if v is None or v == "":
            return {}
        return v

    @field_validator("clarification", mode="before")
    @classmethod
    def normalize_clarification(cls, v: Any) -> Optional[dict]:
        """Canonicalize provider clarification shorthands.

        Some Qwen responses place the question list directly in
        ``clarification`` instead of wrapping it in ``{"questions": ...}``.
        The list is already a complete structured payload, so normalize it once
        here and keep every downstream consumer on the canonical object shape.
        """

        if v is None or v == "" or v == {}:
            return None
        if isinstance(v, list):
            return {"questions": v}
        return v


class ToolCallRequest(BaseModel):
    """Request schema for one tool call issued by the executor."""

    tool_name: str
    # Keep this field required in the canonical executor schema.  The current
    # prompt-JSON adapter does not transmit this Pydantic schema to every
    # provider, so the before-validator and Skill-declared runtime binding below
    # remain necessary for legacy envelopes that omit it.
    tool_input: Dict[str, Any]
    # References are earlier tool-call ids or names in the same executor step.
    # Siblings are independent unless this dependency is declared explicitly.
    depends_on: List[str] = Field(default_factory=list)

    @field_validator("tool_name", mode="before")
    @classmethod
    def normalize_tool_name(cls, v: Any) -> str:
        """Normalize a missing tool name to an empty string."""

        if v is None:
            return ""
        return v

    @field_validator("tool_input", mode="before")
    @classmethod
    def normalize_tool_input(cls, v: Any) -> Dict[str, Any]:
        """Normalize empty tool input to an empty dictionary."""

        if v is None or v == "":
            return {}
        return v

    @field_validator("depends_on", mode="before")
    @classmethod
    def normalize_dependencies(cls, v: Any) -> List[str]:
        return coerce_string_list(v)

    @model_validator(mode="before")
    @classmethod
    def alias_function_name(cls, data: Any) -> Any:
        """Accept legacy tool-call shapes produced by some models."""
        if isinstance(data, dict):
            data = dict(data)
            if "tool_name" not in data:
                if "function_name" in data:
                    data["tool_name"] = data["function_name"]

                if "function" in data:
                    func_val = data["function"]
                    if isinstance(func_val, str):
                        data["tool_name"] = func_val
                    elif isinstance(func_val, dict):
                        if "name" in func_val:
                            data["tool_name"] = func_val["name"]
                        if "arguments" in func_val and "tool_input" not in data:
                            args = func_val["arguments"]
                            if isinstance(args, str):
                                import json

                                try:
                                    data["tool_input"] = json.loads(args)
                                except Exception:
                                    data["tool_input"] = {}
                            elif isinstance(args, dict):
                                data["tool_input"] = args

            # Other OpenAI-compatible adapters keep arguments in a top-level
            # ``args`` / ``arguments`` envelope.  Explicit ``tool_input`` always
            # wins; compatibility recovery must never overwrite it.
            if "tool_input" not in data:
                for argument_field in ("args", "arguments"):
                    args = data.get(argument_field)
                    if isinstance(args, str):
                        import json

                        try:
                            args = json.loads(args)
                        except Exception:
                            args = None
                    if isinstance(args, dict):
                        data["tool_input"] = args
                        break

            # Some OpenAI-compatible providers flatten a tool's arguments next
            # to ``tool_name`` instead of nesting them under ``tool_input``.
            # Pydantic's default extra-field handling previously discarded those
            # arguments silently, turning a recoverable call into ``{}``.
            if "tool_input" not in data:
                envelope_fields = {
                    "args",
                    "arguments",
                    "depends_on",
                    "function",
                    "function_name",
                    "id",
                    "name",
                    "tool_name",
                    "type",
                }
                flattened_args = {
                    key: value
                    for key, value in data.items()
                    if key not in envelope_fields
                }
                if flattened_args:
                    data["tool_input"] = flattened_args
            # Legacy/malformed envelopes still reach the runtime validator as
            # an explicit empty object, where the tool-specific schema can
            # return an actionable error or the sole-Skill first-read repair can
            # bind the one unambiguous value.
            data.setdefault("tool_input", {})
        return data


class PlanAndAct(BaseModel):
    """Structured executor output from one todo iteration."""

    thought_title: str
    thought_detail: str
    action_type: Literal["tool_call", "final_answer"]
    tool_calls: List[ToolCallRequest] = Field(default_factory=list)
    final_answer: str = ""

    @model_validator(mode="before")
    @classmethod
    def tolerate_missing_thought_detail(cls, data: Any) -> Any:
        """Accept a decision whose only omission is the narrative detail.

        qwen3.8-flash repeatedly omits ``thought_detail`` on otherwise complete
        tool_call and final_answer decisions; rejecting them exhausted the parse
        budget and failed whole runs.  The field stays required in the schema
        the prompt advertises; only parsing tolerates its absence.  It is
        filled with an empty string, never with invented narration.
        """

        if isinstance(data, dict) and data.get("thought_detail") is None:
            data = {**data, "thought_detail": ""}
        return data

    @field_validator("final_answer", mode="before")
    @classmethod
    def normalize_final_answer(cls, v: Any) -> str:
        """Normalize a missing final answer to an empty string."""

        return v or ""


class SummaryReply(BaseModel):
    """Structured response returned by the summary model."""

    markdown: str = ""

    @field_validator("markdown", mode="before")
    @classmethod
    def normalize_markdown(cls, v: Any) -> str:
        """Normalize missing Markdown to an empty string."""

        return v or ""


class RouterOutcome(BaseModel):
    """Decision output returned by the router."""

    thought: str = Field(description="Reason for the classification decision.")
    intent: Literal["CHAT", "TASK", "OFF_TOPIC"] = Field(
        description="Classified user intent."
    )
    routing_mode: Optional[
        Literal[
            "chat_simple",
            "task_new",
            "task_continue",
            "resume_interrupt",
            "off_topic",
        ]
    ] = Field(default=None, description="Router entry decision for the current request.")
    plan_action_hint: Optional[
        Literal[
            "resume_existing",
            "activate_next_phase",
            "revise_phase",
            "replace_future_phases",
            "create_new_plan",
        ]
    ] = Field(default=None, description="Action hint supplied to the planner.")
