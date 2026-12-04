"""Tool-execution node decoupled from api_service.

This module uses the database-backed `SandboxManager`, not an in-process e2b_store.
"""

import ast
import asyncio
import base64
import copy
import hashlib
import json as _json
import math
import mimetypes
import os
import re
import shlex
import uuid
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import List, Dict, Any, Mapping

from langchain_core.messages import HumanMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from loguru import logger

from contracts.state import AgentState, DBTLAttemptRecord, Step
from contracts.sequence_discovery import derive_target_intent
from agent_worker.document_observation import compare_observation, observation_summary
from agent_worker.tools.tools import (
    stateless_tools_by_name,
    stateful_tool_names,
    stateful_tools_by_name,
)
from pydantic import ValidationError
from agent_worker.sandbox.sandbox_manager import sandbox_manager
from agent_worker.skill_manager import skill_manager
from agent_worker.guards.cancel import raise_if_run_cancelled, RunCancelled
from agent_worker.sandbox.aio_sandbox_manager import SandboxUnavailableError
from agent_worker.nodes.phase_state import (
    close_confirmed_host_phase,
    derive_active_phase,
    materialize_sequence_candidate_control_todo,
    mark_todo_done_and_close_phase,
    mark_todo_failed_and_close_phase,
    normalize_todo_phase_statuses,
    sync_phase_plan,
)
from agent_worker.host_confirmation import (
    capability_bound_host_review_options,
    confirmed_host_from_review_response,
    is_host_confirmation_todo,
    latest_approved_sequence_identity_evidence,
)
from agent_worker.biosafety import (
    is_blocked as biosafety_is_blocked,
    requires_confirmation as biosafety_requires_confirmation,
    structured_block_output as biosafety_structured_block_output,
    tool_call_block_reason as biosafety_tool_call_block_reason,
)
from agent_worker.dbtl_memory import (
    build_dbtl_metric_trends,
    ensure_dbtl_memory,
    get_stop_reason,
    get_todo_iteration_state,
    mark_todo_stopped,
    record_accepted_warnings,
    record_attempt,
    record_review_evidence_block,
    upsert_task_frame,
)
from agent_worker.review_decision import (
    review_decision_has_effect,
    review_decision_is_approved,
)
from agent_worker.skill_interaction_contract import (
    SkillInteractionContractError,
    installed_skill_interaction_action_ids,
    installed_skill_interaction_compatibility_actions,
    load_skill_interaction,
    materialize_skill_interaction,
    materialize_skill_review_interaction,
    validate_skill_selection_card,
    validate_skill_selection_response,
)
from agent_worker.skill_execution_contract import (
    load_skill_execution_contract,
    skill_execution_contracts,
    standalone_sequence_search_contract_is_active,
)
from agent_worker.gene_assembly_phase_contract import (
    gene_assembly_phase_entrypoint_order,
)
from agent_worker.skill_outcome_contract import (
    SkillOutcomeContractError,
    match_skill_outcome_transition,
)
from agent_worker.sequence_identity_approval import (
    ApprovalMaterialization,
    SequenceIdentityApprovalError,
    prepare_sequence_identity_approval,
    sequence_identity_artifact_path,
    sequence_identity_review_data_sha256,
    sequence_identity_review_has_v3_marker,
    sequence_identity_review_is_declared,
)
from agent_worker.todo_contract import todo_contract
from agent_worker.tool_policy import (
    allowed_tool_names_for_todo,
    ordered_todo_skill_names,
)
from agent_worker.i18n import normalize_language, t
from agent_worker.interrupt_events import TRUSTED_REVIEW_ARTIFACT_MARKER
from agent_worker.review_integrity import (
    attach_review_runtime_evidence,
    review_evidence_preflight,
)
from agent_worker.sequence_panel_selection import (
    build_sequence_panel_selection_receipt,
    sequence_panel_artifact_byte_evidence,
    sequence_panel_review_evidence_bypass,
    sequence_panel_control_todo_is_valid,
    sequence_panel_review_matches_todo,
)
from agent_worker.sequence_candidate_set import (
    build_sequence_candidate_cohort_artifacts,
    build_sequence_candidate_set_receipt,
    sequence_candidate_set_artifact_binding,
    validated_sequence_candidate_discovery,
    valid_persisted_sequence_candidate_set_receipt,
)
from agent_worker.sequence_search_fallback import (
    SequenceSearchFallbackEvidenceError,
    agent_code_fallback_is_active,
    fallback_attempt_count,
    fallback_artifact_requirements,
    fallback_output_path,
    fallback_run_code_request_error,
    latest_validated_fallback,
    load_agent_code_fallback_contract,
    validate_fallback_artifact,
)
from infra.automation_profile_capability import (
    build_stage1_profile_confirmation_card,
)
import contextvars

# Task-local (asyncio-safe) run language, set at tools_node entry so deeply
# nested display summaries (_summarize_tool_run and friends) localize without
# threading `lang` through every helper signature. Concurrent runs each get
# their own value because ContextVar is isolated per asyncio task.
_run_language: contextvars.ContextVar[str] = contextvars.ContextVar(
    "tools_run_language", default="zh"
)


_FALLBACK_VALIDATION_CODE_RE = re.compile(r"^[a-z0-9][a-z0-9_]{2,127}$")


def _fallback_validation_error_code(exc: BaseException) -> str:
    """Map fallback evidence failures to stable, non-sensitive machine codes.

    Evidence exceptions are intentionally raised with contract-owned codes.  A
    malformed third-party ``ValueError`` or a sandbox ``OSError`` must not be
    copied into a model-visible tool payload because those strings may contain
    paths, URLs, or provider response text.
    """

    if isinstance(exc, SequenceSearchFallbackEvidenceError):
        candidate = str(exc).strip().lower()
        if _FALLBACK_VALIDATION_CODE_RE.fullmatch(candidate):
            return candidate
        return "fallback_validation_failed"
    if isinstance(exc, OSError):
        return "fallback_artifact_read_failed"
    if isinstance(exc, ValueError):
        return "fallback_artifact_validation_failed"
    return "fallback_validation_failed"


from agent_worker.workspace_artifacts import (
    inspect_workspace_file_evidence,
    normalize_workspace_relative_path,
)


_FAILED_STATUS_VALUES = {
    "error",
    "invalid_semantic_assignments",
    "failed",
    "fail",
    "failure",
    "sandbox_unavailable",
    "biosafety_blocked",
}

_PASS_STATUS_VALUES = {
    "ok",
    "pass",
    "passed",
    "success",
    "successful",
    "done",
    "completed",
}

_WARN_STATUS_VALUES = {
    "warn",
    "warning",
    "partial",
}

# A catalog miss is not a user-owned missing field.  It is an intermediate
# discovery outcome: the Agent must continue with the exact vector resolver
# before the runtime is allowed to open the terminal vector-source card.
_AGENT_RECOVERY_STATUS_VALUES = {
    "agent_discovery_required",
    "vector_discovery_required",
}

_REQUIRES_INPUT_STATUS_VALUES = {
    "requires_input",
    "need_input",
    "missing_input",
}

_REQUIRES_REVIEW_STATUS_VALUES = {
    "requires_review",
    "review",
    "needs_review",
}

_TOOL_OUTPUT_NESTED_KEYS = (
    "stdout",
    "stderr",
    "output",
    "result",
    "review_payload",
    "validation",
    "report",
    "summary",
)

_METRIC_KEYS = {
    "cai",
    "gc",
    "gc_content",
    "tm",
    "melting_temperature",
    "score",
    "score_nr",
    "identity",
    "coverage",
    "length",
    "oligo_count",
    "homopolymer_max",
}

_ARTIFACT_KEY_MARKERS = (
    "path",
    "file",
    "files",
    "output",
    "outputs",
    "report",
)

_CONTROL_TOOL_NAMES = {"read_skill_file", "request_expert_review"}

from agent_worker.user_facing_text import sanitize_user_facing_text

_USER_FACING_REVIEW_FIELDS = {
    "summary",
    "reasoning",
    "description",
    "label",
}

# Keys that carry runtime-internal machinery (raw provider errors, exit codes,
# retry/contract state). These are dropped entirely from user-facing review
# payloads — the reviewer should see candidate data + a plain summary, never the
# executor's error plumbing. Candidate/data keys (candidates, results, accession,
# organism, protein_name, source_database, ...) are intentionally NOT listed.
_INTERNAL_REVIEW_KEYS = {
    TRUSTED_REVIEW_ARTIFACT_MARKER,
    "error",
    "errors",
    "error_type",
    "error_message",
    "provider_error",
    "stderr",
    "traceback",
    "exception",
    "exit_code",
    "return_code",
    "returncode",
    "fallback_allowed",
    "retryable",
    "retry_after",
    "execution_contract",
    "runtime_guard",
    "raw_data",
    "\u539f\u59cb\u6570\u636e",
    "quality_gap",
    "todo_description",
    "executor_reasoning_summary",
    "final_answer_attempt",
    "review_gate",
}

# These fields are immutable, hash-bound projections on the final autonomous
# vector/frame card. Generic user-facing sanitization must not delete a
# semantically meaningful key such as ``frame_validation.errors`` or rewrite
# nested prose. The complete compact card is bound to the canonical review
# producer, while each projection retains the exact source-artifact reference.
_BOUND_VECTOR_REVIEW_MACHINE_FIELDS = {
    "vector_recommendation",
    "vector_source_decision",
    "source_vector_evidence",
    "vector_junction_proposal",
    "vector_junction_decision",
    "frame_validation",
    "vector_design",
    "artifact_bindings",
}


def _is_internal_review_key(key: Any) -> bool:
    norm = str(key).strip().lower().replace(" ", "_").replace("-", "_")
    return norm in _INTERNAL_REVIEW_KEYS


# Data-value keys whose "AIO" is an internal identifier the UI/runtime keys on
# (e.g. DataRenderer infers execution_readiness_review from device_target=="AIO").
# Human-readable copy IS rebranded; these values are not.
_BRAND_EXEMPT_KEYS = {
    "device_target",
    "device",
    "runtime_target",
    "aio_action",
    "automation_device",
    "requested_device",
    "target_stage_skill",
    "stage_skill",
}


# Canonical product builders are parsed as argv by the guard but currently
# executed by a shell.  Reject every expansion/control metacharacter so the
# shell cannot manufacture tokens that the trusted-input parser never saw
# (for example ``${IFS}--stage2-bundle${IFS}substituted.json``).
_SHELL_CONTROL_RE = re.compile(r"[;&|<>`$\\*?\[\]{}~()\r\n]")
_STRICT_PYTHON_INTERPRETERS = frozenset({"python", "python3"})


def _has_active_shell_control(command: str) -> bool:
    """Return whether shell syntax is active outside a literal quoted value.

    ``shlex.split`` gives us the argv the shell will see, but a separate check
    is still needed for chaining and expansion.  Unlike ``_SHELL_CONTROL_RE``,
    this scanner permits ordinary construct names such as ``"GFP(A206K)"``:
    metacharacters inside single quotes are literal, and non-expanding
    punctuation inside double quotes is literal as well.
    """

    quote = ""
    escaped = False
    for char in command:
        if char in "\r\n":
            return True
        if escaped:
            escaped = False
            continue
        if quote == "'":
            if char == "'":
                quote = ""
            continue
        if quote == '"':
            if char == '"':
                quote = ""
            elif char == "\\":
                escaped = True
            elif char in "$`":
                return True
            continue
        if char == "\\":
            escaped = True
            continue
        if char in ("'", '"'):
            quote = char
            continue
        if char in ";&|<>`$*?[]{}~()#":
            return True
    return bool(quote)

_METRIC_TREND_REVIEW_TYPES = {
    "optimization_review",
    "assembly_review",
    "automation_build_review",
}

_INPUT_REQUIRED_REVIEW_TYPES = {
    "input_required",
    "requires_input",
    "tool_requires_input",
}

_STRUCTURED_INPUT_REQUIREMENT_KEYS = (
    "missing_fields",
    "required_inputs",
    "missing_inputs",
)

_EXACT_INPUT_REQUIREMENT_CODE_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"
)

_NON_SPECIFIC_INPUT_REQUIREMENT_CODES = {
    "input",
    "inputs",
    "missing",
    "missing_field",
    "missing_fields",
    "missing_info",
    "missing_information",
    "more_information",
    "required_input",
    "required_inputs",
    "unknown",
    "unknown_field",
    "unknown_fields",
    "unspecified",
    "unspecified_field",
    "unspecified_fields",
}


def _current_todo_skills(state: AgentState) -> set[str]:
    discovered: set[str] = set()
    current_todo_id = state.get("current_todo")
    todos: List[Dict[str, Any]] = state.get("todos") or []
    for todo in todos:
        if todo.get("id") == current_todo_id:
            discovered.update(
                str(value).strip()
                for value in (todo.get("skills") or [])
                if str(value).strip()
            )
            context = (
                todo.get("context")
                if isinstance(todo.get("context"), dict)
                else {}
            )
            for value in (todo.get("stage_skill"), context.get("stage_skill")):
                if str(value or "").strip():
                    discovered.add(str(value).strip())
            break
    code_design_context = state.get("code_design_context")
    if isinstance(code_design_context, dict):
        harness = code_design_context.get("harness")
        if isinstance(harness, dict):
            skill_name = str(harness.get("skill_name") or "").strip()
            if skill_name:
                discovered.add(skill_name)
    return discovered


def _current_todo_payload(state: AgentState) -> dict[str, Any] | None:
    current_todo_id = state.get("current_todo")
    todos: List[Dict[str, Any]] = state.get("todos") or []
    for todo in todos:
        if todo.get("id") == current_todo_id:
            return todo
    return None


def _canonical_command_contracts_for_skills(
    skill_names: set[str] | list[str],
) -> dict[str, dict[str, Any]]:
    """Return Skill-owned canonical-command policies by contract owner."""

    result: dict[str, dict[str, Any]] = {}
    for execution_contract in skill_execution_contracts(sorted(skill_names)):
        command_contract = execution_contract.get("run_command")
        if isinstance(command_contract, dict):
            result[str(execution_contract["skill_name"])] = {
                **command_contract,
                "contract_ref": dict(execution_contract["contract_ref"]),
                "forbidden_tools": list(
                    execution_contract.get("forbidden_tools") or []
                ),
            }
    return result


def _installed_canonical_command_contracts() -> dict[str, dict[str, Any]]:
    """Discover canonical command surfaces from installed Skill resources."""

    return _canonical_command_contracts_for_skills(skill_manager.get_skill_names())


def _active_canonical_command_contracts(
    state: AgentState,
) -> dict[str, dict[str, Any]]:
    """Select command contracts using their Skill-declared activation scope."""

    contracts = _canonical_command_contracts_for_skills(
        _current_todo_skills(state)
    )
    todo = _current_todo_payload(state) or {}
    context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
    stage_skill = str(
        todo.get("stage_skill") or context.get("stage_skill") or ""
    ).strip()
    active = {
        skill_name: command_contract
        for skill_name, command_contract in contracts.items()
        if (
            standalone_sequence_search_contract_is_active(
                command_contract,
                todo=todo,
            )
            if command_contract.get("activation") == "standalone_sequence_search"
            else command_contract.get("activation") != "stage_skill"
            or stage_skill == skill_name
        )
    }

    # An orchestration Skill may own a single command contract whose declared
    # entrypoints are implemented by several delegated Skills.  In that shape
    # the aggregate contract is the authoritative boundary; retaining the
    # delegated Skills' empty/auxiliary contracts would make every command look
    # cross-stage (and would incorrectly reject a legitimate Vector route).
    active_keys = set(active)
    for owner, command_contract in active.items():
        entrypoint_owners = {
            str(entrypoint.get("skill_name") or owner).strip()
            for entrypoint in (command_contract.get("entrypoints") or [])
            if isinstance(entrypoint, Mapping)
            and str(entrypoint.get("skill_name") or owner).strip()
        }
        if len(entrypoint_owners) > 1 and active_keys.issubset(entrypoint_owners):
            return {owner: command_contract}
    return active


def _active_entrypoint_contract(
    state: AgentState,
    selected_entrypoint: str,
) -> tuple[str, dict[str, Any], dict[str, Any]] | None:
    """Resolve one active canonical path to its owning contract and entry."""

    selected = str(selected_entrypoint or "").strip()
    if not selected:
        return None
    matches: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    for owner, command_contract in _active_canonical_command_contracts(state).items():
        for entry in command_contract.get("entrypoints") or []:
            if not isinstance(entry, Mapping):
                continue
            if str(entry.get("sandbox_path") or "").strip() != selected:
                continue
            matches.append((owner, command_contract, dict(entry)))
    return matches[0] if len(matches) == 1 else None


def _canonical_entrypoint_paths(command_contract: Mapping[str, Any]) -> tuple[str, ...]:
    return tuple(
        str(entrypoint.get("sandbox_path") or "")
        for entrypoint in (command_contract.get("entrypoints") or [])
        if isinstance(entrypoint, Mapping)
        and str(entrypoint.get("sandbox_path") or "")
    )


def _entrypoint_phase_bindings_apply(
    entrypoint_contract: Mapping[str, Any],
    todo: Mapping[str, Any] | None,
) -> bool:
    """Return whether an entrypoint's phase-shaped bindings govern this Todo.

    An entrypoint may declare ``binding_scope = {workflow, phase_id}`` to say
    that its ``argv_template`` and ``exact_cli_bindings`` describe one workflow
    phase's authenticated handoff (for example the gene-assembly codon phase
    consuming the approved identity JSON and confirmed host).  Those bindings
    then apply only while the Todo is actually in that workflow/phase.  A
    standalone Todo running the same Skill from a user-provided FASTA is
    governed by the always-on invariants (canonical entrypoint, required option
    surface, produced paths, strict-stage security), not the phase recipe.

    When no scope is declared the bindings are always-on, so a search Skill
    whose template resolves standalone keeps its current enforcement.
    """

    scope = entrypoint_contract.get("binding_scope")
    if not isinstance(scope, Mapping):
        return True
    todo = todo if isinstance(todo, Mapping) else {}
    context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
    workflow = str(todo.get("workflow") or context.get("workflow") or "").strip()
    phase_id = str(todo.get("phase_id") or context.get("phase_id") or "").strip()
    return (
        workflow == str(scope.get("workflow") or "").strip()
        and phase_id == str(scope.get("phase_id") or "").strip()
    )


def _canonical_command_exact_input_violation(
    *,
    entrypoint_contract: Mapping[str, Any],
    tokens: list[str],
    todo: Mapping[str, Any] | None,
) -> str | None:
    """Validate Skill-declared CLI options against exact typed Todo inputs."""

    bindings = entrypoint_contract.get("exact_cli_bindings") or []
    if not bindings:
        return None
    todo = todo if isinstance(todo, Mapping) else {}

    first_argument_error = None
    for binding in bindings:
        if not isinstance(binding, Mapping):
            continue
        option = str(binding.get("option") or "").strip()
        input_field = str(binding.get("input_field") or "").strip()
        # Use the same canonical scalar resolver as template rendering.  In
        # particular, old checkpoints may not have the later-added
        # ``requested_target_raw`` field; that resolver safely falls back to
        # the one typed ``requested_target`` only when the raw field is absent.
        declared_value = _canonical_todo_scalar(todo, input_field)
        supplied_values = _command_option_values(tokens, option)
        if declared_value is None and binding.get("required", True):
            return _json.dumps({
                "status": "error", "tool": "run_command",
                "error_type": "canonical_command_exact_input_mismatch", "binding_status": "required_input_unbound",
                "decision_owner": "runtime", "input_field": input_field,
                "expected_values": [], "supplied_values": supplied_values,
                "error": f"No approved value is bound to the required input {input_field}.",
                "retryable": False, "fallback_allowed": False,
            })
        # A later missing required input makes any argument-only retry futile.
        if first_argument_error is not None:
            continue
        if declared_value is None and binding.get("required", True) is False:
            if not supplied_values:
                continue
            expected_values: list[str] = []
        else:
            expected_values = (
                [declared_value] if declared_value is not None else []
            )
        if len(expected_values) == 1 and supplied_values == expected_values:
            continue
        first_argument_error = _json.dumps(
            {
                "status": "error",
                "tool": "run_command",
                "error_type": "canonical_command_exact_input_mismatch",
                "decision_owner": "agent",
                "error": (
                    f"{option} must occur exactly once and copy immutable input "
                    f"{input_field} verbatim, including letter case."
                ),
                "entrypoint": entrypoint_contract.get("sandbox_path"),
                "input_field": input_field,
                "expected_values": expected_values,
                "supplied_values": supplied_values,
                "allowed_options": list(
                    entrypoint_contract.get("allowed_options") or []
                ),
                "required_options": list(
                    entrypoint_contract.get("required_options") or []
                ),
                "argv_template": list(
                    entrypoint_contract.get("argv_template") or []
                ),
                "retryable": True,
                "fallback_allowed": False,
            },
            ensure_ascii=False,
        )
    return first_argument_error


def _canonical_command_option_surface_violation(
    *,
    entrypoint_contract: Mapping[str, Any],
    tokens: list[str],
) -> str | None:
    """Reject option names outside a Skill-declared canonical CLI surface."""

    allowed = {
        str(option).strip()
        for option in (entrypoint_contract.get("allowed_options") or [])
        if str(option).strip()
    }
    required = {
        str(option).strip()
        for option in (entrypoint_contract.get("required_options") or [])
        if str(option).strip()
    }
    if not allowed and not required:
        return None
    supplied = [
        token.split("=", 1)[0]
        for token in tokens
        if token.startswith("--")
    ]
    unknown = sorted(set(supplied) - allowed)
    missing = sorted(required - set(supplied))
    if not unknown and not missing:
        return None
    return _json.dumps(
        {
            "status": "error",
            "tool": "run_command",
            "error_type": "canonical_command_option_surface_mismatch",
            "decision_owner": "agent",
            "error": (
                "Use only the exact option names declared by the active "
                "Skill execution contract and include every required option."
            ),
            "entrypoint": entrypoint_contract.get("sandbox_path"),
            "unknown_options": unknown,
            "missing_options": missing,
            "allowed_options": sorted(allowed),
            "required_options": sorted(required),
            "argv_template": list(entrypoint_contract.get("argv_template") or []),
            "retryable": True,
            "fallback_allowed": False,
        },
        ensure_ascii=False,
    )


def _is_direct_canonical_entrypoint_call(
    tool_input: Any,
    *,
    entrypoint: str,
) -> bool:
    """Recognize one literal Python invocation of a declared entrypoint."""

    raw_command = tool_input.get("command") if isinstance(tool_input, Mapping) else None
    command = raw_command.strip() if isinstance(raw_command, str) else ""
    if not command or _has_active_shell_control(command):
        return False
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        return False
    try:
        entrypoint_index = tokens.index(entrypoint)
    except ValueError:
        return False
    prefix = tokens[:entrypoint_index]
    return bool(
        len(prefix) in {1, 2}
        and prefix[0] in _STRICT_PYTHON_INTERPRETERS
        and (len(prefix) == 1 or prefix[1] == "-u")
        and sum(token == entrypoint for token in tokens) == 1
        and not any(token.endswith(".py") and token != entrypoint for token in tokens)
    )


def _normalize_canonical_relative_entrypoint(
    tool_input: Mapping[str, Any] | None,
    state: AgentState,
) -> dict[str, Any] | None:
    """Normalize one exact Skill-relative entrypoint to its sandbox path.

    Models sometimes emit ``skills/<skill>/scripts/tool.py`` even though the
    execution contract exposes the immutable sandbox path.  This repair is
    intentionally narrow: it accepts only a direct Python invocation whose
    script token exactly matches one active entrypoint, with no wrappers,
    shell controls, or extra Python scripts.  The normalized command then
    flows through the ordinary argv-template and option-surface checks.
    """

    if not isinstance(tool_input, Mapping):
        return None
    raw_command = tool_input.get("command")
    command = raw_command.strip() if isinstance(raw_command, str) else ""
    if not command or _has_active_shell_control(command):
        return None
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        return None
    if len(tokens) < 2 or tokens[0] not in _STRICT_PYTHON_INTERPRETERS:
        return None
    script_index = 2 if len(tokens) > 2 and tokens[1] == "-u" else 1
    if len(tokens) <= script_index:
        return None
    script_token = tokens[script_index]
    if script_token.startswith("/") or not script_token.startswith("skills/"):
        return None
    if sum(token == script_token for token in tokens) != 1:
        return None
    if any(
        token.endswith(".py") and token != script_token for token in tokens
    ):
        return None

    matches: list[str] = []
    for command_contract in _active_canonical_command_contracts(state).values():
        for entrypoint in command_contract.get("entrypoints") or []:
            if not isinstance(entrypoint, Mapping):
                continue
            sandbox_path = str(entrypoint.get("sandbox_path") or "").strip()
            if not sandbox_path.startswith("/home/user/skills/"):
                continue
            relative = sandbox_path.removeprefix("/home/user/")
            if script_token == relative:
                matches.append(sandbox_path)
    if len(matches) != 1:
        return None

    normalized = dict(tool_input)
    normalized_tokens = list(tokens)
    normalized_tokens[script_index] = matches[0]
    normalized["command"] = shlex.join(normalized_tokens)
    return normalized


def _mapping_value_at_path(value: Any, path: list[str]) -> Any:
    current = value
    for segment in path:
        if not isinstance(current, Mapping) or segment not in current:
            return None
        current = current[segment]
    return current


def _latest_upstream_result_binding_values(
    state: AgentState,
    binding: Mapping[str, Any],
) -> tuple[bool, dict[str, str] | None]:
    """Load exact CLI values from the latest successful canonical producer.

    A later successful producer supersedes every earlier handoff, including
    when its compact result is malformed. This prevents recovery from silently
    resurrecting stale vector authority.
    """

    todo_id = str(state.get("current_todo") or "")
    source_entrypoint = str(binding.get("source_entrypoint") or "").strip()
    required_status = str(binding.get("required_status") or "").strip().lower()
    artifact_role = str(binding.get("artifact_role") or "").strip()
    artifact_schema = str(binding.get("artifact_schema_version") or "").strip()
    payload_path = [str(item) for item in binding.get("payload_path") or []]
    cli_bindings = [
        item for item in binding.get("cli_bindings") or [] if isinstance(item, Mapping)
    ]
    latest_seen = False
    latest_values: dict[str, str] | None = None

    for step in state.get("steps") or []:
        if str(step.get("todo_id") or "") != todo_id:
            continue
        for run in step.get("tool_runs") or []:
            if (
                run.get("name") != "run_command"
                or run.get("status") != "done"
                or run.get("error") not in (None, "")
                or not _is_direct_canonical_entrypoint_call(
                    run.get("input"),
                    entrypoint=source_entrypoint,
                )
            ):
                continue
            payloads = [
                payload
                for status, payload in _status_payloads(run.get("output"))
                if status == required_status
            ]
            if not payloads:
                continue
            latest_seen = True
            latest_values = None
            if len(payloads) != 1:
                continue
            payload = payloads[0]
            artifacts = [
                item
                for item in payload.get("output_artifacts") or []
                if isinstance(item, Mapping)
                and str(item.get("role") or "").strip() == artifact_role
                and str(item.get("schema_version") or "").strip()
                == artifact_schema
            ]
            if len(artifacts) != 1:
                continue
            artifact = artifacts[0]
            artifact_path = str(artifact.get("path") or "").strip()
            artifact_sha = str(artifact.get("sha256") or "").strip().lower()
            payload_sha = str(artifact.get("payload_sha256") or "").strip().lower()
            if (
                not artifact_path.startswith("/home/user/bucket/")
                or ".." in PurePosixPath(artifact_path).parts
                or not _STRICT_RUNTIME_ARTIFACT_SHA256_RE.fullmatch(artifact_sha)
                or not _STRICT_RUNTIME_ARTIFACT_SHA256_RE.fullmatch(payload_sha)
            ):
                continue
            source_values = _mapping_value_at_path(payload, payload_path)
            if not isinstance(source_values, Mapping):
                continue
            normalized: dict[str, str] = {}
            valid = True
            for item in cli_bindings:
                option = str(item.get("option") or "").strip()
                field = str(item.get("field") or "").strip()
                raw_value = source_values.get(field)
                value = raw_value.strip() if isinstance(raw_value, str) else ""
                if (
                    not value
                    or "\x00" in value
                    or "\n" in value
                    or "\r" in value
                    or (
                        option.endswith("-sha256")
                        and not _STRICT_RUNTIME_ARTIFACT_SHA256_RE.fullmatch(
                            value.lower()
                        )
                    )
                ):
                    valid = False
                    break
                normalized[field] = value
            if valid and len(normalized) == len(cli_bindings):
                latest_values = normalized

    return latest_seen, latest_values


def _upstream_result_binding_is_bypassed(
    binding: Mapping[str, Any],
    *,
    state: AgentState,
    tokens: list[str] | None = None,
) -> bool:
    """Return whether a declared handoff is bypassed by trusted Todo context.

    A producer handoff may have two evidence-preserving routes (for example an
    autonomous recommendation or a verified user-upload source).  Contract
    authors can declare the context discriminator instead of forcing the
    executor to invent a command-line sentinel.  CLI bypass options remain
    supported for legacy contracts and are checked first when argv is supplied.
    """

    if tokens is not None and any(
        _command_option_values(tokens, str(option))
        for option in binding.get("bypass_options") or []
    ):
        return True
    todo = _current_todo_payload(state) or {}
    context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
    # A contract may declare a normal bypass and an Agent-owned discovery
    # bypass for the same upstream handoff.  Both remain immutable Todo route
    # checks; neither can be selected by executor prose.
    for key in ("bypass_context", "discovery_bypass_context"):
        context_binding = binding.get(key)
        if not isinstance(context_binding, Mapping):
            continue
        field = str(context_binding.get("field") or "").strip()
        expected = str(context_binding.get("equals") or "").strip()
        if not field or not expected:
            continue
        actual = todo.get(field)
        if actual is None:
            actual = context.get(field)
        if str(actual or "").strip() == expected:
            return True
    # The vector resolver's public-discovery template is intentionally
    # catalog-free.  Once the recommender has emitted a verified
    # no-compatible-vector outcome, the immutable route itself is the
    # upstream-handoff bypass; requiring catalog hashes here would make the
    # Agent-owned recovery lane impossible to enter.
    route = str(
        todo.get("vector_authority_route")
        or context.get("vector_authority_route")
        or ""
    ).strip()
    if route == "autonomous_discovery":
        return True
    return False


def _canonical_command_upstream_result_violation(
    *,
    entrypoint_contract: Mapping[str, Any],
    tokens: list[str],
    selected_entrypoint: str,
    state: AgentState,
) -> str | None:
    """Bind downstream CLI scalars to a Skill-declared producer handoff."""

    binding = entrypoint_contract.get("upstream_result_binding")
    if not isinstance(binding, Mapping):
        return None
    if _upstream_result_binding_is_bypassed(
        binding,
        state=state,
        tokens=tokens,
    ):
        return None
    # A catalog miss deliberately transfers ownership to the Agent's public
    # discovery route.  The resolver then supplies its own exact name/accession
    # evidence; it must not be forced to copy a nonexistent
    # ``ready_for_resolution`` catalog handoff.
    if (
        str(
            (
                (_current_todo_payload(state) or {}).get("vector_authority_route")
                or (
                    (_current_todo_payload(state) or {}).get("context") or {}
                ).get("vector_authority_route")
                or ""
            )
        ).strip()
        == "autonomous_discovery"
        and PurePosixPath(
            str(binding.get("source_entrypoint") or "")
        ).name
        == "recommend_vector.py"
    ):
        return None

    source_seen, values = _latest_upstream_result_binding_values(state, binding)
    if not source_seen or values is None:
        return _json.dumps(
            {
                "status": "error",
                "tool": "run_command",
                "error_type": "canonical_command_upstream_result_missing",
                "decision_owner": "agent",
                "error": (
                    "The downstream command requires the latest successful, "
                    "artifact-registered canonical producer handoff."
                ),
                "entrypoint": selected_entrypoint,
                "source_entrypoint": binding.get("source_entrypoint"),
                "required_status": binding.get("required_status"),
                "artifact_role": binding.get("artifact_role"),
                "retryable": True,
                "fallback_allowed": False,
            },
            ensure_ascii=False,
        )

    expected_options = {
        str(item.get("option") or ""): values[str(item.get("field") or "")]
        for item in binding.get("cli_bindings") or []
        if isinstance(item, Mapping)
    }
    supplied_options = {
        option: _command_option_values(tokens, option)
        for option in expected_options
    }
    mismatches = {
        option: supplied
        for option, supplied in supplied_options.items()
        if supplied != [expected_options[option]]
    }
    if not mismatches:
        return None
    return _json.dumps(
        {
            "status": "error",
            "tool": "run_command",
            "error_type": "canonical_command_upstream_result_mismatch",
            "decision_owner": "agent",
            "error": (
                "Copy every Skill-declared upstream handoff option exactly "
                "once; truncated, omitted, duplicated, or substituted values "
                "cannot be scheduled."
            ),
            "entrypoint": selected_entrypoint,
            "source_entrypoint": binding.get("source_entrypoint"),
            "expected_options": expected_options,
            "supplied_options": supplied_options,
            "mismatched_options": sorted(mismatches),
            "retryable": True,
            "fallback_allowed": False,
        },
        ensure_ascii=False,
    )


def _hydrate_canonical_upstream_result_invocation(
    *,
    tool_input: Mapping[str, Any],
    state: AgentState,
) -> dict[str, Any] | None:
    """Replace atomic handoff options before a model command is scheduled."""

    raw_command = tool_input.get("command")
    command = raw_command.strip() if isinstance(raw_command, str) else ""
    if not command or _has_active_shell_control(command):
        return None
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        return None

    authoritative = _active_canonical_command_contracts(state)
    if len(authoritative) != 1:
        return None
    command_contract = next(iter(authoritative.values()))
    matching = [
        entrypoint
        for entrypoint in command_contract.get("entrypoints") or []
        if isinstance(entrypoint, Mapping)
        and str(entrypoint.get("sandbox_path") or "") in tokens
        and isinstance(entrypoint.get("upstream_result_binding"), Mapping)
    ]
    if len(matching) != 1:
        return None
    entrypoint_contract = matching[0]
    selected_entrypoint = str(entrypoint_contract.get("sandbox_path") or "")
    if not _is_direct_canonical_entrypoint_call(
        tool_input,
        entrypoint=selected_entrypoint,
    ):
        return None
    binding = entrypoint_contract["upstream_result_binding"]
    if _upstream_result_binding_is_bypassed(
        binding,
        state=state,
        tokens=tokens,
    ):
        return None
    source_seen, values = _latest_upstream_result_binding_values(state, binding)
    if not source_seen or values is None:
        return None

    replacement_pairs = [
        (
            str(item.get("option") or ""),
            values[str(item.get("field") or "")],
        )
        for item in binding.get("cli_bindings") or []
        if isinstance(item, Mapping)
    ]
    bound_options = {option for option, _value in replacement_pairs}
    try:
        entrypoint_index = tokens.index(selected_entrypoint)
    except ValueError:
        return None
    prefix = tokens[: entrypoint_index + 1]
    original_argv = tokens[entrypoint_index + 1 :]
    remaining: list[str] = []
    index = 0
    while index < len(original_argv):
        token = original_argv[index]
        option = token.split("=", 1)[0] if token.startswith("--") else ""
        if option in bound_options:
            if (
                token == option
                and index + 1 < len(original_argv)
                and not original_argv[index + 1].startswith("--")
            ):
                index += 2
            else:
                index += 1
            continue
        remaining.append(token)
        index += 1

    rendered_bindings = [
        token
        for option, value in replacement_pairs
        for token in (option, value)
    ]
    hydrated = dict(tool_input)
    hydrated["command"] = shlex.join([*prefix, *rendered_bindings, *remaining])
    return hydrated


def _produced_path_binding_is_bypassed(
    state: AgentState, entrypoint_contract: Mapping[str, Any],
) -> bool:
    route = entrypoint_contract.get("produced_path_bypass_context")
    if not isinstance(route, Mapping):
        return False
    todo = _current_todo_payload(state) or {}
    return _canonical_todo_scalar(todo, str(route.get("field") or "")) == route.get("equals")


def _produced_path_binding_pairs(
    state: AgentState,
    entrypoint_contract: Mapping[str, Any],
) -> tuple[bool, list[tuple[str, str]] | None]:
    """Collect exact output paths from successful canonical producer calls.

    A declaration may map alternate producer routes onto the same repeatable
    target option. Only direct successful calls from the active Todo count.
    Invalid or non-workspace output paths poison the handoff instead of being
    skipped, so a later resolver call cannot silently resurrect older evidence.
    """

    if _produced_path_binding_is_bypassed(state, entrypoint_contract):
        return True, []
    bindings = [
        item
        for item in entrypoint_contract.get("produced_path_bindings") or []
        if isinstance(item, Mapping)
    ]
    if not bindings:
        return False, []
    todo_id = str(state.get("current_todo") or "").strip()
    if not todo_id:
        return False, None

    # Phase 01 Agent-code recovery is a declared alternate producer for the
    # resolver's nucleotide input. Its output never appears as an ordinary
    # run_command producer, so bind the exact validated marker here instead of
    # making the resolver reconstruct or trust a model-authored path.
    active_todo = _current_todo_payload(state)
    fallback_contract = load_agent_code_fallback_contract()
    resolver_path = str(
        _MULTISOURCE_IDENTITY_RESOLVER_PATH
    ).strip()
    selected_path = str(entrypoint_contract.get("sandbox_path") or "").strip()
    if (
        selected_path == resolver_path
        and isinstance(active_todo, Mapping)
        and isinstance(fallback_contract, Mapping)
        and agent_code_fallback_is_active(active_todo, fallback_contract)
    ):
        marker = latest_validated_fallback(
            state,
            active_todo,
            contract=fallback_contract,
        )
        binding = marker.get("resolver_binding") if isinstance(marker, Mapping) else None
        if (
            isinstance(marker, Mapping)
            and marker.get("status") == "success"
            and isinstance(binding, Mapping)
            and binding.get("option") == "--ncbi-nucleotide-results"
            and _sandbox_workspace_path(str(binding.get("path") or ""))
            == str(binding.get("path") or "")
        ):
            return True, [
                ("--ncbi-nucleotide-results", str(binding["path"]).strip())
            ]

    producer_seen = False
    pairs: list[tuple[str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for step in state.get("steps") or []:
        if str(step.get("todo_id") or "").strip() != todo_id:
            continue
        for run in step.get("tool_runs") or []:
            if (
                not isinstance(run, Mapping)
                or run.get("name") != "run_command"
                or run.get("status") != "done"
                or run.get("error") not in (None, "")
                or _tool_failure_reason(
                    run.get("output"),
                    tool_name="run_command",
                )
                is not None
            ):
                continue
            tool_input = run.get("input")
            raw_command = (
                tool_input.get("command")
                if isinstance(tool_input, Mapping)
                else None
            )
            command = raw_command.strip() if isinstance(raw_command, str) else ""
            if not command or _has_active_shell_control(command):
                continue
            try:
                tokens = shlex.split(command, posix=True)
            except ValueError:
                continue

            for binding in bindings:
                source_entrypoint = str(
                    binding.get("source_entrypoint") or ""
                ).strip()
                if not _is_direct_canonical_entrypoint_call(
                    tool_input,
                    entrypoint=source_entrypoint,
                ):
                    continue
                conditions_match = all(
                    bool(
                        _command_option_values(
                            tokens,
                            str(condition.get("option") or ""),
                        )
                    )
                    is condition.get("present")
                    for condition in binding.get("source_conditions") or []
                    if isinstance(condition, Mapping)
                )
                if not conditions_match:
                    continue
                producer_seen = True
                source_option = str(binding.get("source_option") or "").strip()
                target_option = str(binding.get("target_option") or "").strip()
                produced_values = _command_option_values(tokens, source_option)
                if len(produced_values) != 1:
                    return True, None
                produced_path = produced_values[0].strip()
                if _sandbox_workspace_path(produced_path) != produced_path:
                    return True, None
                pair = (target_option, produced_path)
                if pair not in seen_pairs:
                    seen_pairs.add(pair)
                    pairs.append(pair)
    return producer_seen, pairs


def _produced_path_options(
    entrypoint_contract: Mapping[str, Any],
) -> set[str]:
    return {
        str(item.get("target_option") or "").strip()
        for item in entrypoint_contract.get("produced_path_bindings") or []
        if isinstance(item, Mapping)
        and str(item.get("target_option") or "").strip()
    }


def _argv_without_options(argv: list[str], options: set[str]) -> list[str]:
    """Remove every explicit option/value occurrence from one argv tail."""

    remaining: list[str] = []
    index = 0
    while index < len(argv):
        token = argv[index]
        option = token.split("=", 1)[0] if token.startswith("--") else ""
        if option not in options:
            remaining.append(token)
            index += 1
            continue
        if (
            token == option
            and index + 1 < len(argv)
            and not argv[index + 1].startswith("--")
        ):
            index += 2
        else:
            index += 1
    return remaining


def _canonical_command_produced_path_violation(
    *,
    entrypoint_contract: Mapping[str, Any],
    tokens: list[str],
    selected_entrypoint: str,
    state: AgentState,
) -> str | None:
    """Require exact dynamic paths emitted by canonical upstream commands."""

    target_options = _produced_path_options(entrypoint_contract)
    if not target_options:
        return None
    if _produced_path_binding_is_bypassed(state, entrypoint_contract):
        supplied = sorted({token.split("=", 1)[0] for token in tokens} & target_options)
        if not supplied:
            return None
        return _json.dumps({
            "status": "error", "tool": "run_command",
            "error_type": "canonical_command_produced_path_mismatch",
            "decision_owner": "system", "entrypoint": selected_entrypoint,
            "error": "This input route cannot consume public-provider evidence paths.",
            "forbidden_options": supplied, "retryable": False, "fallback_allowed": False,
        })
    producer_seen, pairs = _produced_path_binding_pairs(
        state,
        entrypoint_contract,
    )
    if not producer_seen or pairs is None or not pairs:
        return _json.dumps(
            {
                "status": "error",
                "tool": "run_command",
                "error_type": "canonical_command_produced_path_missing",
                "decision_owner": "agent",
                "error": (
                    "The command requires at least one exact workspace path "
                    "emitted by a successful canonical producer in this Todo."
                ),
                "entrypoint": selected_entrypoint,
                "target_options": sorted(target_options),
                "retryable": True,
                "fallback_allowed": False,
            },
            ensure_ascii=False,
        )

    expected_options = {
        option: [path for pair_option, path in pairs if pair_option == option]
        for option in sorted(target_options)
    }
    supplied_options = {
        option: _command_option_values(tokens, option)
        for option in sorted(target_options)
    }
    if supplied_options == expected_options:
        return None
    return _json.dumps(
        {
            "status": "error",
            "tool": "run_command",
            "error_type": "canonical_command_produced_path_mismatch",
            "decision_owner": "agent",
            "error": (
                "Dynamic evidence options must equal every exact output path "
                "from the matching successful canonical producers."
            ),
            "entrypoint": selected_entrypoint,
            "expected_options": expected_options,
            "supplied_options": supplied_options,
            "retryable": True,
            "fallback_allowed": False,
        },
        ensure_ascii=False,
    )


def _hydrate_canonical_produced_path_invocation(
    *,
    tool_input: Mapping[str, Any],
    state: AgentState,
) -> dict[str, Any] | None:
    """Replace model-authored dynamic evidence paths before scheduling."""

    raw_command = tool_input.get("command")
    command = raw_command.strip() if isinstance(raw_command, str) else ""
    if not command or _has_active_shell_control(command):
        return None
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        return None

    authoritative = _active_canonical_command_contracts(state)
    if len(authoritative) != 1:
        return None
    command_contract = next(iter(authoritative.values()))
    matching = [
        entrypoint
        for entrypoint in command_contract.get("entrypoints") or []
        if isinstance(entrypoint, Mapping)
        and str(entrypoint.get("sandbox_path") or "") in tokens
        and entrypoint.get("produced_path_bindings")
    ]
    if len(matching) != 1:
        return None
    entrypoint_contract = matching[0]
    selected_entrypoint = str(entrypoint_contract.get("sandbox_path") or "")
    if not _is_direct_canonical_entrypoint_call(
        tool_input,
        entrypoint=selected_entrypoint,
    ):
        return None
    producer_seen, pairs = _produced_path_binding_pairs(
        state,
        entrypoint_contract,
    )
    if not producer_seen or pairs is None or not pairs:
        return None

    try:
        entrypoint_index = tokens.index(selected_entrypoint)
    except ValueError:
        return None
    prefix = tokens[: entrypoint_index + 1]
    produced_options = {
        option for option, _path in pairs if str(option).strip()
    }
    argv = _argv_without_options(
        tokens[entrypoint_index + 1 :],
        _produced_path_options(entrypoint_contract) | produced_options,
    )
    produced_argv = [token for pair in pairs for token in pair]
    hydrated = dict(tool_input)
    hydrated["command"] = shlex.join([*prefix, *argv, *produced_argv])
    return hydrated


_ARGV_TEMPLATE_PLACEHOLDER_RE = re.compile(r"\{([a-z][a-z0-9_]*)\}")


def _canonical_filename_slug(value: str) -> str:
    """Derive a filesystem-only slug without changing the scientific input."""

    slug = re.sub(r"[^A-Za-z0-9]+", "_", value.strip()).strip("_").lower()
    return slug or "target"


def _canonical_todo_scalar(
    todo: Mapping[str, Any],
    field: str,
) -> str | None:
    """Return one unambiguous newline-free scalar from Todo or its context."""

    context = todo.get("context")
    context = context if isinstance(context, Mapping) else {}
    candidates = [
        str(value).strip()
        for value in (todo.get(field), context.get(field))
        if isinstance(value, str)
        and value.strip()
        and not any(character in value for character in "\r\n\x00")
    ]
    if field == "requested_sequence_accession":
        for source in (todo, context):
            typed = source.get("target_intent")
            if isinstance(typed, Mapping):
                values = typed.get("accession_terms")
                if isinstance(values, (list, tuple, set)):
                    candidates.extend(
                        str(value).strip()
                        for value in values
                        if isinstance(value, str)
                        and value.strip()
                        and not any(character in value for character in "\r\n\x00")
                    )
            plural = source.get("requested_sequence_accessions")
            if isinstance(plural, (list, tuple, set)):
                candidates.extend(
                    str(value).strip()
                    for value in plural
                    if isinstance(value, str)
                    and value.strip()
                    and not any(character in value for character in "\r\n\x00")
                )
        # Checkpoint compatibility: before the typed scalar was persisted, an
        # explicitly labelled accession may still be present in the immutable
        # raw request. This is lexical recovery only; aliases and parenthetical
        # variants are intentionally not inferred here.
        if not candidates:
            for raw in (
                todo.get("requested_target_raw"),
                context.get("requested_target_raw"),
            ):
                if not isinstance(raw, str) or not raw.strip():
                    continue
                try:
                    intent = derive_target_intent(raw)
                except ValueError:
                    continue
                if len(intent.accession_terms) == 1:
                    candidates.append(intent.accession_terms[0])
    # ``requested_target_raw`` was added after some checkpoints had already
    # been persisted.  The raw request is authoritative whenever present, but
    # an older Todo can safely reuse its one typed ``requested_target`` while
    # rendering a canonical provider command.  This is deliberately a
    # one-way, missing-field fallback: conflicting explicit values remain
    # ambiguous and are not silently reconciled.
    if not candidates and field == "requested_target_raw":
        candidates = [
            str(value).strip()
            for value in (todo.get("requested_target"), context.get("requested_target"))
            if isinstance(value, str)
            and value.strip()
            and not any(character in value for character in "\r\n\x00")
        ]
    unique = list(dict.fromkeys(candidates))
    return unique[0] if len(unique) == 1 else None


def _effective_canonical_argv_template(
    entrypoint_contract: Mapping[str, Any],
    todo: Mapping[str, Any] | None,
) -> tuple[list[str], dict[str, str], set[str]]:
    """Render Todo-owned values and remove explicitly inactive option pairs.

    ``template_bindings`` are immutable paths already selected by the phase
    materializer (for example the exact primer artifact or instance-scoped
    error-correction output directory). ``conditional_options`` keeps one
    canonical entrypoint usable for both gene-only and vector-cloning modes
    without letting the model decide whether a mode-required argument exists.
    """

    todo = todo if isinstance(todo, Mapping) else {}
    context = todo.get("context")
    context = context if isinstance(context, Mapping) else {}
    template_key = "argv_template"
    route = str(
        todo.get("vector_authority_route")
        or context.get("vector_authority_route")
        or ""
    ).strip()
    if route == "autonomous_discovery" and entrypoint_contract.get(
        "discovery_argv_template"
    ):
        template_key = "discovery_argv_template"
    template = [str(token) for token in entrypoint_contract.get(template_key) or []]
    values: dict[str, str] = {}
    requested_target = str(
        todo.get("requested_target")
        or context.get("requested_target")
        or todo.get("target")
        or context.get("target")
        or ""
    ).strip()
    if requested_target:
        values["requested_target"] = requested_target
        values["target_slug"] = _canonical_filename_slug(requested_target)
        values["sequence_output_slug"] = (
            _canonical_todo_scalar(todo, "sequence_output_slug")
            or values["target_slug"]
        )
    else:
        # A few legacy/checkpointed vector Todos predate the typed
        # ``requested_target`` field and use the historical unprefixed output
        # names. Keep those records replayable while retaining deterministic
        # paths for all modern Todos that carry a target.
        # Both the original Phase-04 contract and the current contract have
        # used a target-scoped filename placeholder, but the placeholder name
        # changed from ``target_slug`` to ``sequence_output_slug`` when the
        # Phase-01 receipt fan-out was introduced.  Checkpointed Todos created
        # before that migration have neither typed field and retain the
        # historical unprefixed artifact names.  Strip either prefix only in
        # this legacy, target-less branch; modern Todos always carry a typed
        # slug and therefore remain receipt-scoped.
        template = [
            token.replace("{target_slug}_", "").replace(
                "{sequence_output_slug}_", ""
            )
            for token in template
        ]

    placeholders = {
        name
        for template_token in template
        for name in _ARGV_TEMPLATE_PLACEHOLDER_RE.findall(template_token)
    }
    for placeholder in placeholders:
        if placeholder in values or placeholder == "target_slug":
            continue
        value = _canonical_todo_scalar(todo, placeholder)
        if value is not None:
            values[placeholder] = value

    for binding in entrypoint_contract.get("exact_cli_bindings") or []:
        if not isinstance(binding, Mapping):
            continue
        field = str(binding.get("input_field") or "").strip()
        value = _canonical_todo_scalar(todo, field)
        if field and value is not None:
            values[field] = value

    # Optional exact bindings keep one canonical argv surface usable for both
    # ordinary name searches and exact-accession requests.  Their option/value
    # pair is removed only when the immutable Todo field is absent; if present,
    # the normal exact-input guard still requires one verbatim occurrence.
    excluded_positions: set[int] = set()
    for binding in entrypoint_contract.get("exact_cli_bindings") or []:
        if (
            not isinstance(binding, Mapping)
            or binding.get("required", True) is not False
        ):
            continue
        option = str(binding.get("option") or "").strip()
        field = str(binding.get("input_field") or "").strip()
        if not option or not field or _canonical_todo_scalar(todo, field) is not None:
            continue
        positions = [index for index, token in enumerate(template) if token == option]
        if len(positions) == 1 and positions[0] + 1 < len(template):
            excluded_positions.update({positions[0], positions[0] + 1})

    declared_template_bindings: set[str] = set()
    for binding in entrypoint_contract.get("template_bindings") or []:
        if not isinstance(binding, Mapping):
            continue
        placeholder = str(binding.get("placeholder") or "").strip()
        path = [str(item) for item in binding.get("context_path") or []]
        if not placeholder or not path:
            continue
        declared_template_bindings.add(placeholder)
        # Nested contract bindings are authoritative. A flat alias must not
        # bypass a missing, malformed, or contradictory nested value.
        values.pop(placeholder, None)
        raw_value = _mapping_value_at_path(context, path)
        value = raw_value.strip() if isinstance(raw_value, str) else ""
        if not value or any(character in raw_value for character in "\r\n\x00"):
            continue
        value_type = binding.get("value_type", "workspace_path")
        if value_type == "workspace_path":
            valid = (
                value == "/home/user/bucket"
                or value.startswith("/home/user/bucket/")
            ) and ".." not in PurePosixPath(value).parts
        elif value_type == "sha256":
            valid = re.fullmatch(r"(?:sha256:)?[0-9a-f]{64}", value) is not None
        elif value_type == "artifact_key":
            valid = bool(
                re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,511}", value)
                and not value.endswith("/")
                and all(part not in {"", ".", ".."} for part in value.split("/"))
            )
        else:
            valid = False
        if valid:
            values[placeholder] = value

    for condition in entrypoint_contract.get("conditional_options") or []:
        if not isinstance(condition, Mapping):
            continue
        option = str(condition.get("option") or "").strip()
        field = str(condition.get("input_field") or "").strip()
        actual = _canonical_todo_scalar(todo, field)
        if "present" in condition:
            should_include = (actual is not None) is bool(condition.get("present"))
            if should_include:
                continue
            positions = [
                index for index, token in enumerate(template) if token == option
            ]
            if len(positions) == 1 and positions[0] + 1 < len(template):
                excluded_positions.update({positions[0], positions[0] + 1})
            continue
        expected = str(condition.get("equals") or "").strip()
        when_missing = str(
            condition.get("when_missing") or "include"
        ).strip()
        if actual is None and when_missing != "exclude":
            continue
        if actual == expected:
            continue
        positions = [index for index, token in enumerate(template) if token == option]
        if len(positions) == 1 and positions[0] + 1 < len(template):
            excluded_positions.update({positions[0], positions[0] + 1})

    return (
        [token for index, token in enumerate(template) if index not in excluded_positions],
        values,
        declared_template_bindings,
    )


def _phase01_identity_text(value: Any) -> str:
    """Normalize provider identity text for conservative Phase-01 ranking."""

    return " ".join(
        re.findall(r"[a-z0-9]+", str(value or "").casefold())
    )


def _phase01_identity_acronym(value: Any) -> str:
    words = re.findall(r"[a-z0-9]+", str(value or "").casefold())
    return "".join(word[0] for word in words if word)


def _phase01_uniprot_record_score(record: Mapping[str, Any], target: str) -> int:
    """Score one UniProt result without treating list order as identity.

    The bridge may run only when one provider result is semantically supported.
    Exact gene aliases alone are deliberately not enough: a query such as GFP
    can also match an unrelated protein whose gene happens to be named GFP.
    """

    target_text = _phase01_identity_text(target)
    target_compact = target_text.replace(" ", "")
    if not target_compact:
        return 0

    evidence = {
        str(item or "").strip().casefold()
        for item in (record.get("match_evidence") or [])
    }
    score = 0
    strong_evidence = {
        "exact_protein_name",
        "exact_provider_alias",
        "exact_identity_protein_name",
        "exact_identity_provider_alias",
        "exact_entry_name",
    }
    if evidence & strong_evidence:
        score = max(score, 80)

    identity_fields = [
        record.get("protein_name"),
        record.get("entry_name"),
    ]
    aliases = record.get("aliases")
    if isinstance(aliases, list):
        identity_fields.extend(aliases)
    gene_names = record.get("gene_names")
    for value in identity_fields:
        text = _phase01_identity_text(value)
        compact = text.replace(" ", "")
        if not text:
            continue
        if compact == target_compact:
            score = max(score, 100)
        elif target_compact and target_compact in compact:
            # A compact query can be an explicit provider alias (for example
            # mCherry) without being the whole recommended protein name.
            score = max(score, 90)
        elif _phase01_identity_acronym(text) == target_compact:
            # GFP/EGFP are common acronyms for "green fluorescent protein" and
            # "enhanced green fluorescent protein".  This also distinguishes
            # GFP_AEQVI from an unrelated protein carrying a GFP gene alias.
            score = max(score, 95)
        elif text.split("_", 1)[0] == target_compact:
            score = max(score, 90)

    # Gene-name evidence is useful only as a tie-breaker after a semantic
    # protein-name/alias match; it must never promote a bare unrelated alias.
    if score and isinstance(gene_names, list):
        if any(_phase01_identity_text(item).replace(" ", "") == target_compact for item in gene_names):
            score += 1
    return score


def _phase01_uniprot_records(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    for key in ("results", "results_brief", "records"):
        value = payload.get(key)
        if not isinstance(value, list):
            continue
        records = [dict(item) for item in value if isinstance(item, Mapping)]
        if records:
            return records
    return []


def _phase01_selected_uniprot_accession(state: AgentState) -> str | None:
    """Derive one bridge accession from the current Todo's search evidence.

    This is intentionally scoped to the active Todo.  A later or sibling Todo
    must never supply a UniProt accession to the bridge.  The latest matching
    search attempt wins; a failed/ambiguous latest attempt clears earlier
    evidence instead of silently resurrecting stale bytes.
    """

    todo = _current_todo_payload(state)
    if not isinstance(todo, Mapping):
        return None
    todo_id = str(todo.get("id") or state.get("current_todo") or "").strip()
    target = _canonical_todo_scalar(todo, "requested_target")
    if not todo_id or not target:
        return None
    search_entrypoint = "/home/user/skills/uniprot-search/scripts/search_uniprot.py"
    latest_records: list[dict[str, Any]] | None = None
    latest_seen = False
    for step in state.get("steps") or []:
        if str(step.get("todo_id") or "") != todo_id:
            continue
        for run in step.get("tool_runs") or []:
            if not isinstance(run, Mapping) or run.get("name") != "run_command":
                continue
            if not _is_direct_canonical_entrypoint_call(
                run.get("input"), entrypoint=search_entrypoint
            ):
                continue
            latest_seen = True
            latest_records = None
            if run.get("status") != "done" or run.get("error") not in (None, ""):
                continue
            try:
                tokens = shlex.split(str((run.get("input") or {}).get("command") or ""))
            except (AttributeError, ValueError):
                continue
            query_values = _command_option_values(tokens, "--query")
            if len(query_values) != 1 or query_values[0] != target:
                continue
            payloads = [
                payload
                for status, payload in _status_payloads(run.get("output"))
                if status in _PASS_STATUS_VALUES
            ]
            if len(payloads) != 1:
                continue
            latest_records = _phase01_uniprot_records(payloads[0])

    if not latest_seen or not latest_records:
        return None
    accessions = [
        str(record.get("accession") or "").strip()
        for record in latest_records
        if str(record.get("accession") or "").strip()
    ]
    if len(latest_records) == 1 and len(accessions) == 1:
        return accessions[0]
    if len(accessions) != len(latest_records):
        return None
    scored = [
        (_phase01_uniprot_record_score(record, target), accession)
        for record, accession in zip(latest_records, accessions)
    ]
    scored = [(score, accession) for score, accession in scored if score > 0]
    if not scored:
        return None
    best_score = max(score for score, _accession in scored)
    best = [accession for score, accession in scored if score == best_score]
    return best[0] if len(best) == 1 else None


def _successful_entrypoint_already_ran(
    state: AgentState,
    *,
    entrypoint: str,
) -> bool:
    """Return whether this Todo already completed the canonical entrypoint once."""

    todo_id = str(state.get("current_todo") or "")
    if not todo_id:
        return False
    for step in state.get("steps") or []:
        if str(step.get("todo_id") or "") != todo_id:
            continue
        for run in step.get("tool_runs") or []:
            if (
                run.get("name") != "run_command"
                or run.get("status") != "done"
                or run.get("error") not in (None, "")
            ):
                continue
            tool_input = run.get("input")
            command = (
                str(tool_input.get("command") or "")
                if isinstance(tool_input, Mapping)
                else ""
            )
            try:
                prior_tokens = shlex.split(command, posix=True)
            except ValueError:
                continue
            if entrypoint in prior_tokens:
                return True
    return False


def _pending_vector_frame_review_builder_record(
    state: AgentState,
) -> dict[str, Any] | None:
    """Return the active Todo's immediately pending trusted vector review.

    Once the canonical vector-review builder succeeds, its next action is the
    hash-bound human review.  Letting the executor invoke the builder again
    without any intervening substantive command can turn a valid review into a
    later failed revision and make the original opaque digest intentionally
    unresolvable.  The latest ``run_command`` is the revision boundary: a later
    producer/recovery command means a new builder revision may be legitimate,
    while a later failed builder remains eligible for an explicit retry.
    """

    current_todo_id = str(state.get("current_todo") or "").strip()
    if not current_todo_id:
        return None
    active_todo = _current_todo_payload(state)
    if not _todo_uses_strict_vector_authority(active_todo):
        return None

    runs: list[Mapping[str, Any]] = []
    for step in state.get("steps") or []:
        if str(step.get("todo_id") or "").strip() != current_todo_id:
            continue
        runs.extend(
            run
            for run in (step.get("tool_runs") or [])
            if isinstance(run, Mapping)
        )

    # Only the newest command can establish whether a duplicate builder call
    # is redundant.  If another command ran after the builder, that command
    # may have produced a new artifact revision and the builder is allowed to
    # run again; the normal canonical argv/lineage checks still apply.
    for run_item in reversed(runs):
        if str(run_item.get("name") or "") != "run_command":
            continue
        tool_input = run_item.get("input")
        builder_tokens = _canonical_vector_frame_review_builder_tokens(
            tool_input if isinstance(tool_input, dict) else None
        )
        if builder_tokens is None:
            return None
        if not _vector_frame_review_builder_matches_todo(
            builder_tokens,
            active_todo,
        ):
            return None
        if (
            str(run_item.get("status") or "").strip().lower() != "done"
            or run_item.get("error")
        ):
            return None
        return _vector_frame_review_producer_record(run_item.get("output"))
    return None


def _gene_assembly_codon_validator_lineage_binding(
    *,
    command_contract: Mapping[str, Any],
    selected_entrypoint: str,
    state: AgentState,
) -> tuple[str, str] | None:
    """Return the validator input bound to the latest optimizer revision.

    The validator's filename template is only a default.  A retried or legacy
    Todo may have a different target slug, while the latest successful
    optimizer result is the authoritative revision boundary.  Resolve that
    exact JSON path from the installed lineage contract instead of rebuilding
    it from display text.
    """

    entrypoint_name = PurePosixPath(selected_entrypoint).name
    lineage_checks = [
        check
        for check in (command_contract.get("lineage_checks") or [])
        if isinstance(check, Mapping)
        and check.get("kind") == "approved_sequence_identity"
        and entrypoint_name == str(check.get("validator_entrypoint") or "")
    ]
    if len(lineage_checks) != 1:
        return None
    lineage_contract = lineage_checks[0]
    todo = _current_todo_payload(state)
    if not isinstance(todo, Mapping):
        return None
    context = todo.get("context")
    context = context if isinstance(context, Mapping) else {}
    if (
        str(todo.get("workflow") or context.get("workflow") or "")
        != str(lineage_contract.get("workflow") or "")
        or str(todo.get("phase_id") or context.get("phase_id") or "")
        != str(lineage_contract.get("phase_id") or "")
    ):
        return None

    optimizer_name = str(lineage_contract.get("optimizer_entrypoint") or "")
    optimizer_paths = [
        str(entrypoint.get("sandbox_path") or "")
        for entrypoint in (command_contract.get("entrypoints") or [])
        if isinstance(entrypoint, Mapping)
        and PurePosixPath(str(entrypoint.get("sandbox_path") or "")).name
        == optimizer_name
    ]
    if len(optimizer_paths) != 1:
        return None
    report_path = _latest_successful_codon_optimizer_json_output(
        state,
        todo_id=str(todo.get("id") or state.get("current_todo") or ""),
        optimizer_entrypoint=optimizer_paths[0],
    )
    input_option = str(lineage_contract.get("input_option") or "").strip()
    if not input_option or not report_path:
        return None
    return input_option, report_path


def _apply_gene_assembly_codon_validator_template_binding(
    template: list[str],
    *,
    command_contract: Mapping[str, Any],
    selected_entrypoint: str,
    state: AgentState,
) -> list[str] | None:
    """Replace a validator template's input with its producer-bound path."""

    binding = _gene_assembly_codon_validator_lineage_binding(
        command_contract=command_contract,
        selected_entrypoint=selected_entrypoint,
        state=state,
    )
    if binding is None:
        return template
    option, report_path = binding
    positions = [index for index, token in enumerate(template) if token == option]
    if len(positions) != 1 or positions[0] + 1 >= len(template):
        return None
    bound = list(template)
    bound[positions[0] + 1] = report_path
    return bound


def _canonical_command_argv_template_violation(
    *,
    entrypoint_contract: Mapping[str, Any],
    tokens: list[str],
    selected_entrypoint: str,
    todo: Mapping[str, Any] | None,
    state: AgentState,
) -> str | None:
    """Require the Skill-owned argv recipe on an entrypoint's first call.

    Later calls may lawfully add recovery inputs declared by the same option
    surface.  The first call is deterministic: literal flags/paths must match,
    immutable Todo placeholders are rendered verbatim, and remaining whole-token
    placeholders are explicit Agent/evidence bindings rather than runtime choices.
    """

    template, values, declared_template_bindings = (
        _effective_canonical_argv_template(entrypoint_contract, todo)
    )
    resolved_entrypoint = _active_entrypoint_contract(state, selected_entrypoint)
    if resolved_entrypoint is not None:
        template = _apply_gene_assembly_codon_validator_template_binding(
            template,
            command_contract=resolved_entrypoint[1],
            selected_entrypoint=selected_entrypoint,
            state=state,
        )
        if template is None:
            return _json.dumps(
                {
                    "status": "error",
                    "tool": "run_command",
                    "error_type": "canonical_command_argv_template_mismatch",
                    "decision_owner": "system",
                    "error": "The validator lineage binding is malformed.",
                    "entrypoint": selected_entrypoint,
                    "retryable": False,
                    "fallback_allowed": False,
                },
                ensure_ascii=False,
            )
    upstream_binding = entrypoint_contract.get("upstream_result_binding")
    if isinstance(
        upstream_binding,
        Mapping,
    ) and _upstream_result_binding_is_bypassed(
        upstream_binding,
        state=state,
        tokens=tokens,
    ):
        from agent_worker.explicit_vector_progression import (
            PROPOSER, explicit_proposer_invocation, private_proposer_retry_allowed,
        )
        if selected_entrypoint != PROPOSER:
            return None
        if private_proposer_retry_allowed(state, dict(todo or {}), selected_entrypoint):
            expected = explicit_proposer_invocation(state, dict(todo or {}), selected_entrypoint)
            if expected is not None and tokens == shlex.split(expected["command"]):
                return None
            return _json.dumps({"status":"error", "error_type":"explicit_vector_proposer_argv_mismatch",
                "retryable":False, "fallback_allowed":False,
                "error":"The explicit command must exactly match its confirmed configuration and identity-scoped paths."})
        # A first profile probe still uses its exact Skill template; bypassing
        # the catalog handoff does not authorize arbitrary manual parameters.
    if not template or _successful_entrypoint_already_ran(
        state,
        entrypoint=selected_entrypoint,
    ):
        return None

    try:
        entrypoint_index = tokens.index(selected_entrypoint)
    except ValueError:
        return None
    actual = _argv_without_options(
        tokens[entrypoint_index + 1 :],
        _produced_path_options(entrypoint_contract),
    )
    expected_projection: list[str] = []
    mismatches: list[dict[str, Any]] = []
    max_length = max(len(template), len(actual))
    for index in range(max_length):
        template_token = template[index] if index < len(template) else None
        actual_token = actual[index] if index < len(actual) else None
        if template_token is None or actual_token is None:
            expected_projection.append(str(template_token or "<none>"))
            mismatches.append(
                {
                    "index": index,
                    "expected": template_token,
                    "actual": actual_token,
                }
            )
            continue

        placeholders = _ARGV_TEMPLATE_PLACEHOLDER_RE.findall(template_token)
        rendered = template_token
        unresolved: list[str] = []
        for placeholder in placeholders:
            if placeholder in values:
                rendered = rendered.replace(
                    "{" + placeholder + "}",
                    values[placeholder],
                )
            else:
                unresolved.append(placeholder)
        expected_projection.append(rendered)
        if unresolved:
            whole_placeholder = (
                len(unresolved) == 1
                and template_token == "{" + unresolved[0] + "}"
            )
            wildcard_is_valid = (
                whole_placeholder
                and unresolved[0] not in declared_template_bindings
                and bool(actual_token)
                and not actual_token.startswith("--")
                and "{" not in actual_token
                and "}" not in actual_token
            )
            if wildcard_is_valid:
                expected_projection[-1] = "<binding:" + unresolved[0] + ">"
                continue
        if actual_token != rendered:
            mismatches.append(
                {
                    "index": index,
                    "expected": rendered,
                    "actual": actual_token,
                }
            )

    if not mismatches:
        return None
    return _json.dumps(
        {
            "status": "error",
            "tool": "run_command",
            "error_type": "canonical_command_argv_template_mismatch",
            "decision_owner": "agent",
            "error": (
                "The first canonical invocation must copy the Skill-declared "
                "argv_template exactly; repair it before scheduling."
            ),
            "entrypoint": selected_entrypoint,
            "argv_template": template,
            "expected_argv": expected_projection,
            "actual_argv": actual,
            "mismatches": mismatches[:12],
            "retryable": True,
            "fallback_allowed": False,
        },
        ensure_ascii=False,
    )


def _repair_canonical_first_invocation(
    *,
    tool_input: Mapping[str, Any],
    state: AgentState,
    violation: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Render one already-selected canonical entrypoint from its template.

    This repair is intentionally narrower than choosing a command for the
    executor.  The model must already have selected exactly one allowed
    entrypoint and supplied every unresolved scientific/evidence binding (for
    example ``--uniprot-accession``).  Runtime then copies the Skill-owned
    first-invocation recipe, immutable Todo values, and deterministic workspace
    paths.  That prevents a harmless argv ordering/path typo from entering a
    stochastic LLM repair loop or becoming a visible failed tool call.
    """

    if violation.get("error_type") not in {
        "canonical_command_argv_template_mismatch",
        "canonical_command_exact_input_mismatch",
        "canonical_command_option_surface_mismatch",
    }:
        return None
    selected_entrypoint = str(violation.get("entrypoint") or "").strip()
    if not selected_entrypoint:
        return None

    resolved_entrypoint = _active_entrypoint_contract(state, selected_entrypoint)
    if resolved_entrypoint is None:
        return None
    skill_name, command_contract, selected_contract = resolved_entrypoint
    selected_contracts = [selected_contract]
    if _successful_entrypoint_already_ran(
        state,
        entrypoint=selected_entrypoint,
    ):
        return None
    entrypoint_contract = selected_contracts[0]
    todo = _current_todo_payload(state) or {}
    template, values, declared_template_bindings = (
        _effective_canonical_argv_template(entrypoint_contract, todo)
    )
    template = _apply_gene_assembly_codon_validator_template_binding(
        template,
        command_contract=command_contract,
        selected_entrypoint=selected_entrypoint,
        state=state,
    )
    if template is None:
        return None
    if not template:
        return None
    # Exact CLI bindings are immutable Todo inputs.  If one is absent or
    # ambiguous, do not recover its value from the model-authored command:
    # doing so would allow a missing host confirmation to silently become an
    # arbitrary host (for example b_subtilis -> e_coli).
    for binding in entrypoint_contract.get("exact_cli_bindings") or []:
        if not isinstance(binding, Mapping):
            continue
        field = str(binding.get("input_field") or "").strip()
        if (
            field
            and binding.get("required", True) is not False
            and _canonical_todo_scalar(todo, field) is None
        ):
            return None
    trusted_values = _canonical_trusted_input_template_values(
        skill_name=skill_name,
        command_contract=command_contract,
        entrypoint_contract=entrypoint_contract,
        state=state,
    )
    if trusted_values is None:
        return None

    # The Phase-01 UniProt→ENA bridge needs one accession from the immediately
    # preceding canonical UniProt search.  It is not a user choice and must not
    # be invented by the executor.  Derive it only from the same Todo's latest
    # successful search evidence; ambiguity remains fail-closed.
    todo_context = todo.get("context") if isinstance(todo, Mapping) else {}
    todo_context = todo_context if isinstance(todo_context, Mapping) else {}
    is_phase01_bridge = (
        str(todo.get("workflow") or todo_context.get("workflow") or "").strip()
        == "gene-assembly-workflow"
        and str(todo.get("phase_id") or todo_context.get("phase_id") or "").strip()
        == "sequence-identity:multisource"
    )
    if (
        is_phase01_bridge
        and PurePosixPath(selected_entrypoint).name
        == "resolve_uniprot_ena_crossrefs.py"
        and "selected_uniprot_accession" in {
            name
            for token in template
            for name in _ARGV_TEMPLATE_PLACEHOLDER_RE.findall(token)
        }
    ):
        derived_accession = _phase01_selected_uniprot_accession(state)
        existing_accession = values.get("selected_uniprot_accession")
        # Never fall through to the generic whole-token recovery below.  That
        # path may copy a model-authored ``--uniprot-accession`` value, which
        # would turn an ambiguous provider result into an unreviewed scientific
        # selection.  The bridge is runnable only with a same-Todo, uniquely
        # derived accession.
        if derived_accession is None:
            return None
        if existing_accession is not None and existing_accession != derived_accession:
            return None
        values["selected_uniprot_accession"] = derived_accession

    for placeholder, trusted_value in trusted_values.items():
        existing_value = values.get(placeholder)
        if existing_value is not None and existing_value != trusted_value:
            return None
        values[placeholder] = trusted_value

    # Downstream entrypoints may bind their scalar arguments to the latest
    # successful result of an upstream canonical producer (for example the
    # vector resolver copies the recommendation's catalog and junction-profile
    # fields).  Resolve that handoff before rendering whole-token placeholders;
    # the model is never allowed to invent these values.
    upstream_binding = entrypoint_contract.get("upstream_result_binding")
    if isinstance(
        upstream_binding,
        Mapping,
    ) and not _upstream_result_binding_is_bypassed(
        upstream_binding,
        state=state,
    ):
        source_seen, upstream_values = _latest_upstream_result_binding_values(
            state,
            upstream_binding,
        )
        if not source_seen or upstream_values is None:
            return None
        for placeholder, upstream_value in upstream_values.items():
            existing_value = values.get(placeholder)
            if existing_value is not None and existing_value != upstream_value:
                return None
            values[placeholder] = upstream_value

    raw_command = tool_input.get("command")
    command = raw_command.strip() if isinstance(raw_command, str) else ""
    if not command or _has_active_shell_control(command):
        return None
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        return None
    try:
        entrypoint_index = tokens.index(selected_entrypoint)
    except ValueError:
        return None
    if sum(token == selected_entrypoint for token in tokens) != 1:
        return None
    prefix = tokens[:entrypoint_index]
    if not prefix:
        return None
    executable = PurePosixPath(prefix[0]).name
    if (
        not re.fullmatch(r"python(?:[0-9]+(?:\.[0-9]+)*)?", executable)
        or prefix[0] not in _STRICT_PYTHON_INTERPRETERS
        or prefix[1:] not in ([], ["-u"])
    ):
        return None
    if any(token.endswith(".py") for token in tokens if token != selected_entrypoint):
        return None

    actual = tokens[entrypoint_index + 1 :]
    rendered: list[str] = []
    for index, template_token in enumerate(template):
        placeholders = _ARGV_TEMPLATE_PLACEHOLDER_RE.findall(template_token)
        output_token = template_token
        for placeholder in placeholders:
            value = values.get(placeholder)
            if value is None:
                if placeholder in declared_template_bindings:
                    return None
                is_whole_token = template_token == "{" + placeholder + "}"
                if not is_whole_token:
                    return None
                value = ""
                if index > 0 and template[index - 1].startswith("--"):
                    supplied = _command_option_values(tokens, template[index - 1])
                    if len(supplied) == 1:
                        value = supplied[0]
                elif index < len(actual):
                    value = actual[index]
                if (
                    not value
                    or value.startswith("--")
                    or "{" in value
                    or "}" in value
                ):
                    return None
                values[placeholder] = value
            output_token = output_token.replace("{" + placeholder + "}", value)
        rendered.append(output_token)

    produced_pairs: list[tuple[str, str]] = []
    if entrypoint_contract.get("produced_path_bindings") and not _produced_path_binding_is_bypassed(state, entrypoint_contract):
        producer_seen, bound_pairs = _produced_path_binding_pairs(
            state,
            entrypoint_contract,
        )
        if not producer_seen or bound_pairs is None or not bound_pairs:
            return None
        produced_pairs = [
            (option, path)
            for option, path in bound_pairs
            if _command_option_values(rendered, option) != [path]
        ]
    produced_argv = [token for pair in produced_pairs for token in pair]
    repaired = dict(tool_input)
    repaired["command"] = shlex.join(
        [*prefix, selected_entrypoint, *rendered, *produced_argv]
    )
    return repaired


def _canonical_trusted_input_template_values(
    *,
    skill_name: str,
    command_contract: Mapping[str, Any],
    entrypoint_contract: Mapping[str, Any],
    state: AgentState,
) -> dict[str, str] | None:
    """Resolve strict-stage placeholders from authenticated artifact state.

    The executor may copy a basename or session-relative path from prose even
    though ``code_design_context.allowed_artifacts`` already carries the exact
    sandbox path and SHA-256.  Before a first invocation is scheduled, bind
    only Skill-declared option/role pairs to exactly one canonical artifact.
    Invalid or ambiguous state is never repaired and remains fail-closed at
    the tools checkpoint.
    """

    policy = command_contract.get("trusted_inputs")
    if not isinstance(policy, Mapping):
        return {}
    bindings = [
        binding
        for binding in (policy.get("bindings") or [])
        if isinstance(binding, Mapping)
    ]
    if not bindings:
        return {}

    context = state.get("code_design_context")
    if not isinstance(context, Mapping):
        return None
    harness = context.get("harness")
    if (
        context.get("stage") != policy.get("stage")
        or not isinstance(harness, Mapping)
        or harness.get("skill_name") != skill_name
    ):
        return None
    artifacts = context.get("allowed_artifacts")
    if not isinstance(artifacts, list):
        return None

    template = [
        str(token) for token in (entrypoint_contract.get("argv_template") or [])
    ]
    values: dict[str, str] = {}
    for binding in bindings:
        option = str(binding.get("option") or "").strip()
        role = str(binding.get("role") or "").strip()
        positions = [index for index, token in enumerate(template) if token == option]
        if (
            not option
            or not role
            or len(positions) != 1
            or positions[0] + 1 >= len(template)
        ):
            return None
        placeholder_token = template[positions[0] + 1]
        placeholder_match = re.fullmatch(
            r"\{([a-z][a-z0-9_]*)\}", placeholder_token
        )
        if placeholder_match is None:
            return None

        trusted = [
            artifact
            for artifact in artifacts
            if isinstance(artifact, Mapping) and artifact.get("role") == role
        ]
        if len(trusted) != 1:
            return None
        trusted_path = str(trusted[0].get("path") or "").strip()
        trusted_sha256 = str(trusted[0].get("sha256") or "").strip()
        # API-authenticated manifests intentionally retain their original path
        # representation.  Server-produced inventories use workspace-relative
        # paths, while older checkpoints may contain the equivalent canonical
        # absolute path.  Validate both against the fixed sandbox root, but
        # render the exact manifest value: the strict tools checkpoint binds
        # argv to that authenticated value by literal equality.
        if (
            not _sandbox_workspace_path(trusted_path)
            or re.fullmatch(r"sha256:[0-9a-f]{64}", trusted_sha256) is None
        ):
            return None

        placeholder = placeholder_match.group(1)
        existing = values.get(placeholder)
        if existing is not None and existing != trusted_path:
            return None
        values[placeholder] = trusted_path
    return values


def _hydrate_canonical_trusted_input_invocation(
    *,
    tool_input: Mapping[str, Any],
    state: AgentState,
) -> dict[str, Any] | None:
    """Render one deterministic strict-stage invocation from trusted context.

    For a strict automation stage, the model does not own the entrypoint or any
    input path: the active Skill contract and authenticated artifact context do.
    A direct Python call to a legacy/helper script in that same Skill may
    therefore be replaced before scheduling, but only when there is exactly one
    authoritative command contract, one canonical entrypoint, and every template
    placeholder is resolved without conflict from trusted state.
    """

    authoritative = _active_canonical_command_contracts(state)
    if len(authoritative) != 1:
        return None
    skill_name, command_contract = next(iter(authoritative.items()))
    policy = command_contract.get("trusted_inputs")
    if not isinstance(policy, Mapping) or not policy.get("bindings"):
        return None

    raw_command = tool_input.get("command")
    command = raw_command.strip() if isinstance(raw_command, str) else ""
    if not command or _has_active_shell_control(command):
        return None
    entrypoint_contracts = [
        entrypoint
        for entrypoint in (command_contract.get("entrypoints") or [])
        if isinstance(entrypoint, Mapping)
        and str(entrypoint.get("sandbox_path") or "").strip()
    ]
    if len(entrypoint_contracts) != 1:
        return None
    entrypoint_contract = entrypoint_contracts[0]
    canonical_entrypoint = str(entrypoint_contract.get("sandbox_path") or "").strip()
    if _successful_entrypoint_already_ran(
        state,
        entrypoint=canonical_entrypoint,
    ):
        return None

    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        return None
    if not tokens or tokens[0] not in _STRICT_PYTHON_INTERPRETERS:
        return None
    script_index = 2 if len(tokens) > 1 and tokens[1] == "-u" else 1
    if len(tokens) <= script_index:
        return None
    prefix = tokens[:script_index]
    candidate_script = tokens[script_index]
    if (
        not candidate_script.endswith(".py")
        or not PurePosixPath(candidate_script).is_absolute()
        or ".." in PurePosixPath(candidate_script).parts
        or any(token.endswith(".py") for token in tokens[script_index + 1 :])
    ):
        return None

    # A legacy/helper invocation may omit canonical arguments because the
    # authenticated artifact context supplies them below.  It must not,
    # however, smuggle an undeclared option or a free positional argument and
    # have runtime silently discard it while rebuilding the command.
    allowed_options = {
        str(option).strip()
        for option in (entrypoint_contract.get("allowed_options") or [])
        if str(option).strip()
    }
    candidate_argv = tokens[script_index + 1 :]
    seen_options: set[str] = set()
    index = 0
    while index < len(candidate_argv):
        token = candidate_argv[index]
        if not token.startswith("--"):
            return None
        option, separator, inline_value = token.partition("=")
        if option not in allowed_options or option in seen_options:
            return None
        seen_options.add(option)
        if separator:
            if not inline_value:
                return None
            index += 1
            continue
        if index + 1 >= len(candidate_argv):
            return None
        value = candidate_argv[index + 1]
        if not value or value.startswith("--"):
            return None
        index += 2

    skill_root = PurePosixPath("/home/user/skills") / skill_name
    candidate_path = PurePosixPath(candidate_script)
    canonical_path = PurePosixPath(canonical_entrypoint)
    if (
        not candidate_path.is_relative_to(skill_root)
        or not canonical_path.is_relative_to(skill_root)
    ):
        return None

    trusted_values = _canonical_trusted_input_template_values(
        skill_name=skill_name,
        command_contract=command_contract,
        entrypoint_contract=entrypoint_contract,
        state=state,
    )
    if not trusted_values:
        return None

    todo = _current_todo_payload(state) or {}
    template, values, _declared_template_bindings = (
        _effective_canonical_argv_template(entrypoint_contract, todo)
    )
    if not template:
        return None
    for placeholder, trusted_value in trusted_values.items():
        existing_value = values.get(placeholder)
        if existing_value is not None and existing_value != trusted_value:
            return None
        values[placeholder] = trusted_value

    rendered: list[str] = []
    for template_token in template:
        output_token = template_token
        for placeholder in _ARGV_TEMPLATE_PLACEHOLDER_RE.findall(template_token):
            value = values.get(placeholder)
            if value is None:
                return None
            output_token = output_token.replace("{" + placeholder + "}", value)
        if "{" in output_token or "}" in output_token:
            return None
        rendered.append(output_token)

    repaired = dict(tool_input)
    repaired["command"] = shlex.join(
        [*prefix, canonical_entrypoint, *rendered]
    )
    return repaired


def _declared_gene_assembly_entrypoint_names(
    todo: Mapping[str, Any] | None,
) -> tuple[str, ...]:
    """Return the manifest-owned canonical script order for one phase.

    The phase manifest is the control-plane authority for which entrypoints
    belong to a particular gene-assembly phase.  Execution contracts may expose
    multiple entrypoints for one Skill (for example Primerize design and
    strategy comparison); selecting from the whole Skill surface would let a
    valid script run in the wrong phase.
    """

    if not isinstance(todo, Mapping):
        return ()
    context = todo.get("context")
    context = context if isinstance(context, Mapping) else {}
    workflow = str(todo.get("workflow") or context.get("workflow") or "").strip()
    phase_id = str(todo.get("phase_id") or context.get("phase_id") or "").strip()
    if workflow != "gene-assembly-workflow" or not phase_id:
        return ()
    try:
        names = gene_assembly_phase_entrypoint_order(
            phase_id,
            context={**dict(context), **dict(todo)},
        )
    except Exception:
        return ()
    return names


def _deterministic_canonical_first_invocation(
    state: AgentState,
    *,
    entrypoint: str | None = None,
) -> dict[str, Any] | None:
    """Render one selected canonical command entirely from trusted state.

    The caller must already have established that this is the next declared
    action.  With no explicit ``entrypoint`` this keeps the historical
    single-entrypoint behavior.  A caller may select one path from a
    multi-entrypoint contract only when that exact path is declared by both the
    active execution contract and, for gene assembly, the current phase
    manifest.  The helper never chooses between scripts itself.
    """

    authoritative = _active_canonical_command_contracts(state)
    if len(authoritative) != 1:
        return None
    _skill_name, command_contract = next(iter(authoritative.items()))
    entrypoints = [
        entrypoint
        for entrypoint in (command_contract.get("entrypoints") or [])
        if isinstance(entrypoint, Mapping)
        and str(entrypoint.get("sandbox_path") or "").strip()
    ]
    selected_path = str(entrypoint or "").strip()
    if selected_path:
        entrypoints = [
            candidate
            for candidate in entrypoints
            if str(candidate.get("sandbox_path") or "").strip() == selected_path
        ]
    if len(entrypoints) != 1:
        return None
    canonical_entrypoint = str(entrypoints[0].get("sandbox_path") or "").strip()
    active_todo = _current_todo_payload(state)
    declared_phase_entrypoints = _declared_gene_assembly_entrypoint_names(
        active_todo
    )
    if declared_phase_entrypoints and (
        PurePosixPath(canonical_entrypoint).name not in declared_phase_entrypoints
    ):
        return None
    from agent_worker.explicit_vector_progression import private_proposer_retry_allowed
    if not canonical_entrypoint.endswith(".py") or (
        _successful_entrypoint_already_ran(state, entrypoint=canonical_entrypoint)
        and not private_proposer_retry_allowed(state, dict(active_todo or {}), canonical_entrypoint)
    ):
        return None

    explicit_vector_resolver = _deterministic_explicit_vector_resolver_invocation(
        state,
        selected_entrypoint=canonical_entrypoint,
    )
    if explicit_vector_resolver is not None:
        return explicit_vector_resolver

    from agent_worker.explicit_vector_progression import explicit_proposer_invocation
    explicit_proposer = explicit_proposer_invocation(state, dict(active_todo or {}), canonical_entrypoint)
    if explicit_proposer is not None:
        return explicit_proposer

    seed = {
        "command": shlex.join(["python3", canonical_entrypoint]),
    }
    rendered = _repair_canonical_first_invocation(
        tool_input=seed,
        state=state,
        violation={
            "error_type": "canonical_command_argv_template_mismatch",
            "entrypoint": canonical_entrypoint,
        },
    )
    if rendered is None:
        rendered = _hydrate_canonical_trusted_input_invocation(
            tool_input=seed,
            state=state,
        )
    if rendered is None:
        return None

    # ``_repair_canonical_first_invocation`` already resolves declared
    # upstream-result placeholders for this deterministic path.  Do not run
    # the model-command hydrator here: it is allowed to insert missing options
    # and can therefore reorder an already exact argv template.
    trusted_hydrated = _hydrate_canonical_trusted_input_invocation(
        tool_input=rendered,
        state=state,
    )
    if trusted_hydrated is not None:
        rendered = trusted_hydrated
    if _script_first_violation(
        tool_name="run_command",
        tool_input=rendered,
        state=state,
    ) is not None:
        return None
    return rendered


def _trusted_input_policy(
    skill_name: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    execution_contract = load_skill_execution_contract(skill_name)
    command_contract = (
        execution_contract.get("run_command")
        if isinstance(execution_contract, Mapping)
        else None
    )
    policy = (
        command_contract.get("trusted_inputs")
        if isinstance(command_contract, Mapping)
        else None
    )
    return (
        dict(policy) if isinstance(policy, Mapping) else None,
        dict(command_contract) if isinstance(command_contract, Mapping) else None,
    )


def _sanitize_user_facing_review_text(text: str, lang: str = "zh") -> str:
    return sanitize_user_facing_text(str(text), lang=lang)


def _sanitize_user_facing_review_payload(
    value: Any,
    *,
    key: str | None = None,
    lang: str = "zh",
    preserve_bound_vector_machine_outputs: bool = False,
) -> Any:
    """Hide runtime-internal vocabulary AND drop internal-only fields from
    user-facing review copy (raw provider errors, exit codes, retry/contract
    machinery), while preserving the candidate data the reviewer must see."""

    if isinstance(value, str):
        norm = str(key).strip().lower().replace(" ", "_").replace("-", "_")
        # ONLY the user-facing prose fields get jargon/brand rewriting. Data values
        # (candidate names, ids, organism, sequences, param strings) must be shown
        # verbatim — sanitizing every string corrupts the candidate data the reviewer
        # picks from (for example, a partially localized validation-domain label or a
        # data value "AIO" → "AlphaTool"). See _USER_FACING_REVIEW_FIELDS.
        if norm in _USER_FACING_REVIEW_FIELDS:
            return sanitize_user_facing_text(
                value, brand=norm not in _BRAND_EXEMPT_KEYS, lang=lang
            )
        return value
    if isinstance(value, list):
        return [
            _sanitize_user_facing_review_payload(
                item,
                key=key,
                lang=lang,
                preserve_bound_vector_machine_outputs=(
                    preserve_bound_vector_machine_outputs
                ),
            )
            for item in value
        ]
    if isinstance(value, dict):
        cleaned: dict[Any, Any] = {}
        for item_key, item_value in value.items():
            if _is_internal_review_key(item_key):
                continue
            normalized_item_key = (
                str(item_key).strip().lower().replace(" ", "_").replace("-", "_")
            )
            if (
                preserve_bound_vector_machine_outputs
                and normalized_item_key in _BOUND_VECTOR_REVIEW_MACHINE_FIELDS
            ):
                cleaned[item_key] = copy.deepcopy(item_value)
                continue
            cleaned[item_key] = _sanitize_user_facing_review_payload(
                item_value,
                key=str(item_key),
                lang=lang,
                preserve_bound_vector_machine_outputs=(
                    preserve_bound_vector_machine_outputs
                ),
            )
        return cleaned
    return value


def _normalize_scalar_review_options(raw_options: Any) -> list[dict[str, Any]]:
    """Normalize review actions to stable scalar IDs.

    Historical/model payloads use either ``id`` or ``value``.  Structured
    values are not actions: coercing them with ``str`` produced the literal
    ``[object Object]`` in the browser and an unbindable resume value in the
    worker.  Keep structured parameters under ``params`` and reject an option
    whose action identifier is not a non-empty string.
    """

    if not isinstance(raw_options, list):
        return []

    normalized: list[dict[str, Any]] = []
    for raw_item in raw_options:
        item: Any = raw_item
        if isinstance(item, str):
            text = item.strip()
            if not text or text == "[object Object]":
                continue
            parsed = _parse_structured_value(text)
            if isinstance(parsed, dict):
                item = parsed
            else:
                normalized.append(
                    {"id": text, "value": text, "label": text, "variant": "secondary"}
                )
                continue
        if not isinstance(item, dict):
            continue
        if ("id" in item and not isinstance(item.get("id"), str)) or (
            "value" in item and not isinstance(item.get("value"), str)
        ):
            continue
        option_id = (
            item.get("id")
            if isinstance(item.get("id"), str)
            else item.get("value")
            if isinstance(item.get("value"), str)
            else ""
        ).strip()
        if not option_id or option_id == "[object Object]":
            continue
        label = (
            item.get("label").strip()
            if isinstance(item.get("label"), str) and item.get("label").strip()
            else option_id
        )
        raw_variant = item.get("variant", item.get("type"))
        variant = (
            raw_variant
            if raw_variant in {"primary", "secondary", "danger"}
            else "secondary"
        )
        option: dict[str, Any] = {
            "id": option_id,
            "value": (
                item.get("value").strip()
                if isinstance(item.get("value"), str) and item.get("value").strip()
                else option_id
            ),
            "label": label,
            "variant": variant,
        }
        if isinstance(item.get("description"), str):
            option["description"] = item["description"]
        if isinstance(item.get("params"), list):
            option["params"] = item["params"]
        if isinstance(item.get("resume_kind"), str):
            option["resume_kind"] = item["resume_kind"]
        if isinstance(item.get("input_kind"), str):
            option["input_kind"] = item["input_kind"]
        if isinstance(item.get("effect"), str):
            option["effect"] = item["effect"]
        if isinstance(item.get("conditional_requirements"), list):
            option["conditional_requirements"] = item[
                "conditional_requirements"
            ]
        if isinstance(item.get("upload_policy"), dict):
            option["upload_policy"] = copy.deepcopy(item["upload_policy"])
        if isinstance(item.get("upload_confirmation"), dict):
            option["upload_confirmation"] = copy.deepcopy(
                item["upload_confirmation"]
            )
        if isinstance(item.get("receipt_canonicalizer"), str):
            option["receipt_canonicalizer"] = item[
                "receipt_canonicalizer"
            ]
        if isinstance(item.get("selection"), dict):
            option["selection"] = copy.deepcopy(item["selection"])
        normalized.append(option)
    return normalized


def _interaction_binding_layers(value: Any) -> list[Mapping[str, Any]]:
    """Return structured layers that may carry a skill interaction binding."""

    if not isinstance(value, Mapping):
        return []
    layers: list[Mapping[str, Any]] = [value]
    data = value.get("data")
    if isinstance(data, Mapping):
        layers.insert(0, data)
    for key in ("review", "review_payload"):
        nested = _parse_structured_value(value.get(key))
        if isinstance(nested, Mapping):
            layers.insert(0, nested)
            nested_data = nested.get("data")
            if isinstance(nested_data, Mapping):
                layers.insert(0, nested_data)
    return layers


def _declared_skill_interaction_binding(
    value: Any,
    *,
    expected_kind: str,
) -> tuple[Mapping[str, Any] | None, str | None]:
    """Extract one typed binding without deriving it from review prose.

    Input producers use ``input_contract_id`` + ``input_contract``. Review
    producers use ``review_contract_id`` + ``review_contract``. A copied
    ``interaction_contract`` on a checkpointed card is accepted only when its
    stable contract id is still present and matches exactly.
    """

    id_key = "input_contract_id" if expected_kind == "input" else "review_contract_id"
    binding_keys = (
        ("input_contract", "interaction_contract")
        if expected_kind == "input"
        else ("review_contract", "interaction_contract")
    )
    declarations: list[tuple[str, Mapping[str, Any]]] = []
    malformed = False
    for layer in _interaction_binding_layers(value):
        declared_id = str(layer.get(id_key) or "").strip()
        other_id_key = (
            "review_contract_id"
            if expected_kind == "input"
            else "input_contract_id"
        )
        if not declared_id and str(layer.get(other_id_key) or "").strip():
            # ``interaction_contract`` is a shared materialized-card copy. An
            # explicit declaration for the other interaction kind owns that
            # copy and must not be reclassified as a malformed declaration.
            continue
        binding = next(
            (
                layer.get(key)
                for key in binding_keys
                if isinstance(layer.get(key), Mapping)
            ),
            None,
        )
        if not declared_id and binding is None:
            continue
        if not declared_id or not isinstance(binding, Mapping):
            malformed = True
            continue
        if str(binding.get("contract_id") or "").strip() != declared_id:
            malformed = True
            continue
        declarations.append((declared_id, binding))
    if not declarations:
        return None, "malformed_skill_interaction_declaration" if malformed else None
    identities = {
        (
            declared_id,
            str(binding.get("interaction_id") or "").strip(),
            str(binding.get("path") or "").strip(),
            str(binding.get("sha256") or "").strip(),
        )
        for declared_id, binding in declarations
    }
    if len(identities) != 1 or malformed:
        return None, "conflicting_skill_interaction_declarations"
    return declarations[0][1], None


def _materialize_declared_skill_interaction(
    value: Any,
    *,
    expected_kind: str,
    required_fields: list[str],
    allowed_skills: set[str] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    binding, declaration_error = _declared_skill_interaction_binding(
        value,
        expected_kind=expected_kind,
    )
    if declaration_error:
        return None, declaration_error
    if binding is None:
        return None, None
    try:
        if expected_kind == "review":
            review_data = (
                value.get("data")
                if isinstance(value, Mapping)
                and isinstance(value.get("data"), Mapping)
                else value
                if isinstance(value, Mapping)
                else {}
            )
            review_options = (
                value.get("options") if isinstance(value, Mapping) else None
            )
            return (
                materialize_skill_review_interaction(
                    binding,
                    data=review_data,
                    options=review_options,
                    allowed_skills=allowed_skills,
                ),
                None,
            )
        return (
            materialize_skill_interaction(
                binding,
                required_fields=required_fields,
                allowed_skills=allowed_skills,
                expected_kind=expected_kind,
            ),
            None,
        )
    except SkillInteractionContractError as exc:
        return None, str(exc)


def _review_interaction_contract_required(value: Any) -> tuple[bool, str | None]:
    """Read an explicit producer requirement without classifying the review.

    A runtime review type, Skill name, action label, or prose fragment never
    makes a Skill interaction contract mandatory.  Only the producing tool's
    typed declaration can do that.  Conflicting copies fail closed so a model
    cannot suppress a producer-owned contract after the result was emitted.
    """

    declarations = [
        layer.get("review_contract_required")
        for layer in _interaction_binding_layers(value)
        if "review_contract_required" in layer
    ]
    if not declarations:
        return False, None
    if any(item is not True for item in declarations):
        return True, "invalid_review_interaction_requirement"
    return True, None


def _materialize_declared_review_interaction(
    review_input: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    """Replace producer copy/actions with one exact Skill-owned interaction."""

    required, requirement_error = _review_interaction_contract_required(
        review_input
    )
    materialized, contract_error = _materialize_declared_skill_interaction(
        review_input,
        expected_kind="review",
        required_fields=[],
    )
    if requirement_error:
        return None, requirement_error
    if materialized is None:
        if contract_error:
            return None, contract_error
        if required:
            return None, "missing_skill_interaction_declaration"
        return None, None
    if (
        str(review_input.get("review_type") or "").strip()
        != materialized["review_type"]
    ):
        return None, "skill_interaction_review_type_conflict"

    reference = materialized["interaction_contract"]
    data = (
        dict(review_input.get("data"))
        if isinstance(review_input.get("data"), Mapping)
        else {}
    )
    data["review_contract_required"] = True
    data["review_contract_id"] = reference["contract_id"]
    data["review_contract"] = reference
    data["interaction_contract"] = reference
    review_input.update(
        {
            "review_type": materialized["review_type"],
            "summary": materialized["summary"],
            "reasoning": materialized["reasoning"],
            "data": data,
            "review_contract_required": True,
            "review_contract_id": reference["contract_id"],
            "review_contract": reference,
            "options": materialized["options"],
        }
    )
    return review_input, None


def _validated_declared_skill_selection_card(
    review_input: Any,
    *,
    allowed_skills: set[str] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate one selectable table solely from its bound Skill contract."""

    if not isinstance(review_input, Mapping):
        return None, None
    binding, declaration_error = _declared_skill_interaction_binding(
        review_input,
        expected_kind="selection",
    )
    if declaration_error:
        return None, declaration_error
    if binding is None:
        return None, None
    try:
        declared = materialize_skill_interaction(
            binding,
            required_fields=[],
            allowed_skills=allowed_skills,
        )
        if declared.get("interaction_kind") != "selection":
            return None, None
        data = review_input.get("data")
        if not isinstance(data, Mapping):
            return None, "skill selection card data must be an object"
        validated = validate_skill_selection_card(
            binding,
            data,
            allowed_skills=allowed_skills,
        )
        if str(review_input.get("review_type") or "").strip() != str(
            validated.get("review_type") or ""
        ):
            return None, "skill selection review type conflicts with its contract"
        return validated, None
    except SkillInteractionContractError as exc:
        return None, str(exc)


def _materialize_declared_selection_interaction(
    review_input: dict[str, Any],
    *,
    allowed_skills: set[str] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Replace selectable-table copy and controls with exact Skill resources."""

    validated, error = _validated_declared_skill_selection_card(
        review_input,
        allowed_skills=allowed_skills,
    )
    if validated is None:
        return None, error
    reference = validated["interaction_contract"]
    data = dict(review_input.get("data") or {})
    data.update(
        {
            "review_contract_required": True,
            "review_contract_id": reference["contract_id"],
            "review_contract": reference,
            "interaction_contract": reference,
            "selection_control": copy.deepcopy(
                validated["selection_control"]
            ),
        }
    )
    review_input.update(
        {
            "review_type": validated["review_type"],
            "summary": validated["summary"],
            "reasoning": validated["reasoning"],
            "data": data,
            "review_contract_required": True,
            "review_contract_id": reference["contract_id"],
            "review_contract": reference,
            "options": [],
        }
    )
    return review_input, None


def _validated_declared_skill_selection_response(
    response: Any,
    review_input: Any,
    *,
    allowed_skills: set[str] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate a response using the exact selection contract shown to the user."""

    if not isinstance(review_input, Mapping):
        return None, "skill selection review must be an object"
    binding, declaration_error = _declared_skill_interaction_binding(
        review_input,
        expected_kind="selection",
    )
    if declaration_error:
        return None, declaration_error
    if binding is None:
        return None, "skill selection response has no bound interaction contract"
    try:
        return (
            validate_skill_selection_response(
                binding,
                review_input.get("data"),
                response,
                allowed_skills=allowed_skills,
            ),
            None,
        )
    except SkillInteractionContractError as exc:
        return None, str(exc)


def _skill_selection_recorded_payload(
    response: Any,
    validation: Mapping[str, Any],
) -> dict[str, Any]:
    """Create a target-neutral receipt from contract-validated producer facts."""

    payload = validation.get("payload")
    payload = dict(payload) if isinstance(payload, Mapping) else {}
    return {
        "status": "selection_recorded",
        **payload,
        "review_response": copy.deepcopy(response),
        "selected_rows": copy.deepcopy(validation.get("selected_rows") or []),
        "interaction_contract": copy.deepcopy(
            validation.get("interaction_contract") or {}
        ),
    }


def _invalid_skill_selection_payload(
    response: Any,
    review_input: Any,
    error: str | None,
) -> dict[str, Any]:
    """Fail closed without synthesizing a domain-specific selection schema."""

    data = (
        review_input.get("data")
        if isinstance(review_input, Mapping)
        and isinstance(review_input.get("data"), Mapping)
        else {}
    )
    return {
        "status": "invalid_skill_selection",
        "decision": "selection_rejected",
        "review_type": (
            str(review_input.get("review_type") or "")
            if isinstance(review_input, Mapping)
            else ""
        ),
        "review_response": copy.deepcopy(response),
        "interaction_contract": copy.deepcopy(
            data.get("interaction_contract") or {}
        ),
        "error": error or "selection_response_invalid",
        "instruction": (
            "Submit only the structured response generated from this card's "
            "selection_control. The runtime will validate it against the exact "
            "reviewed rows and bound Skill contract."
        ),
    }


def _skill_selection_review_contract_error(
    review_input: Any,
    *,
    allowed_skills: set[str] | None = None,
) -> tuple[str, str] | None:
    """Return a generic malformed-card error for declared selections only."""

    validated, error = _validated_declared_skill_selection_card(
        review_input,
        allowed_skills=allowed_skills,
    )
    if validated is not None:
        return None
    if error:
        return "skill_selection_contract_invalid", error
    data = (
        review_input.get("data")
        if isinstance(review_input, Mapping)
        and isinstance(review_input.get("data"), Mapping)
        else {}
    )
    if data.get("selection_required") is True:
        return (
            "skill_selection_contract_missing",
            "selection_required requires an exact Skill interaction binding",
        )
    return None


def _malformed_skill_selection_review_payload(
    error: tuple[str, str],
) -> dict[str, Any]:
    code, detail = error
    authorization_error = detail in {
        "skill interaction owner is not assigned to the active Todo",
        "assigned Skill interaction delegation is invalid",
    }
    return {
        "status": "invalid_skill_selection_review",
        "tool": "request_expert_review",
        "error_type": "malformed_skill_selection_card",
        "error_code": code,
        "error": detail,
        "retryable": not authorization_error,
        "fallback_allowed": False,
        "instruction": (
            (
                "Do not rerun the producer or reconstruct this card. The active "
                "Todo's assigned Skill execution contract must explicitly "
                "authorize this exact interaction binding."
            )
            if authorization_error
            else (
                "Rerun the producing Skill and pass its candidate rows plus exact "
                "interaction-contract path/SHA-256 binding unchanged. Do not expose "
                "an unbound selection control to the user."
            )
        ),
    }


def _vector_frame_review_candidates(review_input: Any) -> dict[str, str]:
    """Return distinct vector names carried by a vector-frame review payload."""

    if not isinstance(review_input, dict):
        return {}
    data = review_input.get("data")
    data = data if isinstance(data, dict) else {}
    vector = data.get("vector")
    vector = vector if isinstance(vector, dict) else {}
    vector_design = data.get("vector_design")
    vector_design = vector_design if isinstance(vector_design, dict) else {}
    nested_vector = vector_design.get("vector")
    nested_vector = nested_vector if isinstance(nested_vector, dict) else {}
    candidates: dict[str, str] = {}
    for value in (
        data.get("reviewed_target_vector"),
        data.get("target_vector"),
        vector.get("name"),
        vector_design.get("vector_name"),
        nested_vector.get("name"),
    ):
        candidate = str(value or "").strip()
        if not candidate or candidate.casefold() in {"unknown", "none", "null"}:
            continue
        candidates.setdefault(candidate.casefold(), candidate)
    return candidates


def _vector_frame_review_claims_design_approval(review_input: Any) -> bool:
    """Return whether the card claims to approve completed frame/design output.

    ``vector_frame_review`` is also used for remediation cards that request
    missing vector evidence. Those cards must keep their input controls and
    must never gain a generic approval button.
    """

    if not isinstance(review_input, dict):
        return False
    data = review_input.get("data")
    data = data if isinstance(data, dict) else {}
    return bool(
        isinstance(data.get("frame_validation"), dict)
        and data.get("frame_validation")
        and isinstance(data.get("vector_design"), dict)
        and data.get("vector_design")
    )


def _todo_uses_autonomous_vector_resolution(todo: Any) -> bool:
    if not isinstance(todo, Mapping):
        return False
    context = todo.get("context")
    context = context if isinstance(context, Mapping) else {}
    # Public discovery starts as a catalog-free route, but once an exact
    # sequence-bearing candidate has been materialized it is authoritative in
    # the same way as the canonical recommender receipt.  Promote that
    # completed discovery to the recommendation authority route instead of
    # leaving the downstream frame builder with an ambiguous discovery route.
    if (
        str(
            todo.get("vector_authority_route")
            or context.get("vector_authority_route")
            or ""
        ).strip()
        == "autonomous_discovery"
        and _todo_has_exact_public_vector_candidate(todo)
    ):
        return True
    return bool(
        todo.get("autonomous_vector_resolution")
        or context.get("autonomous_vector_resolution")
        or todo.get("requires_vector_recommendation")
        or context.get("requires_vector_recommendation")
    )


def _todo_uses_autonomous_vector_discovery(todo: Any) -> bool:
    """Return whether a catalog miss transferred vector discovery to the Agent."""

    if not isinstance(todo, Mapping):
        return False
    context = todo.get("context")
    context = context if isinstance(context, Mapping) else {}
    route = str(
        todo.get("vector_authority_route")
        or context.get("vector_authority_route")
        or ""
    ).strip()
    # ``autonomous_discovery`` is an intermediate authority route.  Once the
    # public resolver has produced an exact candidate, route comparison must
    # use the canonical recommendation lane consumed by final frame review.
    if route == "autonomous_discovery" and _todo_has_exact_public_vector_candidate(todo):
        return False
    return route == "autonomous_discovery" or bool(
        todo.get("vector_discovery_required")
        or context.get("vector_discovery_required")
    )


def _todo_has_exact_public_vector_candidate(todo: Any) -> bool:
    """Return whether public vector discovery produced one exact candidate.

    Discovery results are untrusted until they carry a stable candidate id and
    sequence identity hash.  Merely setting ``vector_discovery_required``
    cannot promote the route; this guard is what makes the route transition
    fail closed for incomplete or ambiguous discovery output.
    """

    if not isinstance(todo, Mapping):
        return False
    context = todo.get("context")
    context = context if isinstance(context, Mapping) else {}
    for container in (todo, context):
        for key in (
            "exact_public_vector_candidate",
            "selected_public_vector_candidate",
            "public_vector_candidate",
        ):
            candidate = container.get(key)
            if not isinstance(candidate, Mapping):
                continue
            candidate_id = str(candidate.get("candidate_id") or "").strip()
            sequence_sha = str(
                candidate.get("sequence_sha256")
                or candidate.get("canonical_circular_sha256")
                or ""
            ).strip().lower()
            # A hash-bound record is not sufficient on its own: private
            # uploads can carry the same shape but belong to the explicit
            # artifact lane.  Only a candidate explicitly marked as coming
            # from the public resolver may promote the intermediate discovery
            # route to autonomous recommendation authority.
            source = str(candidate.get("source") or "").strip().casefold()
            if (
                source == "public"
                and candidate_id
                and re.fullmatch(r"sha256:[0-9a-f]{64}", sequence_sha)
            ):
                return True
    return False


def _todo_declares_explicit_exact_vector_artifact(todo: Any) -> bool:
    """Return whether the Todo carries the structural explicit-upload route.

    A false autonomous flag alone is not authority.  The explicit route must
    carry both the route marker and the exact artifact path established by
    deterministic preflight or a server-verified upload resume.
    """

    if not isinstance(todo, Mapping):
        return False
    context = todo.get("context")
    context = context if isinstance(context, Mapping) else {}
    route = str(
        todo.get("vector_authority_route")
        or context.get("vector_authority_route")
        or ""
    ).strip()
    entry = str(
        todo.get("vector_resolution_entry")
        or context.get("vector_resolution_entry")
        or ""
    ).strip()
    path = str(
        todo.get("exact_vector_artifact_path")
        or context.get("exact_vector_artifact_path")
        or ""
    ).strip()
    return bool(
        path
        and ".." not in PurePosixPath(path).parts
        and (
            route == "explicit_exact_artifact"
            or entry == "declared_exact_sequence_artifact"
        )
    )


def _todo_uses_explicit_exact_vector_artifact(todo: Any) -> bool:
    """Return whether the active Todo is frozen to an exact uploaded vector.

    A structurally explicit Todo that still carries autonomous markers is a
    conflict, not an implicit route transition.
    """

    return bool(
        _todo_declares_explicit_exact_vector_artifact(todo)
        and not _todo_uses_autonomous_vector_resolution(todo)
    )


def _todo_vector_authority_route(todo: Any) -> str:
    """Return the one strict vector authority route, or a closed error state."""

    if _todo_uses_autonomous_vector_discovery(todo):
        return "autonomous_discovery"
    autonomous = _todo_uses_autonomous_vector_resolution(todo)
    explicit_declared = _todo_declares_explicit_exact_vector_artifact(todo)
    if autonomous and explicit_declared:
        return "conflict"
    if autonomous:
        return "autonomous_recommendation"
    if explicit_declared:
        return "explicit_exact_artifact"
    return "legacy_or_unbound"


def _todo_uses_strict_vector_authority(todo: Any) -> bool:
    return _todo_vector_authority_route(todo) in {
        "autonomous_recommendation",
        "autonomous_discovery",
        "explicit_exact_artifact",
    }


_READY_VECTOR_RECOMMENDATION_SELECTION_MODES = {
    "auto_selected_unique_automation_ready",
    "explicit_catalog_selection",
    "explicit_requested_vector",
}


def _validated_autonomous_vector_recommendation(
    run_item: Any,
    todo: Any,
) -> dict[str, Any] | None:
    """Return one route-authoritative recommendation producer receipt.

    A planner-bound vector Todo may not yet know whether its exact vector will
    come from the installed recommender or a later user upload.  Freeze the
    autonomous route only after the canonical recommender has completed and
    its argv, handoff, and registered artifacts all agree with the
    active Todo.  The explicit-upload route is established separately from a
    server-verified upload receipt and is never inferred here.
    """

    if (
        not isinstance(run_item, Mapping)
        or str(run_item.get("name") or "") != "run_command"
        or str(run_item.get("status") or "").strip().lower() != "done"
        or run_item.get("error")
    ):
        return None
    tool_input = run_item.get("input")
    tokens = _canonical_vector_recommender_tokens(
        tool_input if isinstance(tool_input, dict) else None
    )
    if tokens is None or _tool_failure_reason(
        run_item.get("output"),
        tool_name="run_command",
    ) is not None:
        return None

    recommendations = [
        payload
        for status, payload in _status_payloads(run_item.get("output"))
        if status == "ready_for_resolution"
    ]
    if len(recommendations) != 1:
        return None
    recommendation = recommendations[0]
    selected_candidate_id = str(
        recommendation.get("selected_candidate_id") or ""
    ).strip()
    if (
        recommendation.get("status") != "ready_for_resolution"
        or recommendation.get("selection_required") is not False
        or recommendation.get("selection_mode")
        not in _READY_VECTOR_RECOMMENDATION_SELECTION_MODES
        or not selected_candidate_id
    ):
        return None

    context = (
        todo.get("context")
        if isinstance(todo, Mapping)
        and isinstance(todo.get("context"), Mapping)
        else {}
    )
    expected_host = str(
        context.get("confirmed_expression_host")
        or context.get("expression_host")
        or ""
    ).strip()
    expected_use_case = str(
        context.get("vector_use_case") or "protein_expression"
    ).strip()
    if not expected_host:
        return None

    def normalized(value: Any) -> str:
        return re.sub(r"[^a-z0-9]+", "_", str(value or "").casefold()).strip(
            "_"
        )

    recommender_hosts = _command_option_values(tokens, "--expression-host")
    recommender_use_cases = _command_option_values(tokens, "--use-case")
    if (
        len(recommender_hosts) != 1
        or normalized(recommender_hosts[0]) != normalized(expected_host)
        or len(recommender_use_cases) != 1
        or normalized(recommender_use_cases[0]) != normalized(expected_use_case)
    ):
        return None

    declared_vector = str(
        todo.get("target_vector")
        or context.get("target_vector")
        or ""
    ).strip()
    requested_vectors = _command_option_values(tokens, "--requested-vector")
    if requested_vectors != ([declared_vector] if declared_vector else []):
        return None

    handoff = recommendation.get("sequence_resolution_handoff")
    handoff = handoff if isinstance(handoff, Mapping) else {}
    resolver_arguments = handoff.get("resolver_arguments")
    resolver_arguments = (
        resolver_arguments if isinstance(resolver_arguments, Mapping) else {}
    )
    if (
        str(resolver_arguments.get("provider_catalog_record_id") or "").strip()
        != selected_candidate_id
        or not str(resolver_arguments.get("requested_vector") or "").strip()
        or not str(
            resolver_arguments.get("official_provider_catalog") or ""
        ).strip()
        or not str(
            resolver_arguments.get("expected_junction_profile_id") or ""
        ).strip()
        or any(
            not _STRICT_RUNTIME_ARTIFACT_SHA256_RE.fullmatch(
                str(resolver_arguments.get(field) or "").strip().lower()
            )
            for field in (
                "expected_provider_catalog_sha256",
                "expected_file_sha256",
                "expected_sequence_sha256",
                "expected_canonical_circular_sha256",
            )
        )
    ):
        return None

    artifacts = recommendation.get("output_artifacts")
    artifacts = artifacts if isinstance(artifacts, list) else []

    def unique_artifact(role: str) -> dict[str, Any] | None:
        matches = [
            dict(item)
            for item in artifacts
            if isinstance(item, Mapping)
            and str(item.get("role") or "").strip().lower() == role
        ]
        if len(matches) != 1:
            return None
        artifact = matches[0]
        if (
            not str(artifact.get("path") or "").strip()
            or not _STRICT_RUNTIME_ARTIFACT_SHA256_RE.fullmatch(
                str(artifact.get("sha256") or "").strip().lower()
            )
            or not _STRICT_RUNTIME_ARTIFACT_SHA256_RE.fullmatch(
                str(artifact.get("payload_sha256") or "").strip().lower()
            )
        ):
            return None
        return artifact

    recommendation_artifact = unique_artifact("vector_recommendation")
    review_artifact = unique_artifact("vector_recommendation_review_payload")
    outputs = _command_option_values(tokens, "--output")
    review_outputs = _command_option_values(tokens, "--output-review-payload")
    if (
        recommendation_artifact is None
        or review_artifact is None
        or outputs != [str(recommendation_artifact.get("path") or "")]
        or review_outputs != [str(review_artifact.get("path") or "")]
    ):
        return None
    return {
        "selected_candidate_id": selected_candidate_id,
        "recommendation_artifact": recommendation_artifact,
        "review_artifact": review_artifact,
    }


def _freeze_autonomous_vector_authority_route(
    state: AgentState,
) -> dict[str, Any]:
    """Persist the active Todo's route from its newest trusted vector outcome."""

    active_todo = _current_todo(state)
    active_route = _todo_vector_authority_route(active_todo)
    if not _is_vector_input_phase(active_todo) or active_route not in {
        "legacy_or_unbound",
        "autonomous_recommendation",
        "autonomous_discovery",
    } or "vector-recommendation" not in _todo_assigned_skills(active_todo):
        return {}
    current_todo_id = str(state.get("current_todo") or "").strip()
    if not current_todo_id:
        return {}

    latest_recommender: Mapping[str, Any] | None = None
    latest_recommender_status = ""
    for step in reversed(list(state.get("steps") or [])):
        if str(step.get("todo_id") or "").strip() != current_todo_id:
            continue
        for run_item in reversed(list(step.get("tool_runs") or [])):
            if str(run_item.get("name") or "") != "run_command":
                continue
            tool_input = run_item.get("input")
            if _canonical_vector_recommender_tokens(
                tool_input if isinstance(tool_input, dict) else None
            ) is not None:
                latest_recommender = run_item
                payload = next(
                    (
                        candidate
                        for candidate_status, candidate in _status_payloads(
                            run_item.get("output")
                        )
                        if candidate_status == "no_compatible_vector"
                    ),
                    {},
                )
                latest_recommender_status = str(
                    payload.get("status") or ""
                ).strip().lower()
                break
        if latest_recommender is not None:
            break
    if latest_recommender is None:
        return {}
    discovery_required = latest_recommender_status == "no_compatible_vector"
    if not discovery_required and _validated_autonomous_vector_recommendation(
        latest_recommender, active_todo
    ) is None:
        return {}

    todos = copy.deepcopy(list(state.get("todos") or []))
    matches = [
        todo
        for todo in todos
        if isinstance(todo, dict)
        and str(todo.get("id") or "").strip() == current_todo_id
    ]
    if len(matches) != 1:
        return {}
    todo = matches[0]
    # Recheck the copied object immediately before mutation so an explicit or
    # conflicting route can never be overwritten by this autonomous receipt.
    if _todo_vector_authority_route(todo) not in {
        "legacy_or_unbound",
        "autonomous_recommendation",
        "autonomous_discovery",
    }:
        return {}
    context = (
        dict(todo.get("context"))
        if isinstance(todo.get("context"), Mapping)
        else {}
    )
    # A catalog miss without a requested vector is a user-owned source
    # boundary.  Preserve that ownership on the Todo before the checkpoint is
    # written; otherwise the resume-time autonomous-recovery canonicalizer can
    # reinterpret the exact-source card as an Agent retry and eventually hide
    # it behind ``canonical_progression_route_ambiguous``.
    user_source_boundary = bool(
        discovery_required
        and _vector_catalog_miss_requires_user_input(state, latest_recommender)
    )
    route_fields = {
        "requires_vector_recommendation": True,
        "autonomous_vector_resolution": True,
        "vector_discovery_required": discovery_required,
        "vector_source_user_boundary_required": user_source_boundary,
        "vector_authority_route": (
            "autonomous_discovery" if discovery_required else "autonomous_recommendation"
        ),
        "vector_resolution_entry": (
            "canonical_vector_discovery" if discovery_required else "canonical_vector_recommendation"
        ),
    }
    if all(todo.get(key) == value for key, value in route_fields.items()) and all(
        context.get(key) == value for key, value in route_fields.items()
    ):
        return {}
    todo.update(route_fields)
    context.update(route_fields)
    todo["context"] = context
    return {"todos": todos}


def _vector_review_role_bindings(
    data: Mapping[str, Any],
    role: str,
) -> list[Mapping[str, Any]]:
    raw = data.get("artifact_bindings")
    items = (
        list(raw.values())
        if isinstance(raw, Mapping)
        else list(raw)
        if isinstance(raw, list)
        else []
    )
    return [
        item
        for item in items
        if isinstance(item, Mapping)
        and str(item.get("role") or "").strip().lower() == role
    ]


def _runtime_artifact_identity(value: Any) -> tuple[str, str, str]:
    value = value if isinstance(value, Mapping) else {}
    return (
        str(value.get("path") or "").strip(),
        str(value.get("sha256") or "").strip().lower(),
        str(value.get("payload_sha256") or "").strip().lower(),
    )


def _strict_vector_json_artifact_binding(
    value: Any,
    *,
    role: str,
    schema_version: str,
) -> Mapping[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    path, file_sha, payload_sha = _runtime_artifact_identity(value)
    if (
        value.get("role") != role
        or value.get("schema_version") != schema_version
        or not path
        or ".." in PurePosixPath(path).parts
        or not _STRICT_RUNTIME_ARTIFACT_SHA256_RE.fullmatch(file_sha)
        or not _STRICT_RUNTIME_ARTIFACT_SHA256_RE.fullmatch(payload_sha)
    ):
        return None
    return value


def _todo_reviewed_vector_configuration(
    todo: Any,
) -> tuple[Mapping[str, Any] | None, str | None]:
    if not isinstance(todo, Mapping):
        return None, "explicit_junction_reviewed_configuration_missing"
    context = todo.get("context")
    context = context if isinstance(context, Mapping) else {}
    top_level = todo.get("reviewed_vector_configuration")
    nested = context.get("reviewed_vector_configuration")
    if isinstance(top_level, Mapping) and isinstance(nested, Mapping) and dict(
        top_level
    ) != dict(nested):
        return None, "explicit_junction_reviewed_configuration_conflict"
    selected = top_level if isinstance(top_level, Mapping) else nested
    if not isinstance(selected, Mapping) or not selected:
        return None, "explicit_junction_reviewed_configuration_missing"
    return selected, None


def _explicit_junction_proposal_contract_error(
    *,
    data: Mapping[str, Any],
    todo: Any,
    proposal: Mapping[str, Any],
    selected_record: Mapping[str, Any],
    resolved_artifact: Mapping[str, Any],
    expected_host: str,
    expected_use_case: str,
) -> str | None:
    """Bind one explicit proposal to its structured review and receipt."""

    embedded = _strict_vector_json_artifact_binding(
        proposal.get("explicit_junction_decision"),
        role="vector_junction_decision",
        schema_version="vector_junction_decision.v1",
    )
    bindings = _vector_review_role_bindings(data, "vector_junction_decision")
    if embedded is None or len(bindings) != 1:
        return "explicit_junction_decision_binding_missing_or_ambiguous"
    reviewed = _strict_vector_json_artifact_binding(
        bindings[0],
        role="vector_junction_decision",
        schema_version="vector_junction_decision.v1",
    )
    if reviewed is None or _runtime_artifact_identity(
        reviewed
    ) != _runtime_artifact_identity(embedded):
        return "explicit_junction_decision_binding_conflict"

    configuration, configuration_error = _todo_reviewed_vector_configuration(todo)
    if configuration_error is not None or configuration is None:
        return configuration_error
    mode = str(configuration.get("junction_mode") or "").strip()
    required_configuration = {
        "junction_mode",
        "n_terminal_tag",
        "c_terminal_tag",
        "bases_before_insert",
        "expect_insert_start",
        "expect_insert_stop",
        "selection_marker",
        "plate_antibiotic",
        "plate_antibiotic_concentration_ug_ml",
        "selection_confirmation_basis",
        "selection_evidence_reference",
    }
    required_configuration.update(
        {"site_5", "site_3"}
        if mode == "restriction_sites"
        else {"junction_start", "junction_end"}
        if mode == "coordinates"
        else set()
    )
    if mode not in {"restriction_sites", "coordinates"} or any(
        key not in configuration for key in required_configuration
    ):
        return "explicit_junction_reviewed_configuration_incomplete"

    proposal_vector = proposal.get("resolved_vector")
    proposal_vector = (
        proposal_vector if isinstance(proposal_vector, Mapping) else {}
    )
    resolved_pairs = (
        (proposal_vector.get("path"), resolved_artifact.get("path")),
        (proposal_vector.get("sha256"), resolved_artifact.get("sha256")),
        (
            proposal_vector.get("payload_sha256"),
            resolved_artifact.get("payload_sha256"),
        ),
        (proposal_vector.get("candidate_id"), selected_record.get("candidate_id")),
        (proposal_vector.get("name"), selected_record.get("name")),
        (proposal_vector.get("length_bp"), selected_record.get("length_bp")),
        (proposal_vector.get("topology"), selected_record.get("topology")),
        (
            proposal_vector.get("source_sequence_sha256"),
            selected_record.get("sequence_sha256"),
        ),
        (
            proposal_vector.get("canonical_circular_sha256"),
            selected_record.get("canonical_circular_sha256"),
        ),
    )
    if any(not actual or actual != expected for actual, expected in resolved_pairs):
        return "explicit_junction_decision_resolved_vector_conflict"

    applicability = proposal.get("applicability")
    applicability = applicability if isinstance(applicability, Mapping) else {}
    if (
        applicability.get("expression_hosts") != [expected_host]
        or applicability.get("use_cases") != [expected_use_case]
    ):
        return "explicit_junction_decision_context_conflict"

    frame = proposal.get("frame_assumptions")
    frame = frame if isinstance(frame, Mapping) else {}
    frame_pairs = (
        (frame.get("n_terminal_tag"), configuration.get("n_terminal_tag")),
        (frame.get("c_terminal_tag"), configuration.get("c_terminal_tag")),
        (
            frame.get("bases_before_insert"),
            configuration.get("bases_before_insert"),
        ),
        (
            frame.get("expect_insert_start"),
            configuration.get("expect_insert_start"),
        ),
        (
            frame.get("expect_insert_stop"),
            configuration.get("expect_insert_stop"),
        ),
    )
    if (
        any(actual != expected for actual, expected in frame_pairs)
        or frame.get("frame_offset_bp") != 0
        or any(
            not isinstance(configuration.get(key), bool)
            for key in (
                "n_terminal_tag",
                "c_terminal_tag",
                "expect_insert_start",
                "expect_insert_stop",
            )
        )
        or isinstance(configuration.get("bases_before_insert"), bool)
        or not isinstance(configuration.get("bases_before_insert"), int)
        or int(configuration.get("bases_before_insert")) < 0
        or int(configuration.get("bases_before_insert")) % 3
    ):
        return "explicit_junction_decision_frame_conflict"

    selection = proposal.get("selection")
    selection = selection if isinstance(selection, Mapping) else {}
    selection_basis = configuration.get("selection_confirmation_basis")
    selection_pairs = (
        (selection.get("marker_gene"), configuration.get("selection_marker")),
        (selection.get("antibiotic"), configuration.get("plate_antibiotic")),
        (
            selection.get("working_plate_concentration_ug_ml"),
            configuration.get("plate_antibiotic_concentration_ug_ml"),
        ),
        (selection.get("confirmation_basis"), selection_basis),
        (selection.get("working_concentration_basis"), selection_basis),
        (
            selection.get("evidence_reference"),
            configuration.get("selection_evidence_reference"),
        ),
    )
    concentration = configuration.get("plate_antibiotic_concentration_ug_ml")
    if (
        any(actual != expected for actual, expected in selection_pairs)
        or selection_basis
        not in {"vector_map", "resolved_vector_record", "user_confirmed"}
        or isinstance(concentration, bool)
        or not isinstance(concentration, (int, float))
        or concentration <= 0
    ):
        return "explicit_junction_decision_selection_conflict"

    junction = proposal.get("junction")
    junction = junction if isinstance(junction, Mapping) else {}
    if (
        junction.get("definition_mode") != mode
        or junction.get("arm_length_bp") != 20
        or junction.get("primer_length_bp") != 24
    ):
        return "explicit_junction_decision_junction_conflict"
    if mode == "coordinates":
        if (
            junction.get("interval_start_0_based")
            != configuration.get("junction_start")
            or junction.get("interval_end_0_based")
            != configuration.get("junction_end")
        ):
            return "explicit_junction_decision_junction_conflict"
    else:
        if (
            junction.get("site_5") != configuration.get("site_5")
            or junction.get("site_3") != configuration.get("site_3")
        ):
            return "explicit_junction_decision_junction_conflict"
        for config_key, proposal_key in (
            ("site_5_position", "site_5_position_0_based"),
            ("site_3_position", "site_3_position_0_based"),
        ):
            if config_key in configuration and (
                junction.get(proposal_key) != configuration.get(config_key)
            ):
                return "explicit_junction_decision_junction_conflict"

    immutable_configuration = {
        "resolved_vector": dict(proposal_vector),
        "context": {
            "expression_host": expected_host,
            "use_case": expected_use_case,
        },
        "junction": proposal.get("junction"),
        "frame_assumptions": proposal.get("frame_assumptions"),
        "selection": proposal.get("selection"),
    }
    configuration_sha = _semantic_review_payload_sha256(immutable_configuration)
    expected_id = "explicit_config_" + configuration_sha.split(":", 1)[1][:16]
    if proposal.get("profile_id") != expected_id:
        return "explicit_junction_decision_configuration_hash_conflict"
    evidence_items = proposal.get("evidence")
    evidence_items = evidence_items if isinstance(evidence_items, list) else []
    if not any(
        isinstance(item, Mapping)
        and item.get("source") == "structured_vector_configuration_review"
        and item.get("decision_artifact_sha256") == embedded.get("sha256")
        for item in evidence_items
    ):
        return "explicit_junction_decision_evidence_conflict"
    return None


def _autonomous_vector_frame_review_contract_error(
    review_input: Any,
    todo: Any,
) -> str | None:
    """Validate the catalog-to-design chain on a no-upload final review."""

    if not _todo_uses_autonomous_vector_resolution(todo):
        return None
    if not isinstance(review_input, dict):
        return "autonomous_vector_review_payload_missing"
    data = review_input.get("data")
    if not isinstance(data, dict):
        return "autonomous_vector_review_data_missing"
    recommendation = data.get("vector_recommendation")
    resolved = data.get("source_vector_evidence")
    proposal = data.get("vector_junction_proposal")
    frame = data.get("frame_validation")
    design = data.get("vector_design")
    bindings = data.get("artifact_bindings")
    if not all(
        isinstance(value, dict)
        for value in (recommendation, resolved, proposal, frame, design)
    ):
        return "autonomous_vector_machine_outputs_missing"
    if not isinstance(bindings, (dict, list)) or not bindings:
        return "autonomous_vector_artifact_bindings_missing"

    binding_values = (
        list(bindings.values()) if isinstance(bindings, dict) else list(bindings)
    )
    frame_artifact_sha = str(
        (
            frame.get("artifact")
            if isinstance(frame.get("artifact"), dict)
            else {}
        ).get("sha256")
        or next(
            (
                item.get("sha256")
                for item in binding_values
                if isinstance(item, dict)
                and str(item.get("role") or "").strip().lower()
                == "insert_frame_validation"
            ),
            "",
        )
    ).strip()
    todo_context = (
        todo.get("context")
        if isinstance(todo, Mapping) and isinstance(todo.get("context"), Mapping)
        else {}
    )
    expected_host = str(
        todo_context.get("confirmed_expression_host")
        or todo_context.get("expression_host")
        or ""
    ).strip()
    expected_use_case = str(
        todo_context.get("vector_use_case") or "protein_expression"
    ).strip()
    query = recommendation.get("query")
    if (
        not expected_host
        or not isinstance(query, dict)
        or str(query.get("expression_host") or "").strip() != expected_host
        or str(query.get("use_case") or "").strip() != expected_use_case
    ):
        return "autonomous_vector_host_or_use_case_conflict"
    if (
        recommendation.get("schema_version") != "vector_recommendation.v1"
        or recommendation.get("status") != "ready_for_resolution"
        or recommendation.get("selection_mode")
        not in _READY_VECTOR_RECOMMENDATION_SELECTION_MODES
        or recommendation.get("selection_required") is not False
    ):
        return "autonomous_vector_recommendation_not_ready"
    selected_candidate = recommendation.get("selected_candidate")
    handoff = recommendation.get("sequence_resolution_handoff")
    if not isinstance(selected_candidate, dict) or not isinstance(handoff, dict):
        return "autonomous_vector_recommendation_handoff_missing"
    selected_candidate_id = str(
        recommendation.get("selected_candidate_id") or ""
    ).strip()
    if (
        not selected_candidate_id
        or selected_candidate.get("candidate_id") != selected_candidate_id
        or selected_candidate.get("automation_ready") is not True
        or handoff.get("provider_catalog_record_id") != selected_candidate_id
    ):
        return "autonomous_vector_recommendation_selection_conflict"
    selection_mode = str(recommendation.get("selection_mode") or "")
    decision_owner = str(recommendation.get("decision_owner") or "")
    if selection_mode == "auto_selected_unique_automation_ready":
        if (
            decision_owner != "agent"
            or recommendation.get("auto_selection_eligible") is not True
            or selected_candidate.get("auto_selection_eligible") is not True
            or query.get("requested_vector") not in (None, "")
        ):
            return "autonomous_vector_recommendation_selection_semantics_invalid"
    else:
        if (
            decision_owner != "user"
            or recommendation.get("auto_selection_eligible") is not False
            or selected_candidate.get("auto_selection_eligible") is not False
        ):
            return "autonomous_vector_recommendation_selection_semantics_invalid"
        if selection_mode == "explicit_requested_vector":
            requested_name = " ".join(
                str(query.get("requested_vector") or "").strip().casefold().split()
            )
            supported_names = {
                " ".join(str(value or "").strip().casefold().split())
                for value in (
                    selected_candidate.get("name"),
                    *(selected_candidate.get("aliases") or []),
                )
                if str(value or "").strip()
            }
            if not requested_name or requested_name not in supported_names:
                return "autonomous_vector_recommendation_requested_vector_conflict"
    catalog = recommendation.get("catalog")
    resolver_arguments = handoff.get("resolver_arguments")
    if not isinstance(catalog, dict) or not isinstance(resolver_arguments, dict):
        return "autonomous_vector_recommendation_handoff_missing"
    frozen_handoff_pairs = (
        (handoff.get("official_provider_catalog"), catalog.get("path")),
        (
            handoff.get("expected_provider_catalog_sha256"),
            catalog.get("sha256"),
        ),
        (
            resolver_arguments.get("official_provider_catalog"),
            handoff.get("official_provider_catalog"),
        ),
        (
            resolver_arguments.get("provider_catalog_record_id"),
            selected_candidate_id,
        ),
        (
            resolver_arguments.get("expected_provider_catalog_sha256"),
            handoff.get("expected_provider_catalog_sha256"),
        ),
        (
            resolver_arguments.get("expected_file_sha256"),
            handoff.get("expected_file_sha256"),
        ),
        (
            resolver_arguments.get("expected_sequence_sha256"),
            handoff.get("expected_sequence_sha256"),
        ),
        (
            resolver_arguments.get("expected_canonical_circular_sha256"),
            handoff.get("expected_canonical_circular_sha256"),
        ),
        (
            resolver_arguments.get("expected_junction_profile_id"),
            handoff.get("junction_profile_id"),
        ),
        (
            resolver_arguments.get("requested_vector"),
            handoff.get("requested_vector"),
        ),
    )
    if any(not actual or actual != expected for actual, expected in frozen_handoff_pairs):
        return "autonomous_vector_recommendation_handoff_conflict"

    selected_record = resolved.get("selected_record")
    if (
        resolved.get("schema_version") != "resolved_vector.v1"
        or resolved.get("status") != "success"
        or resolved.get("resolution_state") != "resolved"
        or not isinstance(selected_record, dict)
    ):
        return "autonomous_vector_source_evidence_not_ready"
    provenance = selected_record.get("provenance")
    provenance = provenance if isinstance(provenance, dict) else {}
    resolved_request = resolved.get("requested_vector")
    if not isinstance(resolved_request, dict):
        return "autonomous_vector_source_request_binding_missing"
    resolved_binding_pairs = (
        (resolved_request.get("name"), handoff.get("requested_vector")),
        (
            resolved_request.get("provider_catalog_record_id"),
            selected_candidate_id,
        ),
        (
            resolved_request.get("expected_provider_catalog_sha256"),
            handoff.get("expected_provider_catalog_sha256"),
        ),
        (
            resolved_request.get("expected_file_sha256"),
            handoff.get("expected_file_sha256"),
        ),
        (
            resolved_request.get("expected_sequence_sha256"),
            handoff.get("expected_sequence_sha256"),
        ),
        (
            resolved_request.get("expected_canonical_circular_sha256"),
            handoff.get("expected_canonical_circular_sha256"),
        ),
        (
            resolved_request.get("expected_junction_profile_id"),
            handoff.get("junction_profile_id"),
        ),
        (
            provenance.get("provider_binding_catalog_record_id"),
            selected_candidate_id,
        ),
        (
            provenance.get("provider_binding_catalog_path"),
            handoff.get("official_provider_catalog"),
        ),
        (
            provenance.get("provider_binding_catalog_sha256"),
            handoff.get("expected_provider_catalog_sha256"),
        ),
        (
            provenance.get("provider_binding_expected_file_sha256"),
            handoff.get("expected_file_sha256"),
        ),
    )
    if any(actual != expected for actual, expected in resolved_binding_pairs):
        return "autonomous_vector_provider_handoff_conflict"
    provider_sequence_binding_valid = bool(
        selected_record.get("sequence_sha256")
        == handoff.get("expected_sequence_sha256")
        or (
            selected_record.get("canonical_circular_sha256")
            == handoff.get("expected_canonical_circular_sha256")
            and provenance.get("provider_binding_verified") is True
            and provenance.get("provider_binding_match_mode")
            == "canonical_circular_sha256"
            and provenance.get("provider_binding_expected_sequence_sha256")
            == handoff.get("expected_sequence_sha256")
            and provenance.get(
                "provider_binding_expected_canonical_circular_sha256"
            )
            == handoff.get("expected_canonical_circular_sha256")
        )
    )
    if (
        provenance.get("catalog_record_id") != selected_candidate_id
        or provenance.get("junction_profile_id")
        != handoff.get("junction_profile_id")
        or not provider_sequence_binding_valid
        or selected_record.get("canonical_circular_sha256")
        != handoff.get("expected_canonical_circular_sha256")
    ):
        return "autonomous_vector_provider_binding_conflict"

    proposal_vector = proposal.get("resolved_vector")
    proposal_frame = proposal.get("frame_assumptions")
    proposal_applicability = proposal.get("applicability")
    if (
        str(
            proposal.get("proposal_source")
            or "versioned_junction_profile"
        )
        != "versioned_junction_profile"
        or proposal.get("explicit_junction_decision") is not None
        or data.get("vector_junction_decision") is not None
        or _vector_review_role_bindings(data, "vector_junction_decision")
    ):
        return "autonomous_vector_junction_decision_authority_conflict"
    if (
        proposal.get("schema_version") != "vector_junction_proposal.v1"
        or proposal.get("status") != "success"
        or proposal.get("profile_id") != handoff.get("junction_profile_id")
        or not isinstance(proposal_vector, dict)
        or proposal_vector.get("source_sequence_sha256")
        != selected_record.get("sequence_sha256")
        or not isinstance(proposal_frame, dict)
        or proposal_frame.get("frame_offset_bp") != 0
        or not isinstance(proposal_applicability, dict)
        or expected_host
        not in (proposal_applicability.get("expression_hosts") or [])
        or expected_use_case not in (proposal_applicability.get("use_cases") or [])
    ):
        return "autonomous_vector_junction_binding_conflict"
    frame_proposal = frame.get("junction_proposal")
    if (
        frame.get("schema_version") != "insert_frame_validation.v2"
        or frame.get("status") not in {"pass", "warn"}
        or frame.get("errors")
        or not isinstance(frame_proposal, dict)
        or frame_proposal.get("profile_id") != proposal.get("profile_id")
    ):
        return "autonomous_vector_frame_validation_not_ready"
    design_proposal = design.get("junction_proposal")
    design_frame = design.get("frame_validation")
    design_vector = design.get("vector")
    design_provenance = (
        design_vector.get("provenance")
        if isinstance(design_vector, dict)
        and isinstance(design_vector.get("provenance"), dict)
        else {}
    )
    proposal_representation = proposal.get("representation")
    proposal_representation = (
        proposal_representation
        if isinstance(proposal_representation, dict)
        else {}
    )
    if (
        design.get("schema_version") != "vector_assembly_design.v4"
        or design.get("status") != "success"
        or not isinstance(design_proposal, dict)
        or design_proposal.get("profile_id") != proposal.get("profile_id")
        or not isinstance(design_frame, dict)
        or not frame_artifact_sha
        or design_frame.get("sha256") != frame_artifact_sha
        or not isinstance(design_vector, dict)
        or design_vector.get("name") != selected_record.get("name")
        or design_vector.get("length_bp") != selected_record.get("length_bp")
        or str(design_vector.get("topology") or "").strip().casefold()
        != str(selected_record.get("topology") or "").strip().casefold()
        or design_vector.get("resolved_candidate_id")
        != selected_record.get("candidate_id")
        or design_provenance.get("source_type")
        != "resolved_vector_artifact"
        or design_provenance.get("source_sequence_sha256")
        != selected_record.get("sequence_sha256")
        or design_vector.get("canonical_circular_sha256")
        != selected_record.get("canonical_circular_sha256")
        or design_vector.get("sequence_sha256")
        != proposal_representation.get("oriented_sequence_sha256")
        or design_vector.get("representation_transform")
        != proposal_representation.get("transform")
        or design_vector.get("representation_rotation_offset_bp", 0)
        != proposal_representation.get("rotation_offset_bp", 0)
    ):
        return "autonomous_vector_design_binding_conflict"
    return None


def _explicit_vector_frame_review_contract_error(
    review_input: Any,
    todo: Any,
) -> str | None:
    """Validate the upload-to-design chain on an explicit-vector final card."""

    if not _todo_uses_explicit_exact_vector_artifact(todo):
        return None
    if not isinstance(review_input, Mapping):
        return "explicit_vector_review_payload_missing"
    data = review_input.get("data")
    if not isinstance(data, Mapping):
        return "explicit_vector_review_data_missing"
    if isinstance(data.get("vector_recommendation"), Mapping):
        return "explicit_vector_authority_conflict"

    decision = data.get("vector_source_decision")
    resolved = data.get("source_vector_evidence")
    proposal = data.get("vector_junction_proposal")
    frame = data.get("frame_validation")
    design = data.get("vector_design")
    if not all(
        isinstance(value, Mapping)
        for value in (decision, resolved, proposal, frame, design)
    ):
        return "explicit_vector_machine_outputs_missing"
    if data.get("schema_version") != "vector_frame_review_payload.v1":
        return "explicit_vector_review_schema_invalid"

    context = (
        todo.get("context")
        if isinstance(todo, Mapping) and isinstance(todo.get("context"), Mapping)
        else {}
    )
    expected_path = str(
        todo.get("exact_vector_artifact_path")
        or context.get("exact_vector_artifact_path")
        or ""
    ).strip()
    expected_sha = str(
        todo.get("exact_vector_artifact_sha256")
        or context.get("exact_vector_artifact_sha256")
        or ""
    ).strip().lower()
    expected_host = str(
        context.get("confirmed_expression_host")
        or context.get("expression_host")
        or ""
    ).strip()
    expected_use_case = str(
        context.get("vector_use_case") or "protein_expression"
    ).strip()
    query = decision.get("query")
    query = query if isinstance(query, Mapping) else {}
    declared = decision.get("declared_artifact")
    declared = declared if isinstance(declared, Mapping) else {}
    declared_path = str(declared.get("path") or "").strip()
    declared_sha = str(declared.get("sha256") or "").strip().lower()
    if (
        decision.get("schema_version") != "vector_source_decision.v1"
        or decision.get("status") != "ready_for_design"
        or decision.get("source_route") != "explicit_exact_artifact"
        or decision.get("recommendation_used") is not False
        or decision.get("selection_required") is not False
        or decision.get("decision_owner") != "user"
        or declared.get("source_kind") != "user_upload"
        or not expected_path
        or declared_path != expected_path
        or not _STRICT_RUNTIME_ARTIFACT_SHA256_RE.fullmatch(declared_sha)
        or (expected_sha and declared_sha != expected_sha)
        or not expected_host
        or str(query.get("expression_host") or "").strip() != expected_host
        or str(query.get("use_case") or "").strip() != expected_use_case
    ):
        return "explicit_vector_source_decision_not_bound_to_todo"

    selected_record = resolved.get("selected_record")
    selected_record = (
        selected_record if isinstance(selected_record, Mapping) else {}
    )
    selected_source = decision.get("selected_source")
    selected_source = (
        selected_source if isinstance(selected_source, Mapping) else {}
    )
    provenance = selected_record.get("provenance")
    provenance = provenance if isinstance(provenance, Mapping) else {}
    selection = selected_record.get("selection")
    selection = selection if isinstance(selection, Mapping) else {}
    if (
        resolved.get("schema_version") != "resolved_vector.v1"
        or resolved.get("status") != "success"
        or resolved.get("resolution_state") != "resolved"
        or selected_record.get("topology") != "circular"
        or selected_record.get("full_record") is not True
        or selected_record.get("partial") is not False
        or selection.get("explicit") is not True
        or selection.get("method") != "explicit_vector_file"
        or provenance.get("provider") != "uploaded_file"
        or selected_record.get("source_path") != declared_path
        or selected_record.get("source_file_sha256") != declared_sha
    ):
        return "explicit_vector_source_evidence_not_ready"

    selected_pairs = (
        ("candidate_id", selected_record.get("candidate_id")),
        ("id", selected_record.get("id")),
        ("name", selected_record.get("name")),
        ("accession", selected_record.get("accession")),
        ("length_bp", selected_record.get("length_bp")),
        ("topology", "circular"),
        ("source_format", selected_record.get("source_format")),
        ("source_path", declared_path),
        ("source_file_sha256", declared_sha),
        ("sequence_sha256", selected_record.get("sequence_sha256")),
        (
            "canonical_circular_sha256",
            selected_record.get("canonical_circular_sha256"),
        ),
        ("full_record", True),
        ("partial", False),
        ("selection_method", "explicit_vector_file"),
        ("provenance_provider", "uploaded_file"),
        ("provider_record_id", provenance.get("provider_record_id")),
    )
    if any(selected_source.get(key) != expected for key, expected in selected_pairs):
        return "explicit_vector_selected_source_conflict"

    label = decision.get("label_binding")
    label = label if isinstance(label, Mapping) else {}
    requested_vector = str(query.get("requested_vector") or "").strip() or None
    if (
        label.get("declared_label") != requested_vector
        or label.get("resolved_name") != selected_record.get("name")
        or label.get("match_basis") != "explicit_uploaded_sequence_artifact"
    ):
        return "explicit_vector_label_binding_conflict"

    decision_resolved = decision.get("resolved_vector_binding")
    decision_resolved = (
        decision_resolved if isinstance(decision_resolved, Mapping) else {}
    )
    resolved_artifact = resolved.get("artifact")
    resolved_artifact = (
        resolved_artifact if isinstance(resolved_artifact, Mapping) else {}
    )
    if (
        decision_resolved.get("schema_version") != "resolved_vector.v1"
        or any(
            decision_resolved.get(key) != resolved_artifact.get(key)
            for key in ("path", "sha256", "payload_sha256")
        )
    ):
        return "explicit_vector_resolved_binding_conflict"

    proposal_vector = proposal.get("resolved_vector")
    proposal_vector = (
        proposal_vector if isinstance(proposal_vector, Mapping) else {}
    )
    proposal_frame = proposal.get("frame_assumptions")
    proposal_frame = proposal_frame if isinstance(proposal_frame, Mapping) else {}
    proposal_applicability = proposal.get("applicability")
    proposal_applicability = (
        proposal_applicability
        if isinstance(proposal_applicability, Mapping)
        else {}
    )
    proposal_source = str(
        proposal.get("proposal_source") or "versioned_junction_profile"
    ).strip()
    profile_id = str(proposal.get("profile_id") or "").strip()
    if (
        proposal.get("schema_version") != "vector_junction_proposal.v1"
        or proposal.get("status") != "success"
        or proposal_source
        not in {
            "versioned_junction_profile",
            "explicit_reviewed_configuration",
        }
        or not profile_id
        or proposal_vector.get("source_sequence_sha256")
        != selected_record.get("sequence_sha256")
        or proposal_frame.get("frame_offset_bp") != 0
        or expected_host not in (proposal_applicability.get("expression_hosts") or [])
        or expected_use_case not in (proposal_applicability.get("use_cases") or [])
    ):
        return "explicit_vector_junction_binding_conflict"
    decision_bindings = _vector_review_role_bindings(
        data,
        "vector_junction_decision",
    )
    if proposal_source == "versioned_junction_profile":
        if (
            proposal.get("explicit_junction_decision") is not None
            or data.get("vector_junction_decision") is not None
            or decision_bindings
        ):
            return "explicit_vector_profile_junction_decision_authority_conflict"
    else:
        if data.get("vector_junction_decision") is not None:
            return "explicit_junction_decision_binding_ambiguous"
        explicit_junction_error = _explicit_junction_proposal_contract_error(
            data=data,
            todo=todo,
            proposal=proposal,
            selected_record=selected_record,
            resolved_artifact=resolved_artifact,
            expected_host=expected_host,
            expected_use_case=expected_use_case,
        )
        if explicit_junction_error is not None:
            return explicit_junction_error

    frame_proposal = frame.get("junction_proposal")
    frame_proposal = frame_proposal if isinstance(frame_proposal, Mapping) else {}
    if (
        frame.get("schema_version") != "insert_frame_validation.v2"
        or frame.get("status") not in {"pass", "warn"}
        or frame.get("errors")
        or frame_proposal.get("profile_id") != profile_id
    ):
        return "explicit_vector_frame_validation_not_ready"

    frame_artifact = frame.get("artifact")
    frame_artifact = frame_artifact if isinstance(frame_artifact, Mapping) else {}
    design_proposal = design.get("junction_proposal")
    design_proposal = design_proposal if isinstance(design_proposal, Mapping) else {}
    design_frame = design.get("frame_validation")
    design_frame = design_frame if isinstance(design_frame, Mapping) else {}
    design_vector = design.get("vector")
    design_vector = design_vector if isinstance(design_vector, Mapping) else {}
    design_provenance = design_vector.get("provenance")
    design_provenance = (
        design_provenance if isinstance(design_provenance, Mapping) else {}
    )
    representation = proposal.get("representation")
    representation = representation if isinstance(representation, Mapping) else {}
    if (
        design.get("schema_version") != "vector_assembly_design.v4"
        or design.get("status") != "success"
        or design_proposal.get("profile_id") != profile_id
        or design_frame.get("sha256") != frame_artifact.get("sha256")
        or design_vector.get("name") != selected_record.get("name")
        or design_vector.get("length_bp") != selected_record.get("length_bp")
        or design_vector.get("topology") != "circular"
        or design_vector.get("resolved_candidate_id")
        != selected_record.get("candidate_id")
        or design_provenance.get("source_type")
        != "resolved_vector_artifact"
        or design_provenance.get("source_sequence_sha256")
        != selected_record.get("sequence_sha256")
        or design_vector.get("canonical_circular_sha256")
        != selected_record.get("canonical_circular_sha256")
        or design_vector.get("sequence_sha256")
        != representation.get("oriented_sequence_sha256")
        or design_vector.get("representation_transform")
        != representation.get("transform")
        or design_vector.get("representation_rotation_offset_bp", 0)
        != representation.get("rotation_offset_bp", 0)
    ):
        return "explicit_vector_design_binding_conflict"
    return None


def _vector_frame_review_contract_error(
    review_input: Any,
    todo: Any,
) -> str | None:
    """Dispatch final-card validation to the authority frozen on the Todo."""

    if _vector_frame_review_claims_design_approval(review_input):
        materialized, contract_error = _materialize_declared_skill_interaction(
            review_input,
            expected_kind="review",
            required_fields=[],
            allowed_skills=_todo_assigned_skills(todo) or None,
        )
        if materialized is None:
            return (
                "vector_frame_review_interaction_contract_invalid:"
                + (contract_error or "missing_skill_interaction_declaration")
            )
        if (
            str(review_input.get("review_type") or "")
            != materialized["review_type"]
            or review_input.get("summary") != materialized["summary"]
            or review_input.get("reasoning") != materialized["reasoning"]
            or _normalize_scalar_review_options(review_input.get("options"))
            != _normalize_scalar_review_options(materialized["options"])
        ):
            return "vector_frame_review_interaction_contract_copy_conflict"

    route = _todo_vector_authority_route(todo)
    if route == "autonomous_recommendation":
        return _autonomous_vector_frame_review_contract_error(review_input, todo)
    if route == "explicit_exact_artifact":
        return _explicit_vector_frame_review_contract_error(review_input, todo)
    if route == "conflict":
        return "vector_authority_route_conflict"
    return None


def _todo_review_scope(todo: Any) -> tuple[str, str, str]:
    """Return the workflow instance and effective biological target."""

    if not isinstance(todo, Mapping):
        return "", "", ""
    context = todo.get("context")
    context = context if isinstance(context, Mapping) else {}
    workflow = str(todo.get("workflow") or context.get("workflow") or "").strip()
    workflow_instance = str(
        todo.get("workflow_instance_id")
        or context.get("workflow_instance_id")
        or ""
    ).strip()
    target = ""
    for value in (
        todo.get("requested_variant"),
        context.get("requested_variant"),
        todo.get("target_variant"),
        context.get("target_variant"),
        todo.get("requested_target"),
        context.get("requested_target"),
        todo.get("target"),
        context.get("target"),
        todo.get("target_gene"),
        context.get("target_gene"),
    ):
        if str(value or "").strip():
            target = str(value).strip().casefold()
            break
    if not target:
        for source in (todo.get("targets"), context.get("targets")):
            if not isinstance(source, list):
                continue
            target = next(
                (
                    str(value).strip().casefold()
                    for value in source
                    if str(value or "").strip()
                ),
                "",
            )
            if target:
                break
    return workflow, workflow_instance, target


def _autonomous_vector_approved_optimization_error(
    state: Any,
    review_input: Any,
    todo: Any,
) -> str | None:
    """Bind a strict vector insert to the latest approved optimization boundary.

    The optimized FASTA is user-approved only after an ``optimization_review``
    closes its exact codon Todo.  A same-named workspace file, an older
    approved revision, or an artifact from another workflow/target must not
    become the core insert of an autonomous or uploaded-vector design.
    """

    if not _todo_uses_strict_vector_authority(todo):
        return None
    if not isinstance(state, Mapping) or not isinstance(review_input, Mapping):
        return "autonomous_vector_approved_optimization_missing"
    workflow, workflow_instance, target = _todo_review_scope(todo)
    if (
        workflow != "gene-assembly-workflow"
        or not workflow_instance
        or not target
    ):
        return "autonomous_vector_optimization_scope_missing"

    todos = [item for item in state.get("todos") or [] if isinstance(item, Mapping)]
    same_scope_codons = []
    out_of_scope_codons = []
    for item in todos:
        context = item.get("context")
        context = context if isinstance(context, Mapping) else {}
        if str(item.get("phase_id") or context.get("phase_id") or "").strip() != (
            "codon-optimization"
        ):
            continue
        item_scope = _todo_review_scope(item)
        if item_scope == (workflow, workflow_instance, target):
            same_scope_codons.append(item)
        else:
            out_of_scope_codons.append(item)
    if not same_scope_codons:
        return (
            "autonomous_vector_optimization_scope_conflict"
            if out_of_scope_codons
            else "autonomous_vector_approved_optimization_missing"
        )

    # The newest same-scope codon boundary supersedes every earlier approval.
    # This prevents a revision that is pending/rejected from resurrecting stale
    # optimized bytes merely because an older Todo was approved.
    approved_todo = same_scope_codons[-1]
    approved_todo_id = str(approved_todo.get("id") or "")
    if str(approved_todo.get("status") or "").strip().lower() != "done":
        return "autonomous_vector_optimization_not_approved"

    review_run: Mapping[str, Any] | None = None
    for step in reversed(list(state.get("steps") or [])):
        if not isinstance(step, Mapping) or str(step.get("todo_id") or "") != (
            approved_todo_id
        ):
            continue
        for run in reversed(list(step.get("tool_runs") or [])):
            if not isinstance(run, Mapping) or str(run.get("name") or "") != (
                "request_expert_review"
            ):
                continue
            review = run.get("input")
            if not isinstance(review, Mapping) or str(
                review.get("review_type") or ""
            ).strip().lower() != "optimization_review":
                continue
            review_run = run
            break
        if review_run is not None:
            break
    if (
        not isinstance(review_run, Mapping)
        or str(review_run.get("status") or "").strip().lower() != "done"
        or not review_decision_is_approved(
            review_run.get("output"),
            review_card=(
                review_run.get("input")
                if isinstance(review_run.get("input"), Mapping)
                else None
            ),
        )
    ):
        return "autonomous_vector_optimization_not_approved"

    approved_context = approved_todo.get("context")
    approved_context = (
        approved_context if isinstance(approved_context, Mapping) else {}
    )
    produced = approved_context.get("produced_artifacts")
    if not isinstance(produced, list):
        produced = approved_context.get("artifact_lineage")
    produced = produced if isinstance(produced, list) else []
    optimized_refs: dict[tuple[str, str, str], Mapping[str, Any]] = {}
    for ref in produced:
        if not isinstance(ref, Mapping) or str(
            ref.get("role") or ""
        ).strip().lower() != "optimized_sequence":
            continue
        path = str(ref.get("path") or "").strip()
        file_sha = str(ref.get("sha256") or "").strip().lower()
        sequence_sha = str(ref.get("sequence_sha256") or "").strip().lower()
        if (
            not path
            or not _STRICT_RUNTIME_ARTIFACT_SHA256_RE.fullmatch(file_sha)
            or not _STRICT_RUNTIME_ARTIFACT_SHA256_RE.fullmatch(sequence_sha)
        ):
            continue
        optimized_refs[(path, file_sha, sequence_sha)] = ref
    if len(optimized_refs) != 1:
        return "autonomous_vector_approved_optimization_artifact_missing_or_ambiguous"
    artifact_key, artifact = next(iter(optimized_refs.items()))
    artifact_path, artifact_file_sha, artifact_sequence_sha = artifact_key
    review_run_id = str(review_run.get("id") or "").strip()
    if (
        str(artifact.get("schema_version") or "").strip()
        != "optimized_sequence_fasta.v1"
        or str(artifact.get("review_type") or "").strip().lower()
        != "optimization_review"
        or not review_run_id
        or str(artifact.get("review_tool_call_id") or "").strip()
        != review_run_id
        or str(
            artifact.get("producer_workflow_instance_id")
            or artifact.get("workflow_instance_id")
            or ""
        ).strip()
        != workflow_instance
    ):
        return "autonomous_vector_optimization_approval_binding_missing"

    reviewed_data = review_run.get("input")
    reviewed_data = (
        reviewed_data.get("data")
        if isinstance(reviewed_data, Mapping)
        and isinstance(reviewed_data.get("data"), Mapping)
        else {}
    )
    runtime_evidence = reviewed_data.get("runtime_evidence")
    runtime_evidence = (
        runtime_evidence if isinstance(runtime_evidence, Mapping) else {}
    )
    reviewed_refs = runtime_evidence.get("verifiable_artifacts")
    reviewed_refs = reviewed_refs if isinstance(reviewed_refs, list) else []
    if not any(
        isinstance(ref, Mapping)
        and str(ref.get("role") or "").strip().lower() == "optimized_sequence"
        and (
            str(ref.get("path") or "").strip(),
            str(ref.get("sha256") or "").strip().lower(),
            str(ref.get("sequence_sha256") or "").strip().lower(),
        )
        == artifact_key
        for ref in reviewed_refs
    ):
        return "autonomous_vector_optimization_approval_binding_missing"

    data = review_input.get("data")
    data = data if isinstance(data, Mapping) else {}
    frame = data.get("frame_validation")
    frame = frame if isinstance(frame, Mapping) else {}
    source = frame.get("source_sequence")
    source = source if isinstance(source, Mapping) else {}
    if (
        str(source.get("path") or "").strip() != artifact_path
        or str(source.get("source_file_sha256") or "").strip().lower()
        != artifact_file_sha
        or str(source.get("sequence_sha256") or "").strip().lower()
        != artifact_sequence_sha
    ):
        return "autonomous_vector_frame_optimization_binding_conflict"

    design = data.get("vector_design")
    design = design if isinstance(design, Mapping) else {}
    for field in ("insert", "core_insert"):
        insert = design.get(field)
        if not isinstance(insert, Mapping) or (
            str(insert.get("source_path") or "").strip() != artifact_path
            or str(insert.get("source_file_sha256") or "").strip().lower()
            != artifact_file_sha
            or str(insert.get("sequence_sha256") or "").strip().lower()
            != artifact_sequence_sha
        ):
            return "autonomous_vector_design_optimization_binding_conflict"
    return None


def _normalize_review_options(review_input: Any, lang: str = "zh") -> Any:
    if not isinstance(review_input, dict):
        return review_input
    lang = normalize_language(lang or review_input.get("response_language"))
    review_type = str(review_input.get("review_type") or "").strip().lower()
    if "options" in review_input:
        review_input["options"] = _normalize_scalar_review_options(
            review_input.get("options")
        )

    materialized_selection, selection_contract_error = (
        _materialize_declared_selection_interaction(review_input)
    )
    if materialized_selection is not None:
        return materialized_selection
    if selection_contract_error:
        data = (
            dict(review_input.get("data"))
            if isinstance(review_input.get("data"), Mapping)
            else {}
        )
        data["interaction_contract_error"] = selection_contract_error
        review_input["data"] = data
        review_input["options"] = []
        review_input["_internal_repair_required"] = True
        return review_input

    if review_type == "vector_frame_review":
        # This gate approves an already selected, hash-bound vector/frame
        # design; it is not another vector-selection question.  Only a card
        # whose payload resolves to one exact vector gets an approval action.
        # A remediation card that asks for missing evidence keeps its explicit
        # input action and cannot be mistaken for the final design approval.
        if not _vector_frame_review_claims_design_approval(review_input):
            data = (
                review_input.get("data")
                if isinstance(review_input.get("data"), dict)
                else {}
            )
            missing_fields: list[str] = []
            for source in (
                data.get("missing_fields"),
                data.get("missing_inputs"),
                data.get("required_inputs"),
            ):
                if isinstance(source, (list, tuple)):
                    missing_fields.extend(str(item).strip().lower() for item in source)
                elif source:
                    missing_fields.append(str(source).strip().lower())
            materialized, contract_error = _materialize_declared_skill_interaction(
                review_input,
                expected_kind="input",
                required_fields=missing_fields,
            )
            if materialized is not None:
                data = dict(data)
                reference = materialized["interaction_contract"]
                data["missing_fields"] = missing_fields
                data["decision_owner"] = "user"
                data["input_contract_id"] = reference["contract_id"]
                data["input_contract"] = reference
                data["interaction_contract"] = reference
                metadata = materialized.get("contract_metadata")
                if isinstance(metadata, Mapping) and metadata:
                    data["vector_input_contract"] = copy.deepcopy(metadata)
                review_input.update(
                    {
                        "review_type": materialized["review_type"],
                        "summary": materialized["summary"],
                        "reasoning": materialized["reasoning"],
                        "data": data,
                        "requires_input": True,
                        "requires_review": False,
                        "options": materialized["options"],
                    }
                )
            else:
                review_input["options"] = []
                if contract_error:
                    data = dict(data)
                    data["interaction_contract_error"] = contract_error
                    review_input["data"] = data
            return review_input
        # Ambiguous/missing final payloads stay non-actionable and are rejected
        # by the pre-interrupt contract check in tools_node.
        candidates = _vector_frame_review_candidates(review_input)
        if len(candidates) != 1:
            review_input["options"] = []
            return review_input
        reviewed_target = next(iter(candidates.values()))
        data = (
            dict(review_input.get("data"))
            if isinstance(review_input.get("data"), dict)
            else {}
        )
        data["reviewed_target_vector"] = reviewed_target
        materialized, contract_error = _materialize_declared_skill_interaction(
            review_input,
            expected_kind="review",
            required_fields=[],
        )
        if materialized is None:
            review_input["options"] = []
            if contract_error:
                data["interaction_contract_error"] = contract_error
            review_input["data"] = data
            return review_input
        reference = materialized["interaction_contract"]
        data["review_contract_id"] = reference["contract_id"]
        data["review_contract"] = reference
        data["interaction_contract"] = reference
        review_input.update(
            {
                "review_type": materialized["review_type"],
                "summary": materialized["summary"],
                "reasoning": materialized["reasoning"],
                "data": data,
                "options": materialized["options"],
            }
        )
        return review_input

    # Host selection is a semantic input, not an approval.  Force stable option
    # ids so the resume value records exactly what the user selected and can
    # never collapse a suggested/default host into a generic "approved" token.
    if review_type == "host_confirmation":
        review_input["options"] = capability_bound_host_review_options(
            review_input.get("options")
        )
        return review_input

    # A domain input surface is rendered only from the exact skill contract
    # declared by its producer. Generic model-authored input cards retain their
    # typed controls; the runtime never guesses a sequence/file interaction
    # from missing-field names or prose.
    if review_type in {"tool_requires_input", "requires_input", "input_required"}:
        requirement_codes, _requirement_error = (
            _structured_input_review_requirements(review_input)
        )
        materialized, contract_error = _materialize_declared_skill_interaction(
            review_input,
            expected_kind="input",
            required_fields=requirement_codes,
        )
        if materialized is not None:
            data = (
                dict(review_input.get("data"))
                if isinstance(review_input.get("data"), dict)
                else {}
            )
            reference = materialized["interaction_contract"]
            data["input_contract_id"] = reference["contract_id"]
            data["input_contract"] = reference
            data["interaction_contract"] = reference
            review_input.update(
                {
                    "review_type": materialized["review_type"],
                    "summary": materialized["summary"],
                    "reasoning": materialized["reasoning"],
                    "data": data,
                    "options": materialized["options"],
                }
            )
        elif contract_error:
            review_input["options"] = []
            data = (
                dict(review_input.get("data"))
                if isinstance(review_input.get("data"), dict)
                else {}
            )
            data["interaction_contract_error"] = contract_error
            review_input["data"] = data
        return review_input

    # An input interaction may use a Skill-specific review_type (for example a
    # vector input surface). It has already been materialized by the input
    # path, and must not be reinterpreted as a review interaction merely
    # because its type is outside the legacy generic input names.
    declared_input_binding, _declared_input_error = (
        _declared_skill_interaction_binding(
            review_input,
            expected_kind="input",
        )
    )
    if declared_input_binding is not None:
        return review_input

    # Scientific review controls and visible copy belong to their producing
    # Skills.  The runtime loads only an explicit path/SHA-256 declaration and
    # never derives a contract from review_type, assigned Skill, target text,
    # action labels, or option IDs.
    materialized_review, review_contract_error = (
        _materialize_declared_review_interaction(review_input)
    )
    if materialized_review is not None:
        return materialized_review
    if review_contract_error:
        data = (
            dict(review_input.get("data"))
            if isinstance(review_input.get("data"), Mapping)
            else {}
        )
        data["interaction_contract_error"] = review_contract_error
        review_input["data"] = data
        review_input["options"] = []
        review_input["_internal_repair_required"] = True
        return review_input

    # Generic, model-authored reviews keep their explicit typed actions. The
    # runtime does not substitute a scientific approve/adjust/cancel template.
    return review_input


def _strict_stage_binding_block(
    *,
    skill_name: str,
    error: str,
    expected_bindings: tuple[tuple[str, str], ...] | list[dict[str, str]],
) -> str:
    normalized_bindings = (
        tuple(
            (
                str(binding.get("option") or ""),
                str(binding.get("role") or ""),
            )
            for binding in expected_bindings
            if isinstance(binding, Mapping)
        )
        if isinstance(expected_bindings, list)
        else expected_bindings
    )
    return _json.dumps(
        {
            "status": "blocked",
            "tool": "run_command",
            "error": error,
            "skill": skill_name,
            "trusted_input_binding": True,
            "required_cli_artifacts": [
                {"flag": flag, "role": role}
                for flag, role in normalized_bindings
            ],
            "retryable": False,
            "fallback_allowed": False,
        },
        ensure_ascii=False,
    )


def _command_option_values(tokens: list[str], option: str) -> list[str]:
    """Return every explicit value supplied for one long CLI option."""

    values: list[str] = []
    for index, token in enumerate(tokens):
        if token == option:
            values.append(tokens[index + 1] if index + 1 < len(tokens) else "")
        elif token.startswith(option + "="):
            values.append(token.split("=", 1)[1])
    return values


def _gene_assembly_codon_command_violation(
    *,
    skill_name: str,
    command_contract: Mapping[str, Any],
    lineage_contract: Mapping[str, Any],
    selected_entrypoint: str,
    tokens: list[str],
    state: AgentState,
) -> str | None:
    """Enforce the identity/host lineage contract for assembly optimization.

    Standalone DNAChisel use may legitimately start from a user FASTA.  Inside
    the gene-assembly codon phase, however, the approved V3 identity is the
    authenticated handoff.  Allowing a retry to switch to the sibling FASTA
    silently drops ``identity_binding`` from the optimization report.
    """

    todo = _current_todo_payload(state)
    if not isinstance(todo, dict):
        return None
    context = todo.get("context") if isinstance(todo.get("context"), dict) else {}
    workflow = str(todo.get("workflow") or context.get("workflow") or "")
    phase_id = str(todo.get("phase_id") or context.get("phase_id") or "")
    if (
        workflow != str(lineage_contract.get("workflow") or "")
        or phase_id != str(lineage_contract.get("phase_id") or "")
    ):
        return None

    def blocked(error: str) -> str:
        return _gene_assembly_codon_contract_block(
            error=error,
            todo=todo,
            skill_name=skill_name,
        )

    entrypoint_name = PurePosixPath(selected_entrypoint).name
    input_option = str(lineage_contract.get("input_option") or "")
    organism_option = str(lineage_contract.get("organism_option") or "")
    output_option = str(lineage_contract.get("output_option") or "")
    optimizer_name = str(lineage_contract.get("optimizer_entrypoint") or "")
    validator_name = str(lineage_contract.get("validator_entrypoint") or "")
    input_values = _command_option_values(tokens, input_option)
    if len(input_values) != 1 or not _sandbox_workspace_path(input_values[0]):
        return blocked(
            f"{input_option} must occur exactly once and point inside "
            "/home/user/bucket."
        )

    if entrypoint_name == optimizer_name:
        approval_evidence = latest_approved_sequence_identity_evidence(state, todo)
        expected_input = _sandbox_workspace_path(
            approval_evidence.get("approved_identity_path")
        )
        supplied_input = _sandbox_workspace_path(input_values[0])
        if not expected_input:
            return blocked(
                "No receipt-backed approved sequence identity is available for "
                "this workflow/target. Return to sequence identity approval."
            )
        if supplied_input != expected_input:
            return blocked(
                "Gene-assembly codon optimization must consume the approved V3 "
                "identity JSON at the exact path bound by the upstream approval "
                "receipt. A reference FASTA, pending identity, stale identity, or "
                "different *_approved.json drops/substitutes that binding."
            )
        confirmed_host = str(
            context.get("confirmed_expression_host")
            or context.get("expression_host")
            or ""
        ).strip()
        organism_values = _command_option_values(tokens, organism_option)
        if not confirmed_host or organism_values != [confirmed_host]:
            return blocked(
                f"{organism_option} must occur exactly once and equal the explicitly "
                "confirmed expression host from the host-confirmation phase."
            )
        output_values = _command_option_values(tokens, output_option)
        output_path = (
            _sandbox_workspace_path(output_values[0])
            if len(output_values) == 1
            else ""
        )
        if not output_path:
            return blocked(
                f"{output_option} must occur exactly once and remain inside "
                "/home/user/bucket so the bound optimization report is persisted."
            )
        if PurePosixPath(output_path).suffix.lower() not in set(
            lineage_contract.get("output_suffixes") or []
        ):
            return blocked(
                f"{optimizer_name} {output_option} has an unsupported suffix; "
                "use one declared by the Skill execution contract."
            )
    elif entrypoint_name == validator_name:
        optimizer_paths = [
            str(entrypoint.get("sandbox_path") or "")
            for entrypoint in (command_contract.get("entrypoints") or [])
            if isinstance(entrypoint, Mapping)
            and PurePosixPath(str(entrypoint.get("sandbox_path") or "")).name
            == optimizer_name
        ]
        optimizer_path = optimizer_paths[0] if len(optimizer_paths) == 1 else ""
        expected_report = _latest_successful_codon_optimizer_json_output(
            state,
            todo_id=str(todo.get("id") or state.get("current_todo") or ""),
            optimizer_entrypoint=optimizer_path,
        )
        supplied_report = _sandbox_workspace_path(input_values[0])
        if not expected_report or supplied_report != expected_report:
            return blocked(
                "The canonical validator --input must equal output_files.json from "
                "the latest successful codon_optimize.py call in this Todo. A bare "
                "FASTA, unrelated JSON, or stale optimization report is forbidden."
            )
    return None


def _gene_assembly_codon_contract_block(
    *,
    error: str,
    todo: Mapping[str, Any] | None,
    skill_name: str,
) -> str:
    """Return the stable fail-closed payload for an assembly codon breach."""

    context = (
        todo.get("context")
        if isinstance(todo, Mapping) and isinstance(todo.get("context"), Mapping)
        else {}
    )
    return _json.dumps(
        {
            "status": "blocked",
            "tool": "run_command",
            "error_type": "gene_assembly_codon_contract_violation",
            "error": error,
            "skill": skill_name,
            "required_input": "receipt-bound *_sequence_identity_approved.json",
            "confirmed_expression_host": context.get("confirmed_expression_host")
            or context.get("expression_host"),
            "retryable": False,
            "fallback_allowed": False,
        },
        ensure_ascii=False,
    )


def _latest_successful_codon_optimizer_json_output(
    state: Mapping[str, Any],
    *,
    todo_id: str,
    optimizer_entrypoint: str,
) -> str:
    """Return the canonical JSON emitted by the latest successful optimizer."""

    def output_json(value: Any, depth: int = 0) -> str:
        if depth > 6:
            return ""
        if isinstance(value, str):
            try:
                value = _json.loads(value)
            except (TypeError, ValueError):
                return ""
        if isinstance(value, dict):
            files = value.get("output_files")
            if isinstance(files, dict):
                candidate = _sandbox_workspace_path(files.get("json"))
                if candidate:
                    return candidate
            artifact_candidates = [
                _sandbox_workspace_path(str(item.get("path") or ""))
                for item in (value.get("output_artifacts") or [])
                if isinstance(item, Mapping)
                and str(item.get("role") or "").strip()
                == "optimization_report"
                and str(item.get("schema_version") or "").strip()
                == "dnachisel_optimization.v2"
                and _STRICT_RUNTIME_ARTIFACT_SHA256_RE.fullmatch(
                    str(item.get("sha256") or "").strip().lower()
                )
            ]
            artifact_candidates = [
                candidate for candidate in artifact_candidates if candidate
            ]
            if len(artifact_candidates) == 1:
                return artifact_candidates[0]
            if len(artifact_candidates) > 1:
                return ""
            for key in ("stdout", "output", "result"):
                candidate = output_json(value.get(key), depth + 1)
                if candidate:
                    return candidate
        return ""

    for step in reversed(list(state.get("steps") or [])):
        if str(step.get("todo_id") or "") != todo_id:
            continue
        for run in reversed(list(step.get("tool_runs") or [])):
            command = str((run.get("input") or {}).get("command") or "")
            if (
                run.get("name") != "run_command"
                or run.get("status") != "done"
                or run.get("error")
                or optimizer_entrypoint not in command
            ):
                continue
            candidate = output_json(run.get("output"))
            if candidate:
                return candidate
    return ""


def _strict_stage_command_input_bindings(
    *,
    skill_name: str,
    tokens: list[str],
    state: AgentState,
) -> tuple[list[dict[str, str]], str | None]:
    """Bind canonical stage CLI inputs to the authenticated artifact manifest.

    The code-design execution context is durable worker state, not model-authored
    command text.  When it is present, the canonical builders must consume the
    exact path and SHA-256 declared there.  A second content-hash check runs in
    the sandbox immediately before the builder process is launched.
    """

    policy, _command_contract = _trusted_input_policy(skill_name)
    context = state.get("code_design_context")
    if policy is None:
        return [], None

    expected_bindings = tuple(
        (str(binding["option"]), str(binding["role"]))
        for binding in (policy.get("bindings") or [])
    )
    canonical_options = tuple(policy.get("options") or ())
    for token in tokens:
        if not token.startswith("--"):
            continue
        option_name = token.split("=", 1)[0]
        ambiguous = next(
            (
                option
                for option in canonical_options
                if option_name != option
                and (
                    option.startswith(option_name)
                    or option_name.startswith(option)
                )
            ),
            None,
        )
        if ambiguous is not None:
            return [], _strict_stage_binding_block(
                skill_name=skill_name,
                error=(
                    f"Abbreviated or prefix-confusable option {option_name} is "
                    f"forbidden; use exact option {ambiguous}."
                ),
                expected_bindings=expected_bindings,
            )

    workspace_values = _command_option_values(tokens, "--workspace")
    if workspace_values != ["/home/user/bucket"]:
        return [], _strict_stage_binding_block(
            skill_name=skill_name,
            error=(
                "--workspace must occur exactly once and equal the canonical "
                "/home/user/bucket execution root."
            ),
            expected_bindings=expected_bindings,
        )

    output_dir_values = _command_option_values(tokens, "--output-dir")
    if len(output_dir_values) > 1 or (
        output_dir_values and not _sandbox_workspace_path(output_dir_values[0])
    ):
        return [], _strict_stage_binding_block(
            skill_name=skill_name,
            error=(
                "--output-dir may occur at most once and must remain inside the "
                "canonical /home/user/bucket workspace."
            ),
            expected_bindings=expected_bindings,
        )

    for forbidden_option in tuple(policy.get("forbidden_options") or ()):
        if _command_option_values(tokens, forbidden_option):
            return [], _strict_stage_binding_block(
                skill_name=skill_name,
                error=(
                    f"{forbidden_option} cannot be overridden on the canonical "
                    "product path; the builder must use its pinned skill asset."
                ),
                expected_bindings=expected_bindings,
            )

    if not policy.get("requires_context", True):
        return [], None

    if not isinstance(context, dict):
        return [], _strict_stage_binding_block(
            skill_name=skill_name,
            error=(
                "This product builder requires an API-authenticated "
                "code_design_context; direct or planner-only entry is unpublished "
                "and cannot execute."
            ),
            expected_bindings=expected_bindings,
        )
    harness = context.get("harness")
    if (
        context.get("stage") != policy["stage"]
        or not isinstance(harness, dict)
        or harness.get("skill_name") != skill_name
    ):
        return [], _strict_stage_binding_block(
            skill_name=skill_name,
            error=(
                "The authoritative code-design stage/harness does not match the "
                f"{skill_name} builder. Refusing cross-stage input substitution."
            ),
            expected_bindings=expected_bindings,
        )

    artifacts = context.get("allowed_artifacts")
    if not isinstance(artifacts, list):
        return [], _strict_stage_binding_block(
            skill_name=skill_name,
            error="The authoritative allowed_artifacts manifest is missing.",
            expected_bindings=expected_bindings,
        )

    bound: list[dict[str, str]] = []
    binding_specs: tuple[tuple[str | None, str], ...] = (
        *expected_bindings,
        *((None, role) for role in tuple(policy.get("implicit_roles") or ())),
    )
    for flag, role in binding_specs:
        trusted = [
            artifact
            for artifact in artifacts
            if isinstance(artifact, dict) and artifact.get("role") == role
        ]
        if len(trusted) != 1:
            return [], _strict_stage_binding_block(
                skill_name=skill_name,
                error=(
                    "The authoritative input manifest must contain exactly one "
                    f"artifact with role={role}; found {len(trusted)}."
                ),
                expected_bindings=expected_bindings,
            )

        trusted_path = str(trusted[0].get("path") or "")
        trusted_sha256 = str(trusted[0].get("sha256") or "")
        if not trusted_path or not re.fullmatch(
            r"sha256:[0-9a-f]{64}", trusted_sha256
        ):
            return [], _strict_stage_binding_block(
                skill_name=skill_name,
                error=(
                    f"The authoritative role={role} artifact requires an exact "
                    "path and lowercase sha256:<64-hex> digest."
                ),
                expected_bindings=expected_bindings,
            )

        if flag is not None:
            supplied = _command_option_values(tokens, flag)
            if len(supplied) != 1 or supplied[0] != trusted_path:
                return [], _strict_stage_binding_block(
                    skill_name=skill_name,
                    error=(
                        f"{flag} must occur exactly once and equal the trusted "
                        f"role={role} artifact path."
                    ),
                    expected_bindings=expected_bindings,
                )
        bound.append(
            {
                "flag": flag or "<experiment-context-ref>",
                "role": role,
                "path": trusted_path,
                "sha256": trusted_sha256,
            }
        )

    return bound, None


def _sandbox_workspace_path(path: str) -> str:
    """Resolve one trusted artifact path inside the fixed sandbox workspace."""

    raw = str(path or "").strip()
    if not raw or "\x00" in raw:
        return ""
    if raw.startswith("/"):
        if not raw.startswith("/home/user/bucket/"):
            return ""
        relative = raw.removeprefix("/home/user/bucket/")
    else:
        relative = raw
    if any(part in {"", ".", ".."} for part in PurePosixPath(relative).parts):
        return ""
    normalized = normalize_workspace_relative_path(relative)
    if not normalized or normalized != relative:
        return ""
    return f"/home/user/bucket/{normalized}"


def _strict_scanner_entrypoint_owner(
    contract_owner: str,
    entrypoint: Mapping[str, Any],
) -> str:
    """Resolve command ownership for one exclusive entrypoint declaration.

    A standalone provider contract can delegate one completion-bearing recovery
    entrypoint to another Skill.  In that narrow shape the declared
    implementation Skill owns the command path; treating every delegating
    provider as the path owner would make one ENA command appear to span several
    unrelated stages.  Other cross-Skill stage contracts retain their existing
    aggregate-owner scanner semantics.
    """

    implementation_owner = str(entrypoint.get("skill_name") or "").strip()
    if (
        implementation_owner
        and implementation_owner != contract_owner
        and isinstance(entrypoint.get("standalone_completion"), Mapping)
    ):
        return implementation_owner
    return contract_owner


def _strict_stage_entrypoint_matches(
    tokens: list[str],
) -> list[tuple[str, str]]:
    """Return exclusive canonical stage entrypoints present in parsed argv."""

    matches = {
        (
            _strict_scanner_entrypoint_owner(skill_name, entrypoint),
            str(entrypoint.get("sandbox_path") or "").strip(),
        )
        for skill_name, command_contract in (
            _installed_canonical_command_contracts().items()
        )
        if command_contract.get("entrypoint_scope") != "shared"
        for entrypoint in command_contract.get("entrypoints") or []
        if isinstance(entrypoint, Mapping)
        and str(entrypoint.get("sandbox_path") or "").strip() in tokens
    }
    return sorted(matches)


def _strict_stage_skills_mentioned(command: str) -> set[str]:
    """Find canonical entrypoint identities even when shell parsing is unsafe."""

    return {
        _strict_scanner_entrypoint_owner(skill_name, entrypoint)
        for skill_name, command_contract in (
            _installed_canonical_command_contracts().items()
        )
        if command_contract.get("entrypoint_scope") != "shared"
        for entrypoint in command_contract.get("entrypoints") or []
        if isinstance(entrypoint, Mapping)
        and str(entrypoint.get("sandbox_path") or "").strip() in command
    }


async def _hydrate_missing_trusted_stage_artifact(
    *,
    manager: Any,
    artifact_path: str,
) -> bool:
    """Materialize one authenticated stage input when a sandbox is fresh.

    Stage outputs are uploaded to session-scoped object storage before the
    review interrupt is emitted.  A later phase may resume in a newly created
    or otherwise empty sandbox, while the durable ``code_design_context`` still
    points at the exact content-addressed path.  Hydrate only after the first
    exact-path read fails; an existing file with the wrong digest remains a
    tamper/stale-input failure and is never silently replaced.
    """

    target_path = _sandbox_workspace_path(artifact_path)
    downloader = getattr(manager, "download_file_from_server_to_sandbox", None)
    if not target_path or not callable(downloader):
        return False
    try:
        result = await asyncio.to_thread(
            downloader,
            server_path=artifact_path,
            sandbox_path=target_path,
        )
    except Exception as exc:
        logger.warning(
            "Trusted stage artifact hydration failed path={} error={}",
            artifact_path,
            str(exc)[:240],
        )
        return False
    normalized_result = str(result or "")
    hydrated = normalized_result.startswith("File downloaded to ")
    if not hydrated:
        logger.warning(
            "Trusted stage artifact hydration returned a non-success result "
            "path={} result={}",
            artifact_path,
            normalized_result[:240],
        )
    return hydrated


async def _strict_stage_run_command_sha_violation(
    *,
    tool_name: str,
    tool_input: Dict[str, Any] | None,
    state: AgentState,
    session_id: str,
    user_id: str,
) -> str | None:
    """Recompute trusted stage input hashes immediately before execution."""

    if tool_name != "run_command":
        return None
    command = str((tool_input or {}).get("command") or "").strip()
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        return None
    matches = _strict_stage_entrypoint_matches(tokens)
    if len(matches) != 1:
        return None
    skill_name, selected_entrypoint = matches[0]
    command_contract = _installed_canonical_command_contracts().get(skill_name)
    if not isinstance(command_contract, Mapping):
        return None
    authoritative_contracts = _active_canonical_command_contracts(state)
    authoritative_skills = set(authoritative_contracts)
    entrypoint_name = PurePosixPath(selected_entrypoint).name
    lineage_checks = [
        check
        for check in (command_contract.get("lineage_checks") or [])
        if isinstance(check, Mapping)
        and check.get("kind") == "approved_sequence_identity"
        and entrypoint_name == check.get("optimizer_entrypoint")
    ]
    if lineage_checks:
        lineage_contract = lineage_checks[0]
        todo = _current_todo_payload(state)
        context = (
            todo.get("context")
            if isinstance(todo, Mapping)
            and isinstance(todo.get("context"), Mapping)
            else {}
        )
        workflow = str(
            (todo or {}).get("workflow") or context.get("workflow") or ""
        )
        phase_id = str(
            (todo or {}).get("phase_id") or context.get("phase_id") or ""
        )
        if (
            workflow != str(lineage_contract.get("workflow") or "")
            or phase_id != str(lineage_contract.get("phase_id") or "")
        ):
            return None

        if authoritative_skills != {skill_name}:
            return _gene_assembly_codon_contract_block(
                error=(
                    "The optimizer does not match the authoritative current Todo; "
                    "refusing cross-stage identity consumption."
                ),
                todo=todo,
                skill_name=skill_name,
            )
        evidence = latest_approved_sequence_identity_evidence(state, todo or {})
        expected_path = _sandbox_workspace_path(
            evidence.get("approved_identity_path")
        )
        supplied_values = _command_option_values(
            tokens,
            str(lineage_contract.get("input_option") or ""),
        )
        supplied_path = (
            _sandbox_workspace_path(supplied_values[0])
            if len(supplied_values) == 1
            else ""
        )
        expected_sha256 = str(
            evidence.get("approved_identity_sha256") or ""
        ).lower()
        if (
            not expected_path
            or supplied_path != expected_path
            or re.fullmatch(r"sha256:[0-9a-f]{64}", expected_sha256) is None
        ):
            return _gene_assembly_codon_contract_block(
                error=(
                    "The optimizer input path and SHA-256 must come from the "
                    "matching upstream sequence-identity approval receipt."
                ),
                todo=todo,
                skill_name=skill_name,
            )

        manager = await sandbox_manager.get_or_create_manager(session_id, user_id)
        if not manager.is_running():
            sandbox_id = await asyncio.to_thread(manager.ensure_sandbox)
            if sandbox_id:
                await sandbox_manager.persist_sandbox_id(session_id, sandbox_id)
        result = await asyncio.to_thread(
            manager.run_command,
            f"sha256sum -- {shlex.quote(expected_path)}",
            30,
        )
        if not isinstance(result, dict) or result.get("exit_code") != 0:
            return _gene_assembly_codon_contract_block(
                error=(
                    "The receipt-bound approved identity could not be read at "
                    "its exact path immediately before optimization."
                ),
                todo=todo,
                skill_name=skill_name,
            )
        digest = str(result.get("stdout") or "").strip().split(maxsplit=1)[0]
        actual_sha256 = f"sha256:{digest.lower()}"
        if (
            re.fullmatch(r"sha256:[0-9a-f]{64}", actual_sha256) is None
            or actual_sha256 != expected_sha256
        ):
            return _gene_assembly_codon_contract_block(
                error=(
                    "The approved identity SHA-256 changed after approval; "
                    "refusing a stale, tampered, or substituted optimizer input."
                ),
                todo=todo,
                skill_name=skill_name,
            )
        return None

    policy = command_contract.get("trusted_inputs")
    if not isinstance(policy, Mapping):
        return None
    policy_bindings = list(policy.get("bindings") or [])
    if authoritative_skills != {skill_name}:
        return _strict_stage_binding_block(
            skill_name=skill_name,
            error=(
                "The canonical entrypoint does not match exactly one authoritative "
                "current stage skill; refusing cross-todo execution."
            ),
            expected_bindings=policy_bindings,
        )
    bindings, binding_error = _strict_stage_command_input_bindings(
        skill_name=skill_name,
        tokens=tokens,
        state=state,
    )
    if binding_error is not None or not bindings:
        return binding_error

    manager = await sandbox_manager.get_or_create_manager(session_id, user_id)
    if not manager.is_running():
        sandbox_id = await asyncio.to_thread(manager.ensure_sandbox)
        if sandbox_id:
            await sandbox_manager.persist_sandbox_id(session_id, sandbox_id)

    for binding in bindings:
        sandbox_path = _sandbox_workspace_path(binding["path"])
        if not sandbox_path:
            return _strict_stage_binding_block(
                skill_name=skill_name,
                error=(
                    f"Trusted role={binding['role']} path is not a canonical file "
                    "inside /home/user/bucket."
                ),
                expected_bindings=policy_bindings,
            )
        result = await asyncio.to_thread(
            manager.run_command,
            f"sha256sum -- {shlex.quote(sandbox_path)}",
            30,
        )
        if not isinstance(result, dict) or result.get("exit_code") != 0:
            # A reviewed artifact can be durable in object storage while absent
            # from a newly recreated session sandbox.  Rehydrate that exact
            # bound object once, then perform the same immediate hash check.
            # Existing-but-mismatched files are not hydrated and remain
            # fail-closed below.
            if await _hydrate_missing_trusted_stage_artifact(
                manager=manager,
                artifact_path=binding["path"],
            ):
                result = await asyncio.to_thread(
                    manager.run_command,
                    f"sha256sum -- {shlex.quote(sandbox_path)}",
                    30,
                )
        if not isinstance(result, dict) or result.get("exit_code") != 0:
            return _strict_stage_binding_block(
                skill_name=skill_name,
                error=(
                    f"Could not read trusted role={binding['role']} artifact at "
                    "the exact bound path immediately before execution."
                ),
                expected_bindings=policy_bindings,
            )
        digest = str(result.get("stdout") or "").strip().split(maxsplit=1)[0]
        actual_sha256 = f"sha256:{digest}"
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", actual_sha256) or (
            actual_sha256 != binding["sha256"]
        ):
            return _strict_stage_binding_block(
                skill_name=skill_name,
                error=(
                    f"Trusted role={binding['role']} artifact SHA-256 changed "
                    "before execution; refusing stale or substituted input."
                ),
                expected_bindings=policy_bindings,
            )

    by_role = {binding["role"]: binding for binding in bindings}
    for relation in policy.get("relation_checks") or []:
        if not isinstance(relation, Mapping):
            continue
        document_binding = by_role[str(relation["document_role"])]
        relation_spec = {
            "document_path": _sandbox_workspace_path(document_binding["path"]),
            "references": [
                {
                    **dict(reference),
                    "target_path": _sandbox_workspace_path(
                        by_role[str(reference["target_role"])]["path"]
                    ),
                    "target_sha256": by_role[str(reference["target_role"])][
                        "sha256"
                    ],
                }
                for reference in relation.get("references") or []
                if isinstance(reference, Mapping)
            ],
        }
        relation_script = """import json
import pathlib
import sys

workspace = pathlib.Path('/home/user/bucket').resolve()

def resolve_workspace_path(value):
    candidate = pathlib.Path(str(value or ''))
    if not candidate.is_absolute():
        candidate = workspace / candidate
    resolved = candidate.resolve()
    resolved.relative_to(workspace)
    return resolved

def nested(document, field_path):
    value = document
    for key in field_path:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value

spec = json.loads(sys.argv[1])
document = json.loads(
    pathlib.Path(spec['document_path']).read_text(encoding='utf-8')
)
valid = True
for reference in spec['references']:
    path_value = nested(document, reference['path_field'])
    if not path_value:
        path_value = reference.get('default_path')
    valid = valid and (
        resolve_workspace_path(path_value)
        == pathlib.Path(reference['target_path']).resolve()
        and nested(document, reference['sha256_field'])
        == reference['target_sha256']
    )
raise SystemExit(0 if valid else 1)
"""
        relation_command = " ".join(
            [
                "python3",
                "-c",
                shlex.quote(relation_script),
                shlex.quote(
                    _json.dumps(
                        relation_spec,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                ),
            ]
        )
        relation_result = await asyncio.to_thread(
            manager.run_command,
            relation_command,
            30,
        )
        if (
            not isinstance(relation_result, dict)
            or relation_result.get("exit_code") != 0
        ):
            return _strict_stage_binding_block(
                skill_name=skill_name,
                error=(
                    "A Skill-declared trusted-input relation does not bind the "
                    "exact artifact paths and hashes."
                ),
                expected_bindings=policy_bindings,
            )
    return None


def _phase01_fallback_resolver_binding_violation(
    *,
    tool_name: str,
    tool_input: Dict[str, Any] | None,
    state: AgentState,
) -> str | None:
    """Bind a fallback resolver input only to the runtime-validated marker."""

    if tool_name != "run_command":
        return None
    todo = _current_todo_payload(state)
    contract = load_agent_code_fallback_contract()
    if (
        not isinstance(todo, Mapping)
        or not isinstance(contract, Mapping)
        or not agent_code_fallback_is_active(todo, contract)
    ):
        return None
    command = str((tool_input or {}).get("command") or "").strip()
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        return None
    resolver_name = str(contract.get("resolver_entrypoint") or "").strip()
    resolver_paths = [
        str(entrypoint.get("sandbox_path") or "").strip()
        for command_contract in _active_canonical_command_contracts(state).values()
        for entrypoint in command_contract.get("entrypoints") or []
        if isinstance(entrypoint, Mapping)
        and PurePosixPath(str(entrypoint.get("sandbox_path") or "")).name
        == resolver_name
    ]
    if len(resolver_paths) != 1 or resolver_paths[0] not in tokens:
        return None

    option = str(contract.get("resolver_option") or "").strip()
    supplied = _command_option_values(tokens, option)
    context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
    path_field = str(contract.get("resolver_path_context_field") or "").strip()
    sha_field = str(contract.get("resolver_sha256_context_field") or "").strip()
    context_path = str(context.get(path_field) or "").strip() if path_field else ""
    context_sha = str(context.get(sha_field) or "").strip().lower() if sha_field else ""
    expected_fallback_paths = {
        fallback_output_path(todo, attempt=attempt, contract=contract)
        for attempt in range(1, int(contract.get("max_attempts") or 0) + 1)
    }
    fallback_surface_used = bool(
        context_path
        or context_sha
        or any(path in expected_fallback_paths for path in supplied)
    )
    marker = latest_validated_fallback(state, todo, contract=contract)
    if not isinstance(marker, Mapping) or marker.get("status") != "success":
        if not fallback_surface_used:
            return None
        error_type = "phase01_fallback_resolver_binding_untrusted"
    else:
        binding = marker.get("resolver_binding")
        expected_path = (
            str(binding.get("path") or "").strip()
            if isinstance(binding, Mapping)
            else ""
        )
        expected_sha = (
            str(binding.get("sha256") or "").strip().lower()
            if isinstance(binding, Mapping)
            else ""
        )
        if (
            supplied == [expected_path]
            and context_path == expected_path
            and context_sha == expected_sha
        ):
            return None
        error_type = "phase01_fallback_resolver_binding_mismatch"

    return _json.dumps(
        {
            "status": "blocked",
            "tool": "run_command",
            "error_type": error_type,
            "decision_owner": "system",
            "error": (
                "The Phase 01 resolver fallback input must come from the exact "
                "runtime-validated fallback artifact path and byte SHA-256 marker."
            ),
            "retryable": False,
            "fallback_allowed": False,
        },
        ensure_ascii=False,
    )


async def _phase01_fallback_resolver_sha_violation(
    *,
    tool_name: str,
    tool_input: Dict[str, Any] | None,
    state: AgentState,
    session_id: str,
    user_id: str,
) -> str | None:
    """Re-read exact fallback bytes immediately before resolver execution."""

    binding_error = _phase01_fallback_resolver_binding_violation(
        tool_name=tool_name,
        tool_input=tool_input,
        state=state,
    )
    if binding_error is not None:
        return binding_error
    if tool_name != "run_command":
        return None
    todo = _current_todo_payload(state)
    contract = load_agent_code_fallback_contract()
    if (
        not isinstance(todo, Mapping)
        or not isinstance(contract, Mapping)
        or not agent_code_fallback_is_active(todo, contract)
    ):
        return None
    marker = latest_validated_fallback(state, todo, contract=contract)
    if not isinstance(marker, Mapping) or marker.get("status") != "success":
        return None
    binding = marker.get("resolver_binding")
    expected_path = (
        str(binding.get("path") or "").strip()
        if isinstance(binding, Mapping)
        else ""
    )
    expected_sha = (
        str(binding.get("sha256") or "").strip().lower()
        if isinstance(binding, Mapping)
        else ""
    )
    command = str((tool_input or {}).get("command") or "").strip()
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        return None
    supplied = _command_option_values(
        tokens,
        str(contract.get("resolver_option") or "").strip(),
    )
    if supplied != [expected_path]:
        return None
    try:
        manager = await sandbox_manager.get_or_create_manager(session_id, user_id)
        artifact_bytes = await asyncio.to_thread(
            manager.read_file_bytes,
            expected_path,
            10_000_000,
        )
        actual_sha = hashlib.sha256(artifact_bytes).hexdigest()
    except (OSError, ValueError) as exc:
        logger.warning(
            "Phase 01 fallback artifact could not be re-read before resolver "
            f"execution path={expected_path} code={exc}"
        )
        actual_sha = ""
    if actual_sha == expected_sha:
        return None
    return _json.dumps(
        {
            "status": "blocked",
            "tool": "run_command",
            "error_type": "phase01_fallback_resolver_sha_mismatch",
            "decision_owner": "system",
            "error": (
                "The validated Phase 01 fallback artifact bytes changed or became "
                "unreadable before canonical resolver execution."
            ),
            "retryable": False,
            "fallback_allowed": False,
        },
        ensure_ascii=False,
    )


def _script_first_violation(
    *,
    tool_name: str,
    tool_input: Dict[str, Any] | None = None,
    state: AgentState,
) -> str | None:
    fallback_resolver_error = _phase01_fallback_resolver_binding_violation(
        tool_name=tool_name,
        tool_input=tool_input,
        state=state,
    )
    if fallback_resolver_error is not None:
        return fallback_resolver_error
    authoritative_contracts = _active_canonical_command_contracts(state)
    if tool_name == "run_command":
        authoritative_skills = set(authoritative_contracts)
        raw_command = (tool_input or {}).get("command")
        command = raw_command.strip() if isinstance(raw_command, str) else ""
        mentioned_skills = _strict_stage_skills_mentioned(command)
        guarded_skills = authoritative_skills | mentioned_skills
        if guarded_skills:
            if len(authoritative_skills) != 1:
                return _json.dumps(
                    {
                        "status": "blocked",
                        "tool": tool_name,
                        "error": (
                            "A canonical stage entrypoint requires exactly one "
                            "matching authoritative current stage skill/context. "
                            "Direct, unrelated-todo, or cross-stage execution is "
                            "blocked."
                        ),
                        "authoritative_skills": sorted(authoritative_skills),
                        "command_skills": sorted(mentioned_skills),
                        "retryable": False,
                        "fallback_allowed": False,
                    },
                    ensure_ascii=False,
                )
            skill_name = next(iter(authoritative_skills))
            command_contract = authoritative_contracts[skill_name]
            allowed_entrypoints = _canonical_entrypoint_paths(command_contract)
            valid = bool(command) and (
                not _has_active_shell_control(command)
                if command_contract.get("shell_policy") == "literal_quotes"
                else _SHELL_CONTROL_RE.search(command) is None
            )
            try:
                tokens = shlex.split(command, posix=True) if valid else []
            except ValueError:
                tokens = []
            if tokens:
                executable = PurePosixPath(tokens[0]).name
                if re.fullmatch(r"python(?:[0-9]+(?:\.[0-9]+)*)?", executable):
                    if tokens[0] not in _STRICT_PYTHON_INTERPRETERS:
                        valid = False
                        selected_entrypoint = ""
                    else:
                        script_index = (
                            2 if len(tokens) > 1 and tokens[1] == "-u" else 1
                        )
                        selected_entrypoint = (
                            tokens[script_index]
                            if len(tokens) > script_index
                            else ""
                        )
                else:
                    selected_entrypoint = tokens[0]
                valid = valid and selected_entrypoint in allowed_entrypoints
                valid = valid and sum(
                    token in allowed_entrypoints for token in tokens
                ) == 1
                valid = valid and not any(
                    token.endswith(".py") and token != selected_entrypoint
                    for token in tokens
                )
            else:
                valid = False
            if valid:
                selected_contracts = [
                    entrypoint
                    for entrypoint in command_contract.get("entrypoints") or []
                    if isinstance(entrypoint, Mapping)
                    and entrypoint.get("sandbox_path") == selected_entrypoint
                ]
                if len(selected_contracts) != 1:
                    valid = False
                else:
                    # The active contract remains the sole control-plane
                    # authority, while an aggregate contract may delegate this
                    # exact canonical path to another installed Skill. Compare
                    # the detected command owner with that one selected
                    # entrypoint's declared implementation owner. The scanner
                    # may identify either that delegated owner (when it has an
                    # exclusive direct contract) or the aggregate contract
                    # owner itself; no third Skill is permitted.
                    selected_owner = str(
                        selected_contracts[0].get("skill_name") or skill_name
                    ).strip()
                    allowed_command_skills = {skill_name, selected_owner}
                    if mentioned_skills and not mentioned_skills.issubset(
                        allowed_command_skills
                    ):
                        return _json.dumps(
                            {
                                "status": "blocked",
                                "tool": tool_name,
                                "error": (
                                    "The selected canonical entrypoint does not "
                                    "match its contract-declared implementation "
                                    "Skill. Direct, unrelated-todo, or cross-stage "
                                    "execution is blocked."
                                ),
                                "authoritative_skills": sorted(
                                    authoritative_skills
                                ),
                                "command_skills": sorted(mentioned_skills),
                                "selected_entrypoint": selected_entrypoint,
                                "selected_entrypoint_skill": selected_owner,
                                "retryable": False,
                                "fallback_allowed": False,
                            },
                            ensure_ascii=False,
                        )
                if valid and not any(
                    token in {"--help", "-h"} for token in tokens
                ):
                    if selected_entrypoint == _VECTOR_FRAME_REVIEW_BUILDER_PATH:
                        pending_review = _pending_vector_frame_review_builder_record(
                            state
                        )
                        if pending_review is not None:
                            return _json.dumps(
                                {
                                    "status": "error",
                                    "tool": tool_name,
                                    "error_type": (
                                        "canonical_review_builder_already_succeeded"
                                    ),
                                    "decision_owner": "agent",
                                    "error": (
                                        "The canonical vector-frame review builder "
                                        "already succeeded and no later substantive "
                                        "command changed its artifact revision."
                                    ),
                                    "instruction": (
                                        "Do not rerun the builder. Call "
                                        "request_expert_review with exactly the "
                                        "opaque next_review reference below."
                                    ),
                                    "next_review": {
                                        "tool": "request_expert_review",
                                        "review_type": "vector_frame_review",
                                        "data": {
                                            _TRUSTED_VECTOR_REVIEW_REF_KEY: (
                                                pending_review[
                                                    "review_payload_sha256"
                                                ]
                                            )
                                        },
                                    },
                                    "retryable": True,
                                    "fallback_allowed": False,
                                },
                                ensure_ascii=False,
                            )
                    upstream_result_error = (
                        _canonical_command_upstream_result_violation(
                            entrypoint_contract=selected_contracts[0],
                            tokens=tokens,
                            selected_entrypoint=selected_entrypoint,
                            state=state,
                        )
                    )
                    if upstream_result_error:
                        return upstream_result_error
                    # Authenticated artifact bindings are the security boundary.
                    # Check them before argv-shape repair so substituted,
                    # duplicated, or context-free strict-stage inputs remain a
                    # fail-closed block. Harmless ordering/quoting drift among
                    # already-bound inputs is handled by ``argv_template`` below.
                    _, trusted_input_error = _strict_stage_command_input_bindings(
                        skill_name=skill_name,
                        tokens=tokens,
                        state=state,
                    )
                    if trusted_input_error:
                        return trusted_input_error
                    # ``exact_cli_bindings`` / ``argv_template`` may describe one
                    # workflow phase's authenticated handoff.  Enforce that
                    # phase recipe only while the Todo is in that phase; a
                    # standalone Todo running the same Skill from a user FASTA
                    # keeps the always-on invariants below (option surface,
                    # produced paths, strict-stage security) but is not held to
                    # the phase's approved-artifact/confirmed-host bindings.
                    phase_bindings_apply = _entrypoint_phase_bindings_apply(
                        selected_contracts[0],
                        _current_todo_payload(state),
                    )
                    if phase_bindings_apply:
                        exact_input_error = _canonical_command_exact_input_violation(
                            entrypoint_contract=selected_contracts[0],
                            tokens=tokens,
                            todo=_current_todo_payload(state),
                        )
                        if exact_input_error:
                            return exact_input_error
                    option_surface_error = _canonical_command_option_surface_violation(
                        entrypoint_contract=selected_contracts[0],
                        tokens=tokens,
                    )
                    if option_surface_error:
                        return option_surface_error
                    produced_path_error = _canonical_command_produced_path_violation(
                        entrypoint_contract=selected_contracts[0],
                        tokens=tokens,
                        selected_entrypoint=selected_entrypoint,
                        state=state,
                    )
                    if produced_path_error:
                        return produced_path_error
                    if phase_bindings_apply:
                        argv_template_error = (
                            _canonical_command_argv_template_violation(
                                entrypoint_contract=selected_contracts[0],
                                tokens=tokens,
                                selected_entrypoint=selected_entrypoint,
                                todo=_current_todo_payload(state),
                                state=state,
                            )
                        )
                        if argv_template_error:
                            return argv_template_error
            if valid:
                for lineage_contract in (
                    command_contract.get("lineage_checks") or []
                ):
                    if not isinstance(lineage_contract, Mapping):
                        continue
                    lineage_error = _gene_assembly_codon_command_violation(
                        skill_name=skill_name,
                        command_contract=command_contract,
                        lineage_contract=lineage_contract,
                        selected_entrypoint=selected_entrypoint,
                        tokens=tokens,
                        state=state,
                    )
                    if lineage_error:
                        return lineage_error
                return None
            return _json.dumps(
                {
                    "status": "blocked",
                    "tool": tool_name,
                    "error": (
                        f"{skill_name} accepts only its canonical product "
                        "entrypoint(s) via run_command: "
                        f"{', '.join(allowed_entrypoints)}. "
                        "Shell chaining, copied scripts, legacy compilers, and "
                        "ad-hoc command generation are blocked."
                    ),
                    "skill": skill_name,
                    "allowed_entrypoints": list(allowed_entrypoints),
                    "entrypoints": [
                        {
                            "sandbox_path": entrypoint.get("sandbox_path"),
                            "argv_template": list(
                                entrypoint.get("argv_template") or []
                            ),
                        }
                        for entrypoint in command_contract.get("entrypoints") or []
                        if isinstance(entrypoint, Mapping)
                    ],
                    "execution_contract": command_contract.get("contract_ref"),
                    "instruction": (
                        "Choose exactly one declared canonical sandbox entrypoint "
                        "and copy its argv_template. Do not submit an empty command, "
                        "a legacy path, shell chaining, or an undeclared script."
                    ),
                    "retryable": False,
                    "fallback_allowed": False,
                },
                ensure_ascii=False,
            )
        return None

    if tool_name != "run_code":
        return None

    active_todo = _current_todo_payload(state)
    fallback_contract = load_agent_code_fallback_contract()
    if (
        isinstance(active_todo, Mapping)
        and isinstance(fallback_contract, Mapping)
        and agent_code_fallback_is_active(active_todo, fallback_contract)
    ):
        fallback_error = fallback_run_code_request_error(
            state,
            active_todo,
            tool_input,
            contract=fallback_contract,
        )
        if fallback_error is not None:
            return _json.dumps(
                {
                    "status": "blocked",
                    "tool": tool_name,
                    "error_type": fallback_error,
                    "decision_owner": "system",
                    "error": (
                        "Phase 01 Agent-authored search code is allowed only "
                        "after a typed canonical provider outcome, within the "
                        "declared attempt budget, and with the immutable target, "
                        "output path, result schema, and receipt schema embedded "
                        "in the code request."
                    ),
                    "retryable": False,
                    "fallback_allowed": False,
                },
                ensure_ascii=False,
            )

    for skill_name, command_contract in authoritative_contracts.items():
        if "run_code" in set(command_contract.get("forbidden_tools") or []):
            return _json.dumps(
                {
                    "status": "blocked",
                    "tool": tool_name,
                    "error": (
                        "The active Skill execution contract forbids run_code "
                        "and binds execution to canonical run_command entrypoints."
                    ),
                    "skill": skill_name,
                    "allowed_entrypoints": list(
                        _canonical_entrypoint_paths(command_contract)
                    ),
                    "execution_contract": command_contract.get("contract_ref"),
                    "retryable": False,
                    "fallback_allowed": False,
                },
                ensure_ascii=False,
            )
    return None


_MULTISOURCE_IDENTITY_RESOLVER_PATH = (
    "/home/user/skills/uniprot-search/scripts/resolve_multisource_identity.py"
)
_MULTISOURCE_IDENTITY_RESOLVER_NAME = PurePosixPath(
    _MULTISOURCE_IDENTITY_RESOLVER_PATH
).name
_TRUSTED_SEQUENCE_REVIEW_REF_KEY = "trusted_sequence_review_sha256"
_VECTOR_FRAME_REVIEW_BUILDER_PATH = (
    "/home/user/skills/vector-assembly-design/scripts/"
    "build_vector_frame_review_payload.py"
)
_VECTOR_FRAME_REVIEW_BUILDER_NAME = PurePosixPath(
    _VECTOR_FRAME_REVIEW_BUILDER_PATH
).name
_VECTOR_SEQUENCE_RESOLVER_PATH = (
    "/home/user/skills/vector-sequence-resolution/scripts/"
    "resolve_vector_sequence.py"
)
_VECTOR_SEQUENCE_RESOLVER_NAME = PurePosixPath(
    _VECTOR_SEQUENCE_RESOLVER_PATH
).name
_VECTOR_RECOMMENDER_PATH = (
    "/home/user/skills/vector-recommendation/scripts/recommend_vector.py"
)
_VECTOR_RECOMMENDER_NAME = PurePosixPath(_VECTOR_RECOMMENDER_PATH).name
_VECTOR_JUNCTION_PROPOSER_PATH = (
    "/home/user/skills/vector-assembly-design/scripts/"
    "propose_vector_junction.py"
)
_VECTOR_JUNCTION_PROPOSER_NAME = PurePosixPath(
    _VECTOR_JUNCTION_PROPOSER_PATH
).name
_TRUSTED_VECTOR_REVIEW_REF_KEY = "trusted_vector_review_sha256"
_TRUSTED_CANDIDATE_SET_REVIEW_REF_KEY = (
    "trusted_candidate_set_review_sha256"
)


def _stable_accession(value: Any) -> str:
    accession = str(value or "").strip().upper()
    if re.fullmatch(r".+\.\d+", accession):
        return accession.rsplit(".", 1)[0]
    return accession


def _trusted_sequence_target(state: AgentState) -> tuple[str, str]:
    """Return the immutable target/variant carried by the active Todo."""

    todo = _current_todo_payload(state) or {}
    context = todo.get("context") if isinstance(todo.get("context"), dict) else {}
    target = str(
        context.get("requested_target")
        or context.get("target_variant")
        or context.get("target_gene")
        or context.get("target")
        or ""
    ).strip()
    variant = str(context.get("requested_variant") or "").strip()
    context_target_variant = str(context.get("target_variant") or "").strip()
    if not variant and context_target_variant and context_target_variant != target:
        variant = context_target_variant
    return target, variant


def _is_sequence_candidate_review_boundary(attempt: Any) -> bool:
    """Whether an attempt supersedes an earlier candidate-selection result."""

    if not isinstance(attempt, dict) or str(attempt.get("tool_name") or "") not in {
        "request_expert_review",
        "tool_level_skill_selection_review",
    }:
        return False
    tool_input = attempt.get("tool_input")
    if isinstance(tool_input, dict) and (
        str(tool_input.get("review_type") or "")
        not in ("", "sequence_selection")
    ):
        return False
    if isinstance(tool_input, dict) and sequence_identity_review_has_v3_marker(
        tool_input
    ):
        return False
    return isinstance(attempt.get("skill_selection_record"), dict) or (
        attempt.get("human_review_consumed") is True
    )


def _trusted_sequence_selections(state: AgentState) -> list[dict[str, str]]:
    """Return the latest candidate identifiers recorded by a real review.

    A later review supersedes an earlier choice in the same Todo.  Returning
    every historical selection would let an old accession remain authorized
    after the user deliberately chose a different candidate.
    """

    current_todo = _current_todo_payload(state) or {}
    current_context = (
        current_todo.get("context")
        if isinstance(current_todo.get("context"), Mapping)
        else {}
    )
    authority = current_context.get("selected_identity_authority")
    if (
        current_context.get("sequence_phase_role") == "selected_identity"
        and isinstance(authority, Mapping)
    ):
        candidate_id = str(authority.get("candidate_id") or "").strip()
        accession = str(authority.get("accession") or "").strip()
        sequence_sha256 = str(
            authority.get("sequence_sha256") or ""
        ).strip().lower().removeprefix("sha256:")
        workflow_run_id = str(
            current_todo.get("workflow_run_id")
            or current_context.get("workflow_run_id")
            or ""
        ).strip()
        workflow_instance_id = str(
            current_todo.get("workflow_instance_id")
            or current_context.get("workflow_instance_id")
            or ""
        ).strip()
        if (
            candidate_id
            and accession
            and re.fullmatch(r"[0-9a-f]{64}", sequence_sha256)
            and authority.get("workflow_run_id") == workflow_run_id
            and authority.get("workflow_instance_id") == workflow_instance_id
            and str(authority.get("source_control_todo_id") or "").strip()
            and re.fullmatch(
                r"sha256:[0-9a-f]{64}",
                str(authority.get("source_receipt_sha256") or "").strip().lower(),
            )
        ):
            return [
                {
                    "candidate_id": candidate_id,
                    "accession": accession,
                    "sequence_sha256": sequence_sha256,
                }
            ]

    current_todo_id = str(state.get("current_todo") or "")
    attempts = (
        ((state.get("dbtl_memory") or {}).get("attempts") or {}).get(
            current_todo_id
        )
        or []
    )
    trusted_target, trusted_variant = _trusted_sequence_target(state)
    trusted_effective_variant = trusted_variant or trusted_target
    for attempt in reversed(attempts):
        if not _is_sequence_candidate_review_boundary(attempt):
            continue
        tool_input = attempt.get("tool_input")
        payload = attempt.get("skill_selection_record")
        review_data = (
            tool_input.get("data")
            if isinstance(tool_input, dict)
            and isinstance(tool_input.get("data"), dict)
            else {}
        )
        contract_ref = (
            payload.get("interaction_contract")
            if isinstance(payload, dict)
            and isinstance(payload.get("interaction_contract"), dict)
            else {}
        )
        if not isinstance(payload, dict) or (
            payload.get("status") != "selection_recorded"
            or contract_ref.get("owner_skill") != "uniprot-search"
            or review_data.get("requested_target") != trusted_target
            or str(review_data.get("requested_variant") or "")
            != trusted_effective_variant
            or not re.fullmatch(
                r"[0-9a-f]{64}",
                str(payload.get("review_data_sha256") or ""),
            )
            or hashlib.sha256(
                _json.dumps(
                    review_data,
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                    default=str,
                ).encode("utf-8")
            ).hexdigest()
            != payload.get("review_data_sha256")
        ):
            # A newer candidate-selection response that failed validation, or
            # one recorded for a previous in-place target, revokes the older
            # choice.  Target changes must receive a fresh candidate review.
            return []
        selections: list[dict[str, str]] = []
        for item in payload.get("selected_rows") or []:
            if not isinstance(item, dict):
                continue
            candidate_id = str(item.get("candidate_id") or "").strip()
            accession = str(item.get("accession") or "").strip()
            sequence_sha256 = str(item.get("sequence_sha256") or "").strip().lower()
            if (candidate_id or accession) and re.fullmatch(
                r"[0-9a-f]{64}", sequence_sha256
            ):
                selections.append(
                    {
                        "candidate_id": candidate_id,
                        "accession": accession,
                        "sequence_sha256": sequence_sha256,
                    }
                )
        if selections:
            return selections
        return []
    return []


def _selected_identity_receipt_auto_approval(
    state: AgentState,
    review_input: Any,
) -> dict[str, str] | None:
    """Return receipt evidence for the one safe Phase-01 auto-approval path.

    Candidate-set selection is the human decision for this narrow path.  A
    selected-identity child may therefore materialize the resolver's final V3
    artifact without presenting the same choice again, but only when the live
    child, its persisted candidate-set receipt, and every identity field on
    the resolver card are the *same* selected row.  This deliberately returns
    ``None`` for ordinary V3 reviews: they continue to interrupt (or fail
    closed in the existing V3 binding gate).
    """

    todo = _current_todo_payload(state)
    if not isinstance(todo, Mapping) or not isinstance(review_input, Mapping):
        return None
    context = todo.get("context")
    context = context if isinstance(context, Mapping) else {}
    if (
        _sequence_candidate_phase_role(todo) != "selected_identity"
        or context.get("sequence_resolution_mode") != "selected_identity"
    ):
        return None
    authority = context.get("selected_identity_authority")
    data = review_input.get("data")
    if not isinstance(authority, Mapping) or not isinstance(data, Mapping):
        return None

    # The final resolver card must use the installed final-identity review
    # interaction, not merely share review_type=sequence_selection.
    interaction_binding = data.get("interaction_contract")
    try:
        _manifest, interaction, canonical_binding = load_skill_interaction(
            interaction_binding,
            expected_kind="review",
        )
    except SkillInteractionContractError:
        return None
    if (
        canonical_binding.get("owner_skill") != "uniprot-search"
        or canonical_binding.get("contract_id")
        != "uniprot-search.sequence-identity-review.v1"
        or canonical_binding.get("interaction_id") != "final_identity_approval"
        or interaction.get("review_type") != "sequence_selection"
        or data.get("review_contract_required") is not True
        or data.get("review_contract_id") != canonical_binding["contract_id"]
        or data.get("review_contract") != canonical_binding
    ):
        return None

    def text(value: Any) -> str:
        return str(value or "").strip()

    def digest(value: Any) -> str:
        return text(value).lower().removeprefix("sha256:")

    candidate_id = text(authority.get("candidate_id"))
    accession = text(authority.get("accession"))
    selected_hash = digest(authority.get("sequence_sha256"))
    requested_target = text(authority.get("requested_target"))
    run_id = text(authority.get("workflow_run_id"))
    instance_id = text(authority.get("workflow_instance_id"))
    control_todo_id = text(authority.get("source_control_todo_id"))
    receipt_sha256 = text(authority.get("source_receipt_sha256")).lower()
    if (
        not candidate_id
        or not accession
        or not requested_target
        or not run_id
        or not instance_id
        or not control_todo_id
        or re.fullmatch(r"[0-9a-f]{64}", selected_hash) is None
        or re.fullmatch(r"sha256:[0-9a-f]{64}", receipt_sha256) is None
        or text(todo.get("workflow_run_id")) != run_id
        or text(todo.get("workflow_instance_id")) != instance_id
        or text(todo.get("requested_target")) != requested_target
        or text(context.get("requested_target")) != requested_target
        or text(context.get("selected_sequence_candidate_id")) != candidate_id
        or text(context.get("selected_sequence_accession")) != accession
        or digest(context.get("selected_sequence_sha256")) != selected_hash
    ):
        return None

    controls = [
        item
        for item in state.get("todos") or []
        if isinstance(item, Mapping)
        and text(item.get("id")) == control_todo_id
        and _sequence_candidate_phase_role(item) == "candidate_set_control"
        and text(item.get("workflow_run_id")) == run_id
        and text(item.get("status")) == "done"
    ]
    if len(controls) != 1:
        return None
    receipt = valid_persisted_sequence_candidate_set_receipt(controls[0])
    if (
        receipt is None
        or text(receipt.get("receipt_sha256")).lower() != receipt_sha256
    ):
        return None
    selected_rows = receipt.get("selected_target_identity_set")
    if not isinstance(selected_rows, list) or len(
        [
            row
            for row in selected_rows
            if isinstance(row, Mapping)
            and text(row.get("requested_target")) == requested_target
            and text(row.get("candidate_id")) == candidate_id
            and text(row.get("accession")) == accession
            and digest(row.get("sequence_sha256")) == selected_hash
            and text(row.get("workflow_run_id")) == run_id
            and text(row.get("workflow_instance_id")) == instance_id
        ]
    ) != 1:
        return None

    identity = data.get("sequence_identity")
    source = data.get("source")
    recommended = data.get("recommended_candidate")
    candidates = data.get("candidates")
    selected_sequence = data.get("selected_sequence")
    if (
        not isinstance(identity, Mapping)
        or not isinstance(source, Mapping)
        or not isinstance(recommended, Mapping)
        or not isinstance(candidates, list)
        or not isinstance(selected_sequence, Mapping)
        or text(data.get("requested_target")) != requested_target
        or text(identity.get("requested_target")) != requested_target
        or text(identity.get("source_accession")) != accession
        or digest(identity.get("selected_sequence_sha256")) != selected_hash
        or text(source.get("accession_version") or source.get("accession"))
        != accession
        or digest(selected_sequence.get("sha256")) != selected_hash
        or text(data.get("selected_candidate_id")) != candidate_id
        or text(recommended.get("candidate_id")) != candidate_id
        or text(recommended.get("source_accession") or recommended.get("accession"))
        != accession
        or digest(recommended.get("sequence_sha256")) != selected_hash
    ):
        return None
    matching_candidates = [
        row
        for row in candidates
        if isinstance(row, Mapping)
        and row.get("eligible") is True
        and text(row.get("candidate_id")) == candidate_id
        and text(row.get("source_accession") or row.get("accession")) == accession
        and digest(row.get("sequence_sha256")) == selected_hash
    ]
    if len(matching_candidates) != 1:
        return None
    return {
        "mode": "candidate_set_receipt_linked_auto_materialization",
        "source_receipt_sha256": receipt_sha256,
        "candidate_id": candidate_id,
        # This mapping is copied verbatim into the immutable V3 approval
        # receipt only after every receipt/child/card equality check above has
        # passed.  It records that the synthetic "approved" response below is
        # derived from the candidate-set user action, not a second interaction.
        "approval_provenance": {
            "approval_mode": "candidate_set_receipt_linked_auto_materialization",
            "source_candidate_set_receipt_sha256": receipt_sha256,
            "selected_candidate_id": candidate_id,
            "source_control_todo_id": control_todo_id,
            "workflow_run_id": run_id,
            "workflow_instance_id": instance_id,
            "candidate_accession": accession,
            "candidate_sequence_sha256": "sha256:" + selected_hash,
            "candidate_requested_target": requested_target,
        },
    }


def _command_option_values(tokens: list[str], option: str) -> list[str]:
    values: list[str] = []
    for index, token in enumerate(tokens):
        if token == option and index + 1 < len(tokens):
            values.append(tokens[index + 1])
        elif token.startswith(option + "="):
            values.append(token.split("=", 1)[1])
    return [value for value in values if value]


def _is_direct_identity_resolver_invocation(
    command: str,
    tokens: list[str],
) -> bool:
    """Recognize the one canonical resolver process invocation."""

    if _has_active_shell_control(command):
        return False
    resolver_tokens = [
        token
        for token in tokens
        if PurePosixPath(token).name == _MULTISOURCE_IDENTITY_RESOLVER_NAME
    ]
    script_index = 2 if len(tokens) > 1 and tokens[1] == "-u" else 1
    return (
        len(resolver_tokens) == 1
        and resolver_tokens[0] == _MULTISOURCE_IDENTITY_RESOLVER_PATH
        and bool(tokens)
        and tokens[0] in _STRICT_PYTHON_INTERPRETERS
        and len(tokens) > script_index
        and tokens[script_index] == _MULTISOURCE_IDENTITY_RESOLVER_PATH
        and not any(
            token.endswith(".py")
            and token != _MULTISOURCE_IDENTITY_RESOLVER_PATH
            for token in tokens
        )
    )


def _canonical_identity_resolver_tokens(
    tool_input: Dict[str, Any] | None,
) -> list[str] | None:
    """Return literal argv only for the canonical resolver invocation."""

    raw_command = (tool_input or {}).get("command")
    command = raw_command.strip() if isinstance(raw_command, str) else ""
    if not command or _MULTISOURCE_IDENTITY_RESOLVER_NAME not in command:
        return None
    try:
        tokens = shlex.split(command, comments=True, posix=True)
    except ValueError:
        return None
    return tokens if _is_direct_identity_resolver_invocation(command, tokens) else None


def _canonical_vector_sequence_resolver_tokens(
    tool_input: Dict[str, Any] | None,
) -> list[str] | None:
    """Return argv only for one literal production vector resolver call."""

    raw_command = (tool_input or {}).get("command")
    command = raw_command.strip() if isinstance(raw_command, str) else ""
    if not command or _VECTOR_SEQUENCE_RESOLVER_NAME not in command:
        return None
    try:
        tokens = shlex.split(command, comments=True, posix=True)
    except ValueError:
        return None
    if _has_active_shell_control(command):
        return None
    script_index = 2 if len(tokens) > 1 and tokens[1] == "-u" else 1
    resolver_tokens = [
        token
        for token in tokens
        if PurePosixPath(token).name == _VECTOR_SEQUENCE_RESOLVER_NAME
    ]
    if not (
        len(resolver_tokens) == 1
        and resolver_tokens[0] == _VECTOR_SEQUENCE_RESOLVER_PATH
        and bool(tokens)
        and tokens[0] in _STRICT_PYTHON_INTERPRETERS
        and len(tokens) > script_index
        and tokens[script_index] == _VECTOR_SEQUENCE_RESOLVER_PATH
        and not any(
            token.endswith(".py")
            and token != _VECTOR_SEQUENCE_RESOLVER_PATH
            for token in tokens
        )
    ):
        return None
    return tokens


def _explicit_vector_resolver_argument_error(
    tokens: list[str],
    todo: Any,
) -> str | None:
    """Bind a direct uploaded-vector resolver call to its Todo authority."""

    if not _todo_uses_explicit_exact_vector_artifact(todo):
        return None
    context = (
        todo.get("context")
        if isinstance(todo, Mapping) and isinstance(todo.get("context"), Mapping)
        else {}
    )
    exact_path = str(
        todo.get("exact_vector_artifact_path")
        or context.get("exact_vector_artifact_path")
        or ""
    ).strip()
    if not exact_path or _command_option_values(tokens, "--vector-file") != [
        exact_path
    ]:
        return "explicit_vector_resolver_file_binding_conflict"

    suffix = PurePosixPath(exact_path).suffix.casefold()
    topology_values = _command_option_values(tokens, "--topology")
    receipt = context.get("exact_vector_artifact_receipt")
    receipt = receipt if isinstance(receipt, Mapping) else {}
    topology = receipt.get("topology_decision")
    topology = topology if isinstance(topology, Mapping) else {}
    expected_sha = str(
        todo.get("exact_vector_artifact_sha256")
        or context.get("exact_vector_artifact_sha256")
        or ""
    ).strip().lower()

    if receipt:
        if (
            receipt.get("schema_version") != "verified_vector_upload.v1"
            or receipt.get("source_kind") != "user_upload"
            or receipt.get("verification")
            != "skill_interaction_upload_receipt"
            or str(receipt.get("path") or "").strip() != exact_path
            or str(receipt.get("sha256") or "").strip().lower() != expected_sha
            or topology.get("schema_version")
            != "vector_upload_topology_decision.v1"
            or topology != context.get("exact_vector_topology_decision")
        ):
            return "explicit_vector_upload_receipt_conflict"
        if topology.get("authority") == "user_confirmation":
            if (
                suffix not in _VECTOR_FASTA_SUFFIXES
                or topology.get("topology") != "circular"
                or topology.get("resolver_argument") != "circular"
                or topology_values != ["circular"]
            ):
                return "explicit_vector_topology_argument_conflict"
        elif topology.get("authority") == "embedded_record":
            if (
                suffix not in _VECTOR_EMBEDDED_TOPOLOGY_SUFFIXES
                or topology.get("topology") != "read_from_record"
                or topology.get("resolver_argument") is not None
                or topology_values
            ):
                return "explicit_vector_topology_argument_conflict"
        else:
            return "explicit_vector_topology_decision_invalid"
    elif suffix in _VECTOR_FASTA_SUFFIXES:
        return "explicit_vector_topology_decision_missing"
    elif suffix in _VECTOR_EMBEDDED_TOPOLOGY_SUFFIXES:
        # A current-goal GenBank/SnapGene artifact may enter through preflight;
        # its embedded topology remains authoritative and cannot be overridden.
        if topology_values:
            return "explicit_vector_topology_argument_conflict"
    else:
        return "explicit_vector_upload_format_unsupported"

    if (
        re.fullmatch(r"sha256:[0-9a-f]{64}", expected_sha) is None
        or _command_option_values(tokens, "--expected-file-sha256")
        != [expected_sha]
    ):
        return "explicit_vector_resolver_file_hash_conflict"

    required_isolation_flags = {
        "--no-network",
        "--disable-name-search",
        "--disable-official-provider-catalog",
    }
    if any(tokens.count(option) != 1 for option in required_isolation_flags):
        return "explicit_vector_resolver_provider_isolation_missing"
    alternate_source_options = {
        "--accession",
        "--workspace-artifact",
        "--provider-response",
        "--catalog",
        "--official-provider-catalog",
        "--provider-catalog-record-id",
        "--selected-candidate-id",
    }
    if any(
        option in tokens
        or any(token.startswith(option + "=") for token in tokens)
        for option in alternate_source_options
    ):
        return "explicit_vector_resolver_alternate_source_conflict"

    source_decisions = _command_option_values(tokens, "--output-source-decision")
    if (
        len(source_decisions) != 1
        or not source_decisions[0].startswith("/home/user/bucket/")
        or ".." in PurePosixPath(source_decisions[0]).parts
    ):
        return "explicit_vector_source_decision_output_missing"

    expected_host = str(
        todo.get("confirmed_expression_host")
        or context.get("confirmed_expression_host")
        or todo.get("expression_host")
        or context.get("expression_host")
        or ""
    ).strip()
    from agent_worker.vector_request_context import vector_phase_use_case
    expected_use_case = vector_phase_use_case(todo)
    if (
        not expected_host
        or _command_option_values(tokens, "--expression-host")
        != [expected_host]
        or not expected_use_case
        or _command_option_values(tokens, "--use-case") != [expected_use_case]
    ):
        return "explicit_vector_source_decision_context_conflict"

    if context.get("uploaded_vector_label_is_identity") is False and (
        _command_option_values(tokens, "--requested-vector")
    ):
        return "explicit_vector_obsolete_requested_label_reused"
    return None


def _vector_sequence_resolver_authority_violation(
    *,
    tool_name: str,
    tool_input: Dict[str, Any] | None,
    todo: Any,
) -> str | None:
    """Fail before execution when resolver argv can override upload authority."""

    if tool_name != "run_command" or not _todo_uses_explicit_exact_vector_artifact(
        todo
    ):
        return None
    raw_command = (tool_input or {}).get("command")
    command = raw_command.strip() if isinstance(raw_command, str) else ""
    if _VECTOR_RECOMMENDER_NAME in command:
        return _json.dumps(
            {
                "status": "blocked",
                "tool": tool_name,
                "error_type": "explicit_vector_live_provider_precedence_conflict",
                "decision_owner": "system",
                "error": (
                    "A server-verified uploaded vector already owns sequence "
                    "authority for this Todo; live recommendation/provider "
                    "resolution is not permitted."
                ),
                "instruction": (
                    "Skip vector recommendation and resolve only the exact "
                    "uploaded file with its verified SHA-256, provider isolation "
                    "flags, and vector_source_decision output."
                ),
                "retryable": False,
                "fallback_allowed": False,
            },
            ensure_ascii=False,
        )
    if _VECTOR_SEQUENCE_RESOLVER_NAME not in command:
        return None
    tokens = _canonical_vector_sequence_resolver_tokens(tool_input)
    if tokens is None:
        error_type = "unsafe_explicit_vector_resolver_invocation"
    else:
        error_type = _explicit_vector_resolver_argument_error(tokens, todo)
    if error_type is None:
        return None
    topology_missing = error_type == "explicit_vector_topology_decision_missing"
    return _json.dumps(
        {
            "status": "requires_input" if topology_missing else "blocked",
            "tool": tool_name,
            "error_type": error_type,
            "error": (
                "FASTA does not encode topology. Re-open the exact vector upload "
                "action and explicitly confirm that the selected file is one "
                "complete circular vector record."
                if topology_missing
                else (
                    "The explicit-vector resolver command is not bound to the "
                    "server-verified upload authority and topology decision."
                )
            ),
            "missing_fields": (
                ["vector_topology_confirmation"] if topology_missing else []
            ),
            "decision_owner": "user" if topology_missing else "agent",
            "retryable": not topology_missing,
            "fallback_allowed": topology_missing,
            "instruction": (
                "Use the exact Todo artifact path. For a user-confirmed FASTA, "
                "pass exactly `--topology circular`; for GenBank/SnapGene, omit "
                "`--topology` and validate embedded record metadata. Never reuse "
                "a superseded requested-vector label after a fallback upload."
            ),
        },
        ensure_ascii=False,
    )


def _deterministic_explicit_vector_resolver_invocation(
    state: AgentState,
    *,
    selected_entrypoint: str,
) -> dict[str, Any] | None:
    """Render the provider-isolated resolver argv for a verified upload."""

    if selected_entrypoint != _VECTOR_SEQUENCE_RESOLVER_PATH:
        return None
    todo = _current_todo_payload(state)
    if not _todo_uses_explicit_exact_vector_artifact(todo):
        return None
    assert isinstance(todo, Mapping)
    context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
    exact_path = str(
        todo.get("exact_vector_artifact_path")
        or context.get("exact_vector_artifact_path")
        or ""
    ).strip()
    expected_sha = str(
        todo.get("exact_vector_artifact_sha256")
        or context.get("exact_vector_artifact_sha256")
        or ""
    ).strip().lower()
    expression_host = str(
        todo.get("confirmed_expression_host")
        or context.get("confirmed_expression_host")
        or todo.get("expression_host")
        or context.get("expression_host")
        or ""
    ).strip()
    from agent_worker.vector_request_context import vector_phase_use_case
    use_case = vector_phase_use_case(todo)
    requested_target = str(
        todo.get("requested_target")
        or context.get("requested_target")
        or todo.get("target")
        or context.get("target")
        or "target"
    ).strip()
    if (
        not exact_path.startswith("/home/user/bucket/")
        or ".." in PurePosixPath(exact_path).parts
        or re.fullmatch(r"sha256:[0-9a-f]{64}", expected_sha) is None
        or not expression_host
        or not use_case
    ):
        return None

    scoped_slug = _canonical_todo_scalar(todo, "sequence_output_slug")
    if any(source.get("sequence_output_slug") for source in (todo, context)) and not scoped_slug:
        return None
    slug = scoped_slug or _canonical_filename_slug(requested_target)
    if re.fullmatch(r"[a-z0-9]+(?:[_-][a-z0-9]+)*", slug) is None:
        return None
    tokens = [
        "python3",
        _VECTOR_SEQUENCE_RESOLVER_PATH,
        "--vector-file",
        exact_path,
        "--expected-file-sha256",
        expected_sha,
    ]
    receipt = context.get("exact_vector_artifact_receipt")
    receipt = receipt if isinstance(receipt, Mapping) else {}
    topology = receipt.get("topology_decision")
    topology = topology if isinstance(topology, Mapping) else {}
    if topology.get("authority") == "user_confirmation":
        tokens.extend(["--topology", "circular"])
    tokens.extend(
        [
            "--no-network",
            "--disable-name-search",
            "--disable-official-provider-catalog",
            "--expression-host",
            expression_host,
            "--use-case",
            use_case,
            "--output-source-decision",
            f"/home/user/bucket/{slug}_vector_source_decision.json",
            "--output",
            f"/home/user/bucket/{slug}_resolved_vector.json",
            "--output-fasta",
            f"/home/user/bucket/{slug}_resolved_vector.fasta",
            "--output-candidates",
            f"/home/user/bucket/{slug}_vector_candidates.json",
            "--output-review-payload",
            f"/home/user/bucket/{slug}_vector_selection_review.json",
        ]
    )
    tool_input = {"command": shlex.join(tokens)}
    if (
        _vector_sequence_resolver_authority_violation(
            tool_name="run_command",
            tool_input=tool_input,
            todo=todo,
        )
        is not None
    ):
        return None
    return tool_input


def _canonical_vector_recommender_tokens(
    tool_input: Dict[str, Any] | None,
) -> list[str] | None:
    """Return argv only for one literal production vector recommender call."""

    raw_command = (tool_input or {}).get("command")
    command = raw_command.strip() if isinstance(raw_command, str) else ""
    if not command or _VECTOR_RECOMMENDER_NAME not in command:
        return None
    try:
        tokens = shlex.split(command, comments=True, posix=True)
    except ValueError:
        return None
    if _has_active_shell_control(command):
        return None
    script_index = 2 if len(tokens) > 1 and tokens[1] == "-u" else 1
    recommender_tokens = [
        token
        for token in tokens
        if PurePosixPath(token).name == _VECTOR_RECOMMENDER_NAME
    ]
    if not (
        len(recommender_tokens) == 1
        and recommender_tokens[0] == _VECTOR_RECOMMENDER_PATH
        and bool(tokens)
        and tokens[0] in _STRICT_PYTHON_INTERPRETERS
        and len(tokens) > script_index
        and tokens[script_index] == _VECTOR_RECOMMENDER_PATH
        and not any(
            token.endswith(".py") and token != _VECTOR_RECOMMENDER_PATH
            for token in tokens
        )
    ):
        return None
    return tokens


def _canonical_vector_junction_proposer_tokens(
    tool_input: Dict[str, Any] | None,
) -> list[str] | None:
    """Return argv only for one literal production junction-proposer call."""

    raw_command = (tool_input or {}).get("command")
    command = raw_command.strip() if isinstance(raw_command, str) else ""
    if not command or _VECTOR_JUNCTION_PROPOSER_NAME not in command:
        return None
    try:
        tokens = shlex.split(command, comments=True, posix=True)
    except ValueError:
        return None
    if _has_active_shell_control(command):
        return None
    script_index = 2 if len(tokens) > 1 and tokens[1] == "-u" else 1
    proposer_tokens = [
        token
        for token in tokens
        if PurePosixPath(token).name == _VECTOR_JUNCTION_PROPOSER_NAME
    ]
    if not (
        len(proposer_tokens) == 1
        and proposer_tokens[0] == _VECTOR_JUNCTION_PROPOSER_PATH
        and bool(tokens)
        and tokens[0] in _STRICT_PYTHON_INTERPRETERS
        and len(tokens) > script_index
        and tokens[script_index] == _VECTOR_JUNCTION_PROPOSER_PATH
        and not any(
            token.endswith(".py")
            and token != _VECTOR_JUNCTION_PROPOSER_PATH
            for token in tokens
        )
    ):
        return None
    return tokens


def _is_direct_vector_frame_review_builder_invocation(
    command: str,
    tokens: list[str],
) -> bool:
    """Recognize one literal invocation of the canonical review builder."""

    if _has_active_shell_control(command):
        return False
    builder_tokens = [
        token
        for token in tokens
        if PurePosixPath(token).name == _VECTOR_FRAME_REVIEW_BUILDER_NAME
    ]
    script_index = 2 if len(tokens) > 1 and tokens[1] == "-u" else 1
    return (
        len(builder_tokens) == 1
        and builder_tokens[0] == _VECTOR_FRAME_REVIEW_BUILDER_PATH
        and bool(tokens)
        and tokens[0] in _STRICT_PYTHON_INTERPRETERS
        and len(tokens) > script_index
        and tokens[script_index] == _VECTOR_FRAME_REVIEW_BUILDER_PATH
        and not any(
            token.endswith(".py")
            and token != _VECTOR_FRAME_REVIEW_BUILDER_PATH
            for token in tokens
        )
    )


def _canonical_vector_frame_review_builder_tokens(
    tool_input: Dict[str, Any] | None,
) -> list[str] | None:
    """Return literal argv only for a *fully* canonical review-builder call.

    Merely mentioning the installed script is not enough to establish a
    producer revision.  In particular, older executor retries used the
    recommender/resolver spelling ``--output-review-payload``.  The builder
    does not accept that option (it accepts only ``--output``), but treating
    the malformed retry as a canonical invocation made it the newest producer
    marker and hid an otherwise valid earlier review payload.  Keep the
    recognizer strict so malformed argv can be repaired/rejected without
    invalidating the last valid producer record.
    """

    raw_command = (tool_input or {}).get("command")
    command = raw_command.strip() if isinstance(raw_command, str) else ""
    if not command or _VECTOR_FRAME_REVIEW_BUILDER_NAME not in command:
        return None
    try:
        tokens = shlex.split(command, comments=True, posix=True)
    except ValueError:
        return None
    if not _is_direct_vector_frame_review_builder_invocation(command, tokens):
        return None

    # Keep this local and immutable: this helper is also used while reading
    # persisted checkpoints, where consulting model-authored Todo fields would
    # make the producer identity ambiguous.  These are the exact argparse
    # options in build_vector_frame_review_payload.py and its execution
    # contract; the two authority options are mutually exclusive.
    allowed_options = {
        "--vector-recommendation",
        "--vector-source-decision",
        "--resolved-vector",
        "--junction-proposal",
        "--frame-validation",
        "--vector-design",
        "--assembly-target-fasta",
        "--output",
    }
    supplied_options = [
        token.split("=", 1)[0]
        for token in tokens
        if token.startswith("--")
    ]
    if any(option not in allowed_options for option in supplied_options):
        return None
    if any(supplied_options.count(option) != 1 for option in allowed_options if option in supplied_options):
        return None
    if set(supplied_options).intersection(
        {"--vector-recommendation", "--vector-source-decision"}
    ) not in ({"--vector-recommendation"}, {"--vector-source-decision"}):
        return None
    required_options = {
        "--resolved-vector",
        "--junction-proposal",
        "--frame-validation",
        "--vector-design",
        "--assembly-target-fasta",
        "--output",
    }
    if not required_options.issubset(set(supplied_options)):
        return None
    # All builder options take one path value.  Reject a bare flag, an option
    # used as its value, and an extra positional token before the command can
    # enter the trusted producer timeline.
    try:
        script_index = tokens.index(_VECTOR_FRAME_REVIEW_BUILDER_PATH)
    except ValueError:
        return None
    argv = tokens[script_index + 1 :]
    index = 0
    while index < len(argv):
        option = argv[index]
        if option not in allowed_options or index + 1 >= len(argv):
            return None
        value = argv[index + 1]
        if not value or value.startswith("--"):
            return None
        index += 2
    return tokens


def _vector_frame_review_builder_authority_route(
    tokens: list[str],
) -> tuple[str, str] | None:
    """Return the builder's one literal authority route and artifact path."""

    recommendation = _command_option_values(tokens, "--vector-recommendation")
    source_decision = _command_option_values(tokens, "--vector-source-decision")
    if len(recommendation) == 1 and not source_decision:
        return "autonomous_recommendation", recommendation[0]
    if len(source_decision) == 1 and not recommendation:
        return "explicit_exact_artifact", source_decision[0]
    return None


def _vector_frame_review_builder_matches_todo(
    tokens: list[str],
    todo: Any,
) -> bool:
    authority = _vector_frame_review_builder_authority_route(tokens)
    return bool(
        authority is not None
        and authority[0] == _todo_vector_authority_route(todo)
    )


def _resolver_selection_violation(
    *,
    tool_name: str,
    tool_input: Dict[str, Any] | None,
    state: AgentState,
) -> str | None:
    """Block model-invented resolver selections before command execution."""

    if tool_name != "run_command":
        return None
    raw_command = (tool_input or {}).get("command")
    command = raw_command.strip() if isinstance(raw_command, str) else ""
    if _MULTISOURCE_IDENTITY_RESOLVER_NAME not in command:
        return None

    def unsafe_invocation(
        reason: str,
        *,
        agent_repairable: bool = False,
        **details: Any,
    ) -> str:
        return _json.dumps(
            {
                "status": "blocked",
                "tool": tool_name,
                "error_type": "unsafe_identity_resolver_invocation",
                "error": reason,
                "decision_owner": "agent" if agent_repairable else "runtime",
                **details,
                "retryable": agent_repairable,
                "fallback_allowed": False,
            },
            ensure_ascii=False,
        )

    # The command is parsed and authorized as argv but executed by a shell.
    # Do not let expansion/eval/control syntax manufacture a selected option
    # or identifier that the trusted-selection comparison never observed.
    if _has_active_shell_control(command):
        return unsafe_invocation(
            "The canonical identity resolver must be invoked as literal argv "
            "without shell expansion or control metacharacters."
        )
    try:
        tokens = shlex.split(command, comments=True, posix=True)
    except ValueError as exc:
        return unsafe_invocation(
            "The canonical identity resolver command could not be parsed safely.",
            agent_repairable=True,
            parse_error=str(exc),
        )
    resolver_tokens = [
        token
        for token in tokens
        if PurePosixPath(token).name == _MULTISOURCE_IDENTITY_RESOLVER_NAME
    ]
    direct_invocation = _is_direct_identity_resolver_invocation(command, tokens)
    if not direct_invocation:
        return unsafe_invocation(
            "Invoke the canonical identity resolver directly and exactly once "
            "as `python3 /home/user/skills/uniprot-search/scripts/"
            "resolve_multisource_identity.py ...`; relative paths, alternate "
            "same-name scripts, wrappers, eval, env prefixes, and python -c "
            "are not allowed.",
            agent_repairable=True,
            resolver_token_count=len(resolver_tokens),
            expected_entrypoint=_MULTISOURCE_IDENTITY_RESOLVER_PATH,
        )

    supported_selection_options = {
        "--selected-accession",
        "--selected-candidate-id",
    }
    unknown_selection_options = sorted(
        {
            token.split("=", 1)[0]
            for token in tokens
            if token.startswith("--selected")
            and token.split("=", 1)[0] not in supported_selection_options
        }
    )
    if unknown_selection_options:
        return unsafe_invocation(
            "Abbreviated or unknown selected-candidate options are not allowed; "
            "use the exact canonical option name.",
            invalid_options=unknown_selection_options,
        )

    if "--help" in tokens or "-h" in tokens:
        return None

    requested_targets = [
        *_command_option_values(tokens, "--requested-target"),
        *_command_option_values(tokens, "--target"),
    ]
    requested_variants = [
        *_command_option_values(tokens, "--requested-variant"),
        *_command_option_values(tokens, "--variant"),
    ]
    trusted_target, trusted_variant = _trusted_sequence_target(state)
    if not trusted_target:
        return unsafe_invocation(
            "The active Todo has no trusted requested_target binding; rebuild "
            "the sequence-search Todo before invoking the identity resolver.",
            requested_targets=requested_targets,
        )
    if len(requested_targets) != 1 or requested_targets[0] != trusted_target:
        return unsafe_invocation(
            "The resolver --requested-target must exactly match the immutable "
            "target carried by the active Todo.",
            agent_repairable=True,
            expected_requested_target=trusted_target,
            requested_targets=requested_targets,
        )
    if trusted_variant:
        variant_matches = requested_variants == [trusted_variant]
        expected_variants = [trusted_variant]
    else:
        variant_matches = not requested_variants or requested_variants == [trusted_target]
        expected_variants = [trusted_target]
    if not variant_matches:
        return unsafe_invocation(
            "The resolver --requested-variant must match the active Todo target "
            "and cannot be repurposed as a candidate selector.",
            agent_repairable=True,
            expected_requested_variants=expected_variants,
            requested_variants=requested_variants,
        )

    accessions = _command_option_values(tokens, "--selected-accession")
    candidate_ids = _command_option_values(tokens, "--selected-candidate-id")
    if not accessions and not candidate_ids:
        return None

    trusted = _trusted_sequence_selections(state)

    def selection_matches(item: dict[str, str]) -> bool:
        accession_matches = not accessions or all(
            _stable_accession(value) == _stable_accession(item.get("accession"))
            for value in accessions
        )
        candidate_matches = not candidate_ids or all(
            value == item.get("candidate_id") for value in candidate_ids
        )
        return accession_matches and candidate_matches

    if trusted and any(selection_matches(item) for item in trusted):
        return None

    return _json.dumps(
        {
            "status": "blocked",
            "tool": tool_name,
            "error_type": "untrusted_sequence_candidate_selection",
            "error": (
                "The identity resolver cannot use --selected-accession or "
                "--selected-candidate-id until the exact identifier was "
                "recorded by a sequence_selection review response. Generate "
                "the unselected candidate review first, or use the identifier "
                "from the trusted selection_recorded result."
            ),
            "requested_accessions": accessions,
            "requested_candidate_ids": candidate_ids,
            "retryable": False,
            "fallback_allowed": False,
        },
        ensure_ascii=False,
    )


def _truncate_tool_output(
    text: str,
    *,
    max_chars: int,
    preserve_tail: bool = False,
) -> str:
    """Trim oversized tool output before reinjecting it into LLM context."""

    if len(text) <= max_chars:
        return text

    omitted = len(text) - max_chars
    if preserve_tail and max_chars > 600:
        head = int(max_chars * 0.75)
        tail = max_chars - head
        return (
            f"{text[:head]}\n"
            f"... (truncated {omitted} chars) ...\n"
            f"{text[-tail:]}"
        )

    return f"{text[:max_chars]}\n... (truncated {omitted} chars)"


def _short_reason(reason: str, max_chars: int = 500) -> str:
    reason = reason.strip()
    if len(reason) <= max_chars:
        return reason
    return f"{reason[:max_chars]}..."


def _tool_call_id(run_item: Dict[str, Any]) -> str:
    return str(run_item.get("id") or run_item.get("name") or "unknown_tool")


def _parse_structured_value(value: Any) -> Any | None:
    """Best-effort parse for tool outputs serialized as JSON or Python repr."""

    if isinstance(value, (dict, list)):
        return value
    if not isinstance(value, str):
        return None

    text = value.strip()
    if not text or text[0] not in "{[":
        return None

    try:
        return _json.loads(text)
    except Exception:
        pass

    try:
        return ast.literal_eval(text)
    except Exception:
        return None


def _embedded_structured_values(text: str) -> list[Any]:
    """Parse complete JSON values printed on their own output lines.

    Tool scripts commonly print a short log/banner before their final JSON.  A
    raw ``json.loads(stdout)`` therefore misses the authoritative result.  We
    deliberately require the candidate to start at a line boundary and to
    consume the rest of its ending line.  That keeps snippets such as
    ``print({"status": "fail"})`` from being mistaken for an executed result.
    """

    parsed = _parse_structured_value(text)
    if parsed is not None:
        return [parsed]

    decoder = _json.JSONDecoder()
    values: list[Any] = []
    seen_ranges: set[tuple[int, int]] = set()
    for match in re.finditer(r"^[ \t]*(?=[\[{])", text, re.MULTILINE):
        start = match.end()
        try:
            value, end = decoder.raw_decode(text, start)
        except (TypeError, ValueError, _json.JSONDecodeError):
            continue
        line_end = text.find("\n", end)
        if line_end < 0:
            line_end = len(text)
        if text[end:line_end].strip():
            continue
        value_range = (start, end)
        if value_range not in seen_ranges:
            seen_ranges.add(value_range)
            values.append(value)
    return values


def _iter_tool_payloads(value: Any, *, depth: int = 0):
    """Yield structured result payloads, excluding command/source inputs."""

    if depth > 6:
        return
    if isinstance(value, str):
        for parsed in _embedded_structured_values(value):
            yield from _iter_tool_payloads(parsed, depth=depth + 1)
        return
    if isinstance(value, dict):
        yield value
        for key in _TOOL_OUTPUT_NESTED_KEYS:
            if key in value:
                yield from _iter_tool_payloads(value[key], depth=depth + 1)
        return
    if isinstance(value, list):
        for item in value:
            yield from _iter_tool_payloads(item, depth=depth + 1)


def _sequence_identity_next_review(
    value: Any,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Return one producer-bound resolver success and its final review.

    A canonical resolver success is trusted only when the producer declares
    the complete four-file sequence bundle with strict SHA-256 references.
    The refs must bind the same paths exposed through both ``output_files``
    and the immutable review card.  This lets review-integrity persist the
    producer's own artifact identities instead of reconstructing lineage from
    path-only output metadata.
    """

    successes = [
        payload
        for payload in _iter_tool_payloads(value)
        if str(payload.get("status") or "").strip().lower() == "success"
        and isinstance(payload.get("next_review"), dict)
    ]
    if len(successes) != 1:
        return None
    payload = successes[0]
    next_review = payload["next_review"]
    if (
        next_review.get("tool") != "request_expert_review"
        or next_review.get("review_type") != "sequence_selection"
        or not isinstance(next_review.get("data"), dict)
    ):
        return None

    data = next_review["data"]
    output_files = payload.get("output_files")
    review_artifacts = data.get("artifacts")
    identity = data.get("sequence_identity")
    output_artifacts = payload.get("output_artifacts")
    if (
        not isinstance(output_files, Mapping)
        or not isinstance(review_artifacts, Mapping)
        or not isinstance(identity, Mapping)
        or not isinstance(output_artifacts, list)
        or len(output_artifacts) != 4
    ):
        return None

    required_roles = {
        "sequence_identity": "identity",
        "sequence_candidates": "candidates",
        "sequence_review_payload": "review_payload",
        "reference_fasta": "fasta",
    }
    refs_by_role: dict[str, list[Mapping[str, Any]]] = {}
    for artifact in output_artifacts:
        if not isinstance(artifact, Mapping):
            return None
        role = str(artifact.get("role") or "").strip()
        refs_by_role.setdefault(role, []).append(artifact)
    if set(refs_by_role) != set(required_roles) or any(
        len(refs) != 1 for refs in refs_by_role.values()
    ):
        return None

    normalized_paths: set[str] = set()
    for role, output_key in required_roles.items():
        ref = refs_by_role[role][0]
        digest = str(ref.get("sha256") or "").strip().lower()
        ref_path = _sandbox_workspace_path(str(ref.get("path") or ""))
        output_path = _sandbox_workspace_path(str(output_files.get(output_key) or ""))
        review_path = _sandbox_workspace_path(
            str(review_artifacts.get(output_key) or "")
        )
        if (
            re.fullmatch(r"sha256:[0-9a-f]{64}", digest) is None
            or not ref_path
            or ref_path != output_path
            or ref_path != review_path
            or ref_path in normalized_paths
        ):
            return None
        # Each semantic role must point to its own file.  Without this check a
        # malformed producer can reuse one path/digest for two roles; later
        # evidence de-duplication then silently drops a role and makes the
        # sequence lineage appear complete when it is not.
        normalized_paths.add(ref_path)

    identity_digest = str(identity.get("artifact_sha256") or "").strip().lower()
    if re.fullmatch(r"(?:sha256:)?[0-9a-f]{64}", identity_digest) is None:
        return None
    identity_digest = "sha256:" + identity_digest.removeprefix("sha256:")
    if (
        str(refs_by_role["sequence_identity"][0].get("sha256") or "")
        .strip()
        .lower()
        != identity_digest
    ):
        return None
    return payload, next_review


def _vector_frame_review_producer_record(
    value: Any,
) -> dict[str, Any] | None:
    """Validate one builder-authored vector-frame review and its file binding.

    The builder stdout remains the authoritative, complete payload in worker
    state.  This compact record is only an index used to transport an opaque
    digest through the executor without truncating or reconstructing the card.
    """

    if _tool_failure_reason(value, tool_name="run_command") is not None:
        return None
    producers = [
        payload
        for payload in _iter_tool_payloads(value)
        if str(payload.get("status") or "").strip().lower()
        in {"requires_review", "success"}
        and "review_payload" in payload
        and "output_artifacts" in payload
    ]
    if len(producers) != 1:
        return None
    producer = producers[0]
    review_payload = producer.get("review_payload")
    if (
        not isinstance(review_payload, dict)
        or str(review_payload.get("review_type") or "").strip().lower()
        != "vector_frame_review"
        or not isinstance(review_payload.get("data"), dict)
        or not isinstance(review_payload.get("options"), list)
    ):
        return None

    output_artifacts = producer.get("output_artifacts")
    if not isinstance(output_artifacts, list):
        return None
    review_artifacts = [
        item
        for item in output_artifacts
        if isinstance(item, Mapping)
        and str(item.get("role") or "").strip().lower()
        == "vector_frame_review_payload"
    ]
    if len(review_artifacts) != 1:
        return None
    artifact = review_artifacts[0]
    path = str(artifact.get("path") or "").strip()
    file_sha256 = str(artifact.get("sha256") or "").strip().lower()
    payload_sha256 = str(artifact.get("payload_sha256") or "").strip().lower()
    if (
        not path
        or ".." in PurePosixPath(path).parts
        or not _STRICT_RUNTIME_ARTIFACT_SHA256_RE.fullmatch(file_sha256)
        or not _STRICT_RUNTIME_ARTIFACT_SHA256_RE.fullmatch(payload_sha256)
        or _semantic_review_payload_sha256(review_payload) != payload_sha256
    ):
        return None
    output_files = producer.get("output_files")
    if isinstance(output_files, Mapping):
        declared_path = str(output_files.get("review_payload") or "").strip()
        if declared_path and declared_path != path:
            return None

    return {
        "status": "review_ready",
        "review_type": "vector_frame_review",
        "review_payload_sha256": payload_sha256.removeprefix("sha256:"),
        "review_payload": copy.deepcopy(review_payload),
        "review_artifact": {
            "role": "vector_frame_review_payload",
            "path": path,
            "sha256": file_sha256,
            "payload_sha256": payload_sha256,
        },
        "output_artifacts": copy.deepcopy(output_artifacts),
        "summary": producer.get("summary") or review_payload.get("summary"),
    }


def _payload_status(payload: dict[str, Any]) -> str | None:
    approved = payload.get("approved")
    if isinstance(approved, bool):
        return "pass" if approved else "requires_review"

    status = payload.get("status") or payload.get("result_status")
    if isinstance(status, str) and status.strip():
        return status.strip().lower()

    for key in ("success", "ok"):
        flag = payload.get(key)
        if isinstance(flag, bool):
            return "success" if flag else "failed"
    return None


def _exit_code(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


_SKILL_OUTCOME_TRANSITION_KEY = "_skill_outcome_transition"


def _recorded_skill_outcome_transition(
    run_item: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Return a transition already matched against the active Skill set."""

    value = run_item.get(_SKILL_OUTCOME_TRANSITION_KEY)
    return dict(value) if isinstance(value, Mapping) else None


def _match_active_skill_outcome_transition(
    state: AgentState | None,
    run_item: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Match structured output only through contracts assigned to this Todo."""

    if state is None:
        return None
    return match_skill_outcome_transition(_current_todo_skills(state), run_item)


def _skill_outcome_effect(
    run_item: Mapping[str, Any],
    field: str,
) -> Any:
    transition = _recorded_skill_outcome_transition(run_item)
    effects = transition.get("effects") if isinstance(transition, Mapping) else None
    return effects.get(field) if isinstance(effects, Mapping) else None


def _skill_outcome_guidance_message(
    run_item: Mapping[str, Any],
) -> HumanMessage | None:
    """Render internal executor steering from the exact Skill declaration."""

    transition = _recorded_skill_outcome_transition(run_item)
    if not transition:
        return None
    instruction = str(transition.get("executor_instruction") or "").strip()
    if not instruction:
        return None
    contract_ref = transition.get("contract_ref")
    recovery_skills = [
        str(item)
        for item in (transition.get("recovery_skills") or [])
        if str(item).strip()
    ]
    payload = {
        "schema_version": "skill_outcome_transition.v1",
        "status": "recovery_required",
        "transition_id": transition.get("id"),
        "owner_skill": transition.get("owner_skill"),
        "recovery_skills": recovery_skills,
        "executor_instruction": instruction,
        "contract_ref": dict(contract_ref) if isinstance(contract_ref, Mapping) else None,
    }
    return HumanMessage(content=_json.dumps(payload, ensure_ascii=False))


def _payload_failure_reason(payload: dict[str, Any]) -> str | None:
    status = _payload_status(payload)
    # A skipped payload is not automatically a pass. Contradictory result
    # statuses or false success flags remain failures; any Skill-authorized
    # recovery disposition is applied later against its typed outcome contract.
    raw_status = str(payload.get("status") or "").strip().lower()
    if raw_status == "skipped":
        result_status = str(payload.get("result_status") or "").strip().lower()
        if result_status in _FAILED_STATUS_VALUES:
            detail = payload.get("error") or payload.get("reason") or ""
            return _short_reason(
                f"result_status={result_status}; {detail}".strip("; ")
            )
        for flag_name in ("success", "ok"):
            if payload.get(flag_name) is False:
                detail = payload.get("error") or payload.get("reason") or ""
                return _short_reason(
                    f"{flag_name}=false; {detail}".strip("; ")
                )

    if status in _FAILED_STATUS_VALUES:
        detail = (
            payload.get("error")
            or payload.get("stderr")
            or payload.get("reason")
            or payload.get("message")
            or ""
        )
        return _short_reason(f"status={status}; {detail}".strip("; "))

    exit_code = _exit_code(payload.get("exit_code"))
    if exit_code not in (None, 0):
        detail = (
            payload.get("stderr")
            or payload.get("error")
            or payload.get("stdout")
            or ""
        )
        return _short_reason(f"exit_code={exit_code}; {detail}".strip("; "))

    error = payload.get("error")
    if error:
        return _short_reason(str(error))
    return None


def _tool_failure_reason(
    observation: Any,
    *,
    tool_name: str | None = None,
) -> str | None:
    """Classify a tool result using one deterministic precedence order.

    Transport/outer execution errors beat nested statuses. Among nested
    payloads an explicit failure beats an explicit success. Free text is never
    interpreted as failure evidence: executable tools expose structured exit,
    status, and error fields, while Skill-specific recoveries are declared by
    versioned outcome contracts.
    """

    # ``read_skill_file`` returns the document body as a raw string.  JSON
    # examples inside that body are instructions, not executed tool results;
    # interpreting a standalone ``{"status": "failed"}`` example as the
    # read operation's status recreates the false-error cascade this classifier
    # is meant to prevent.  The control-plane reader has one explicit error
    # contract, so classify that boundary before inspecting payload-shaped text.
    if tool_name == "read_skill_file" and isinstance(observation, str):
        stripped = observation.lstrip()
        if stripped.startswith("Error:"):
            return _short_reason(stripped)
        internal_payload = _parse_structured_value(stripped)
        if (
            isinstance(internal_payload, dict)
            and (
                internal_payload.get("circuit_breaker") is True
                or internal_payload.get("error_contract")
                == "stateful_tool_input_validation.v1"
            )
        ):
            return _payload_failure_reason(internal_payload)
        return None

    root = _parse_structured_value(observation)
    if root is None:
        root = observation

    # An outer command result is authoritative even if stdout happens to carry
    # a stale or contradictory success payload.
    if isinstance(root, dict):
        outer_exit = _exit_code(root.get("exit_code"))
        if outer_exit not in (None, 0):
            detail = root.get("stderr") or root.get("error") or root.get("stdout") or ""
            return _short_reason(f"exit_code={outer_exit}; {detail}".strip("; "))
        if root.get("error"):
            return _short_reason(str(root["error"]))

    payloads = list(_iter_tool_payloads(root))
    for payload in payloads:
        reason = _payload_failure_reason(payload)
        if reason:
            return reason

    if any(_payload_status(payload) in _PASS_STATUS_VALUES for payload in payloads):
        return None

    return None


def _has_explicit_false_flag(value: Any, keys: set[str]) -> bool:
    """Recursively detect structured `key=false` flags in tool output."""

    payload = _parse_structured_value(value)
    if payload is not None and payload is not value:
        return _has_explicit_false_flag(payload, keys)

    if isinstance(value, dict):
        for key, item in value.items():
            if key in keys and item is False:
                return True
            if isinstance(item, (dict, list, str)) and _has_explicit_false_flag(item, keys):
                return True
        return False

    if isinstance(value, list):
        return any(_has_explicit_false_flag(item, keys) for item in value)

    return False


def _non_retryable_tool_message(
    run_item: Dict[str, Any],
    *,
    state: AgentState | None = None,
    todo: Any = None,
) -> HumanMessage | None:
    """Return a steering message when a tool declares retries/fallbacks unsafe."""

    output = run_item.get("output")
    status_payload = _find_status_payload(output) or {}
    if state is not None and _terminal_vector_source_fallback_is_runtime_bound(
        state,
        status_payload,
        todo,
    ):
        return None
    if not _has_explicit_false_flag(output, {"retryable", "fallback_allowed"}):
        return None

    return HumanMessage(
        content=(
            "Runtime guard: the previous tool output declared retryable=false "
            "or fallback_allowed=false. Do not retry the same script/endpoint "
            "with curl, wget, no-check-certificate, or hand-written requests. "
            "Classify this as a non-retryable external dependency/environment "
            "failure unless a different, evidence-preserving data source is "
            "available. Request expert/user review or retry later after the "
            "environment is fixed."
        )
    )


def _tool_message_content(
    tool_name: str,
    observation: Any,
    *,
    tool_input: Dict[str, Any] | None = None,
    trusted_sequence_review_sha256: str | None = None,
    tool_failed: bool = False,
) -> str:
    if tool_name in {"inspect_uploaded_inputs", "read_uploaded_input_facts"}:
        from agent_worker.uploaded_input_facts import executor_projection
        return executor_projection(observation)
    if (
        tool_name == "run_command"
        and _canonical_vector_frame_review_builder_tokens(tool_input) is not None
    ):
        producer_record = _vector_frame_review_producer_record(observation)
        if producer_record is not None:
            # The full review and every artifact binding remain in the stored
            # run output.  The executor only carries this closed digest shape;
            # tools_node restores the exact builder-authored card immediately
            # before the review boundary.
            return _json.dumps(
                {
                    "status": "success",
                    "summary": producer_record.get("summary"),
                    "next_review": {
                        "tool": "request_expert_review",
                        "review_type": "vector_frame_review",
                        "data": {
                            _TRUSTED_VECTOR_REVIEW_REF_KEY: producer_record[
                                "review_payload_sha256"
                            ],
                        },
                        "instruction": (
                            "Pass this opaque next_review.data reference "
                            "unchanged. The worker will restore and verify the "
                            "complete builder-authored vector-frame review."
                        ),
                    },
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
    if (
        tool_name == "run_command"
        and _canonical_identity_resolver_tokens(tool_input) is not None
    ):
        resolved_review = _sequence_identity_next_review(observation)
        if resolved_review is not None:
            success_payload, next_review = resolved_review
            review_input = {
                "review_type": "sequence_selection",
                "data": next_review["data"],
            }
            try:
                review_sha256 = sequence_identity_review_data_sha256(review_input)
            except SequenceIdentityApprovalError:
                pass
            else:
                if trusted_sequence_review_sha256 != review_sha256:
                    # Never hand the executor an opaque reference that the
                    # worker cannot hydrate from a ready, target-bound resolver
                    # receipt. Previously this formatter minted a digest from
                    # stdout alone while the DBTL recorder independently
                    # rejected the same payload. The executor then received an
                    # impossible instruction and retried until its budget was
                    # exhausted.
                    return _json.dumps(
                        {
                            "status": "invalid_sequence_identity_resolver_review",
                            "error_type": "trusted_sequence_review_not_ready",
                            "summary": success_payload.get("summary"),
                            "retryable": False,
                            "fallback_allowed": False,
                            "instruction": (
                                "Do not call request_expert_review with an opaque "
                                "reference or reconstruct the review payload. The "
                                "worker did not create a resolvable trusted receipt "
                                "for this resolver result; change the deterministic "
                                "source/selection evidence before rerunning it."
                            ),
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                # The full candidate/evidence card commonly exceeds both this
                # node's 10k tool-message limit and todo_agent's 4k history
                # limit.  Give the executor a small opaque reference instead
                # of asking it to echo tens of kilobytes.  Worker state keeps
                # the original output and resolves the reference before review.
                return _json.dumps(
                    {
                        "status": "success",
                        "summary": success_payload.get("summary"),
                        "next_review": {
                            "tool": "request_expert_review",
                            "review_type": "sequence_selection",
                            "data": {
                                _TRUSTED_SEQUENCE_REVIEW_REF_KEY: review_sha256,
                            },
                            "instruction": (
                                "Pass this opaque next_review.data reference "
                                "unchanged. The worker will restore and verify "
                                "the complete resolver review payload."
                            ),
                        },
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
    observation_str = str(observation)
    check = None if tool_failed else compare_observation(tool_input, observation)
    if check is not None:
        # Lead with the comparison so truncating a long document keeps the discrepancy visible.
        return observation_summary(check) + "\nTool return:\n" + _truncate_tool_output(observation_str, max_chars=10000)
    if tool_name == "read_skill_file":
        return _truncate_tool_output(
            observation_str,
            max_chars=4000,
            preserve_tail=True,
        )
    if tool_name == "read_document_parse_file":
        return _truncate_tool_output(observation_str, max_chars=30000)
    return _truncate_tool_output(observation_str, max_chars=10000)


def _finalize_tool_run(
    run_item: Dict[str, Any],
    observation: Any,
    *,
    state: AgentState | None = None,
) -> tuple[ToolMessage, str | None]:
    run_item["output"] = observation
    run_item.pop(_SKILL_OUTCOME_TRANSITION_KEY, None)
    outcome_contract_error: str | None = None
    try:
        outcome_transition = _match_active_skill_outcome_transition(state, run_item)
    except SkillOutcomeContractError as exc:
        outcome_transition = None
        outcome_contract_error = f"skill_outcome_contract_error:{exc}"
    if outcome_transition is not None:
        run_item[_SKILL_OUTCOME_TRANSITION_KEY] = outcome_transition

    failure_reason = outcome_contract_error or _tool_failure_reason(
        observation,
        tool_name=str(run_item.get("name") or ""),
    )
    if (
        outcome_contract_error is None
        and outcome_transition is not None
        and _skill_outcome_effect(run_item, "failure_disposition")
        in {"continue", "recover"}
    ):
        failure_reason = None
    run_item["status"] = "error" if failure_reason else "done"
    run_item["error"] = failure_reason

    trusted_sequence_review_sha256: str | None = None
    if state is not None:
        trusted_review_record = _sequence_review_record_for_resolver_run(
            state,
            run_item,
        )
        if (
            isinstance(trusted_review_record, dict)
            and trusted_review_record.get("status") == "review_ready"
        ):
            trusted_sequence_review_sha256 = str(
                trusted_review_record.get("review_data_sha256") or ""
            ).strip().lower()

    return (
        ToolMessage(
            content=_tool_message_content(
                run_item["name"],
                observation,
                tool_input=(
                    run_item.get("input")
                    if isinstance(run_item.get("input"), dict)
                    else None
                ),
                trusted_sequence_review_sha256=trusted_sequence_review_sha256,
                tool_failed=bool(failure_reason),
            ),
            tool_call_id=_tool_call_id(run_item),
            status="error" if failure_reason else "success",
            additional_kwargs=(
                {"structured_upload_evidence": True}
                if run_item["name"] in {"inspect_uploaded_inputs", "read_uploaded_input_facts"}
                else {}
            ),
        ),
        failure_reason,
    )


def _skip_tool_run(run_item: Dict[str, Any], reason: str) -> ToolMessage:
    output = _json.dumps(
        {
            "status": "error",
            "tool": run_item.get("name"),
            "error": reason,
        },
        ensure_ascii=False,
    )
    run_item["output"] = output
    run_item["status"] = "error"
    run_item["error"] = reason
    return ToolMessage(
        content=output,
        tool_call_id=_tool_call_id(run_item),
        status="error",
    )


def _tool_dependency_refs(run_item: Dict[str, Any]) -> list[str]:
    """Return explicit same-step dependency ids/names for a tool call."""

    raw = run_item.get("depends_on")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple, set)):
        return []
    refs: list[str] = []
    for item in raw:
        ref = str(item or "").strip()
        if ref and ref not in refs:
            refs.append(ref)
    return refs


def _tool_dependency_topology_error(
    tool_runs: list[Dict[str, Any]],
) -> str | None:
    """Validate every same-step dependency before any tool can execute.

    Tool-call ids are authoritative. A name may be used only when no id has
    that value and the name identifies exactly one call. Dependencies must
    point strictly backwards in the current step; missing, ambiguous, self,
    and forward references make the whole batch unsafe to execute.
    """

    ids: dict[str, list[int]] = {}
    names: dict[str, list[int]] = {}
    for index, run_item in enumerate(tool_runs):
        call_id = str(run_item.get("id") or "").strip()
        name = str(run_item.get("name") or "").strip()
        if call_id:
            ids.setdefault(call_id, []).append(index)
        if name:
            names.setdefault(name, []).append(index)

    for index, run_item in enumerate(tool_runs):
        raw_dependencies = run_item.get("depends_on")
        if raw_dependencies is None:
            continue
        if not isinstance(raw_dependencies, (str, list, tuple, set)):
            return (
                "Invalid tool dependency topology: depends_on must be a "
                f"string or list of references (tool index {index})."
            )
        raw_items = (
            [raw_dependencies]
            if isinstance(raw_dependencies, str)
            else list(raw_dependencies)
        )
        if any(not str(item or "").strip() for item in raw_items):
            return (
                "Invalid tool dependency topology: empty dependency reference "
                f"(tool index {index})."
            )
        for dependency in _tool_dependency_refs(run_item):
            id_matches = ids.get(dependency, [])
            if id_matches:
                if len(id_matches) != 1:
                    return (
                        "Invalid tool dependency topology: ambiguous tool-call "
                        f"id reference {dependency!r} (tool index {index})."
                    )
                target_index = id_matches[0]
            else:
                name_matches = names.get(dependency, [])
                if not name_matches:
                    return (
                        "Invalid tool dependency topology: missing dependency "
                        f"reference {dependency!r} (tool index {index})."
                    )
                if len(name_matches) != 1:
                    return (
                        "Invalid tool dependency topology: ambiguous tool-name "
                        f"reference {dependency!r} (tool index {index})."
                    )
                target_index = name_matches[0]

            if target_index == index:
                return (
                    "Invalid tool dependency topology: self dependency "
                    f"{dependency!r} (tool index {index})."
                )
            if target_index > index:
                return (
                    "Invalid tool dependency topology: forward dependency "
                    f"{dependency!r} (tool index {index}, target index "
                    f"{target_index})."
                )
    return None


def _failed_dependency_reason(
    run_item: Dict[str, Any],
    failures: dict[str, tuple[str, str]],
) -> str | None:
    for dependency in _tool_dependency_refs(run_item):
        failed = failures.get(dependency)
        if failed is None:
            continue
        failed_name, reason = failed
        return (
            "Skipped because declared dependency tool failed: "
            f"{failed_name} - {reason}"
        )
    return None


def _record_dependency_failure(
    failures: dict[str, tuple[str, str]],
    run_item: Dict[str, Any],
    reason: str,
) -> None:
    name = str(run_item.get("name") or "unknown_tool")
    for ref in (run_item.get("id"), name):
        normalized = str(ref or "").strip()
        if normalized:
            failures[normalized] = (name, reason)


def _prior_dependency_failures(
    tool_runs: list[Dict[str, Any]],
    *,
    before_index: int,
) -> dict[str, tuple[str, str]]:
    """Seed dependency failures from terminal calls before a resumed batch."""

    failures: dict[str, tuple[str, str]] = {}
    for run_item in tool_runs[:before_index]:
        if run_item.get("status") != "error":
            continue
        reason = str(run_item.get("error") or "").strip()
        if not reason:
            reason = _tool_failure_reason(
                run_item.get("output"),
                tool_name=str(run_item.get("name") or ""),
            ) or "dependency tool failed"
        _record_dependency_failure(failures, run_item, reason)
    return failures


def _review_input_has_skill_bound_interaction(review_input: Any) -> bool:
    """Return whether the card is bound to one exact installed interaction.

    The binding path and digest are the authority. Display copy, review types,
    option labels, and action IDs never establish this boundary on their own.
    """

    if not isinstance(review_input, dict):
        return False
    layers = _interaction_binding_layers(review_input)
    has_input_binding = any(
        bool(str(layer.get("input_contract_id") or "").strip())
        for layer in layers
    )
    has_review_binding = any(
        bool(str(layer.get("review_contract_id") or "").strip())
        for layer in layers
    )
    if has_input_binding == has_review_binding:
        return False

    if has_input_binding:
        required_fields, requirement_error = (
            _structured_input_review_requirements(review_input)
        )
        if requirement_error:
            return False
        materialized, contract_error = _materialize_declared_skill_interaction(
            review_input,
            expected_kind="input",
            required_fields=required_fields,
        )
        return bool(
            contract_error is None
            and materialized is not None
            and review_input.get("review_type") == materialized["review_type"]
            and review_input.get("options") == materialized["options"]
        )

    selection, selection_error = _validated_declared_skill_selection_card(
        review_input
    )
    if selection is not None:
        return selection_error is None

    materialized, contract_error = _materialize_declared_skill_interaction(
        review_input,
        expected_kind="review",
        required_fields=[],
    )
    return bool(
        contract_error is None
        and materialized is not None
        and review_input.get("review_type") == materialized["review_type"]
        and review_input.get("options") == materialized["options"]
    )


def _review_input_has_runtime_override(review_input: Any) -> bool:
    """Return whether typed state explicitly opens the review boundary."""

    if not isinstance(review_input, dict):
        return False

    explicit_keys = (
        "force_review",
        "requires_input",
        "requires_review",
        "budget_exhausted",
        "no_reasonable_fix_path",
    )
    if any(bool(review_input.get(key)) for key in explicit_keys):
        return True

    status = str(review_input.get("status") or "").lower()
    if status in {"requires_input", "requires_review", "budget_exhausted"}:
        return True

    data = review_input.get("data")
    if isinstance(data, dict):
        data_status = str(data.get("status") or data.get("decision") or "").lower()
        if data_status in {"requires_input", "requires_review", "budget_exhausted"}:
            return True

    return _review_input_has_skill_bound_interaction(review_input)


def _dbtl_review_deferral_state(
    state: AgentState,
    review_input: Any,
) -> dict[str, Any] | None:
    """Return DBTL iteration facts when expert review should be deferred."""

    if _review_input_has_runtime_override(review_input):
        return None

    policy = get_todo_iteration_state(
        state.get("dbtl_memory"),
        state.get("current_todo"),
    )
    if policy.get("should_prioritize_iteration"):
        memory = state.get("dbtl_memory") if isinstance(state.get("dbtl_memory"), dict) else {}
        attempts = (
            memory.get("attempts", {}).get(str(state.get("current_todo") or "__unknown__"), [])
            if isinstance(memory, dict)
            else []
        )
        if attempts:
            last_attempt = attempts[-1]
            if (
                isinstance(last_attempt, dict)
                and str(last_attempt.get("tool_name") or "") == "request_expert_review"
                and "review_deferred" in str(last_attempt.get("summary") or "").lower()
            ):
                logger.info(
                    "[tools_node] allowing expert_review after repeated DBTL deferral "
                    f"(todo={policy.get('todo_id')})"
                )
                return None
        return policy
    return None


def _iteration_budget_exhausted(state: AgentState) -> bool:
    policy = get_todo_iteration_state(
        state.get("dbtl_memory"),
        state.get("current_todo"),
    )
    return int(policy.get("remaining_iterations") or 0) <= 0


def _close_exhausted_review_failure(
    state: AgentState,
    *,
    result: Any,
    validation_summary: str,
) -> dict[str, Any]:
    """Close a stage when an invalid review exhausts its repair budget."""

    if not _iteration_budget_exhausted(state):
        return {}
    todo_id = state.get("current_todo")
    memory = ensure_dbtl_memory(state)
    mark_todo_stopped(
        memory,
        todo_id,
        "iteration_budget_exhausted_after_invalid_review",
    )
    patch = mark_todo_failed_and_close_phase(
        state,
        todo_id=todo_id,
        result=result,
        validation_summary=validation_summary,
    )
    patch["dbtl_memory"] = memory
    return patch


def _defer_expert_review_run(
    review_item: Dict[str, Any],
    policy: dict[str, Any],
) -> ToolMessage:
    """Convert a premature expert review into a normal tool observation."""

    output = _json.dumps(
        {
            "status": "review_deferred",
            "tool": review_item.get("name"),
            "summary": "review_deferred by DBTL runtime gate",
            "reason": (
                "DBTL runtime gate deferred expert review because the latest "
                f"status is {policy.get('latest_status')} and "
                f"{policy.get('remaining_iterations')} iteration(s) remain."
            ),
            "todo_id": policy.get("todo_id"),
            "latest_status": policy.get("latest_status"),
            "best_status": policy.get("best_status"),
            "attempt_count": policy.get("attempt_count"),
            "budget_counted_attempts": policy.get("budget_counted_attempts"),
            "observed_tool_events": policy.get("observed_tool_events"),
            "remaining_iterations": policy.get("remaining_iterations"),
            "next_iteration": policy.get("next_iteration"),
            "instruction": (
                "Do not ask for expert review yet. Inspect DBTL latest/best, "
                "validator metrics, failure_modes, and skill docs; adjust "
                "parameters or inputs, then rerun the generation/validator tools."
            ),
        },
        ensure_ascii=False,
    )
    review_item["output"] = output
    review_item["status"] = "done"
    review_item["error"] = None
    return ToolMessage(
        content=output,
        tool_call_id=_tool_call_id(review_item),
        status="success",
    )


def _approved_review_validation_outcome(
    state: AgentState,
    review_input: Any,
) -> tuple[str | None, str | None]:
    """Return validation metadata to persist when a review is approved.

    Human approval must not erase the validator state that led to the review.
    A disclosed soft warning can be explicitly accepted, but a hard fail/error
    remains hard and is handled as a failed phase by the approval caller.
    """

    policy = get_todo_iteration_state(
        state.get("dbtl_memory"),
        state.get("current_todo"),
    )
    latest_status = str(policy.get("latest_status") or "none").lower()
    best_status = str(policy.get("best_status") or "none").lower()

    summary_bits = [
        f"latest_status={latest_status}",
        f"best_status={best_status}",
    ]

    if latest_status in {"fail", "failed", "error"}:
        return (
            "fail" if latest_status == "failed" else latest_status,
            "; ".join(summary_bits),
        )

    if latest_status == "pass":
        return "pass", "; ".join(summary_bits)

    if latest_status == "warn":
        return "accepted_with_risk", "; ".join(summary_bits)

    if latest_status == "requires_input" or latest_status == "requires_review":
        return latest_status, "; ".join(summary_bits)

    return None, None


def _post_stage1_automation_profile_confirmation(
    review_input: Any,
) -> dict[str, Any] | None:
    """Return the installed skill-declared Stage 1 transition, if available."""

    return build_stage1_profile_confirmation_card(review_input)


def _review_response_is_approved(
    response: Any,
    output: str | None = None,
    *,
    review_card: Mapping[str, Any] | None = None,
) -> bool:
    """Return True only for explicit approval responses.

    Avoid substring checks: strings like "not approved" must not pass merely
    because they contain the word "approved".
    """

    if review_decision_is_approved(response, review_card=review_card):
        return True
    if output:
        return review_decision_is_approved(output, review_card=review_card)
    return False


def _approved_vector_frame_target(
    review_input: Any,
    todo: Any,
) -> tuple[str | None, str | None]:
    """Resolve the one vector explicitly identified on a vector-frame card.

    Vector-design producers have emitted both the canonical
    ``reviewed_target_vector`` field and older/raw artifact shapes.  Treat
    those shapes as aliases for the same reviewed value, but fail closed when
    they identify more than one distinct vector.  The user's approval applies
    to this immutable, hash-bound review payload; it must never supply or
    replace the vector name itself.
    """

    if not isinstance(review_input, dict) or str(
        review_input.get("review_type") or ""
    ).strip().lower() != "vector_frame_review":
        return None, "not_vector_frame_review"
    candidates = _vector_frame_review_candidates(review_input)
    if len(candidates) != 1:
        return None, "reviewed_target_vector_missing_or_ambiguous"
    selected = next(iter(candidates.values()))

    todo = todo if isinstance(todo, dict) else {}
    context = todo.get("context") if isinstance(todo.get("context"), dict) else {}
    declared = str(
        todo.get("target_vector") or context.get("target_vector") or ""
    ).strip()
    if declared and declared.casefold() != selected.casefold():
        data = review_input.get("data")
        data = data if isinstance(data, Mapping) else {}
        recommendation = data.get("vector_recommendation")
        recommendation = (
            recommendation if isinstance(recommendation, Mapping) else {}
        )
        query = recommendation.get("query")
        query = query if isinstance(query, Mapping) else {}
        candidate = recommendation.get("selected_candidate")
        candidate = candidate if isinstance(candidate, Mapping) else {}
        handoff = recommendation.get("sequence_resolution_handoff")
        handoff = handoff if isinstance(handoff, Mapping) else {}
        supported_names = {
            str(value).strip().casefold()
            for value in (
                candidate.get("name"),
                *(candidate.get("aliases") or []),
            )
            if isinstance(value, str) and value.strip()
        }
        requested_name = str(query.get("requested_vector") or "").strip()
        canonical_name = str(candidate.get("name") or "").strip()
        alias_binding_valid = bool(
            recommendation.get("selection_mode") == "explicit_requested_vector"
            and recommendation.get("decision_owner") == "user"
            and recommendation.get("selection_required") is False
            and requested_name.casefold() == declared.casefold()
            and declared.casefold() in supported_names
            and canonical_name.casefold() == selected.casefold()
            and str(handoff.get("requested_vector") or "").strip().casefold()
            == selected.casefold()
        )
        source_decision = data.get("vector_source_decision")
        source_decision = (
            source_decision if isinstance(source_decision, Mapping) else {}
        )
        source_query = source_decision.get("query")
        source_query = source_query if isinstance(source_query, Mapping) else {}
        source_label = source_decision.get("label_binding")
        source_label = source_label if isinstance(source_label, Mapping) else {}
        explicit_upload_binding_valid = bool(
            source_decision.get("schema_version") == "vector_source_decision.v1"
            and source_decision.get("source_route") == "explicit_exact_artifact"
            and source_decision.get("recommendation_used") is False
            and source_decision.get("selection_required") is False
            and str(source_query.get("requested_vector") or "").strip().casefold()
            == declared.casefold()
            and str(source_label.get("declared_label") or "").strip().casefold()
            == declared.casefold()
            and str(source_label.get("resolved_name") or "").strip().casefold()
            == selected.casefold()
            and source_label.get("match_basis")
            == "explicit_uploaded_sequence_artifact"
        )
        if not (alias_binding_valid or explicit_upload_binding_valid):
            return None, "reviewed_target_vector_conflicts_with_todo"
    return selected, None


def _persist_approved_vector_frame_target(
    phase_patch: dict[str, Any],
    *,
    todo_id: Any,
    target_vector: str,
    review_tool_call_id: str,
) -> bool:
    """Persist the approved canonical vector across one workflow snapshot."""

    todos = phase_patch.get("todos", []) or []
    source_todo = next(
        (
            item
            for item in todos
            if isinstance(item, dict)
            and str(item.get("id") or "") == str(todo_id or "")
        ),
        None,
    )
    if not isinstance(source_todo, dict):
        return False
    source_context = (
        source_todo.get("context")
        if isinstance(source_todo.get("context"), Mapping)
        else {}
    )
    workflow_instance_id = str(
        source_todo.get("workflow_instance_id")
        or source_context.get("workflow_instance_id")
        or ""
    ).strip()
    updated = False
    for closed_todo in todos:
        if not isinstance(closed_todo, dict):
            continue
        closed_context = (
            dict(closed_todo.get("context"))
            if isinstance(closed_todo.get("context"), dict)
            else {}
        )
        item_workflow_instance_id = str(
            closed_todo.get("workflow_instance_id")
            or closed_context.get("workflow_instance_id")
            or ""
        ).strip()
        if workflow_instance_id:
            if item_workflow_instance_id != workflow_instance_id:
                continue
        elif str(closed_todo.get("id") or "") != str(todo_id or ""):
            continue
        previous = str(
            closed_todo.get("target_vector")
            or closed_context.get("target_vector")
            or ""
        ).strip()
        if previous and previous.casefold() != target_vector.casefold():
            closed_context.setdefault(
                "superseded_target_vector_request",
                previous,
            )
        closed_context["target_vector"] = target_vector
        closed_todo["target_vector"] = target_vector
        if str(closed_todo.get("id") or "") != str(todo_id or ""):
            closed_todo["context"] = closed_context
            updated = True
            continue
        closed_context["target_vector_source"] = "approved_vector_frame_review"
        closed_context["target_vector_review_tool_call_id"] = review_tool_call_id
        closed_todo["context"] = closed_context
        updated = True
    return updated


def _vector_frame_review_artifacts_ready(
    evidence: Any,
    *,
    todo: Any = None,
) -> bool:
    """Require the applicable machine-output chain before approval can close."""

    evidence = evidence if isinstance(evidence, dict) else {}
    snapshot = evidence.get("snapshot")
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    refs = snapshot.get("verifiable_artifacts")
    refs = refs if isinstance(refs, list) else []
    roles = {
        str(item.get("role") or "").strip().lower()
        for item in refs
        if isinstance(item, dict)
        and str(item.get("path") or "").strip()
        and _STRICT_RUNTIME_ARTIFACT_SHA256_RE.fullmatch(
            str(item.get("sha256") or "").strip().lower()
        )
    }
    required = {
        "insert_frame_validation",
        "vector_assembly_design",
    }
    vector_schema_versions = {
        str(item.get("schema_version") or "").strip()
        for item in refs
        if isinstance(item, dict)
        and str(item.get("role") or "").strip().lower()
        == "vector_assembly_design"
    }
    if "vector_assembly_design.v4" in vector_schema_versions:
        required.add("pca_assembly_target_fasta")
    if _todo_uses_autonomous_vector_resolution(todo):
        required.update(
            {
                "vector_recommendation",
                "resolved_vector",
                "vector_junction_proposal",
                "vector_frame_review_payload",
            }
        )
    elif _todo_uses_explicit_exact_vector_artifact(todo):
        required.update(
            {
                "vector_source_decision",
                "resolved_vector",
                "vector_junction_proposal",
                "vector_frame_review_payload",
            }
        )
    return required <= roles


def _semantic_review_payload_sha256(value: Any) -> str:
    if not isinstance(value, Mapping):
        return ""
    payload = copy.deepcopy(dict(value))
    payload.pop("artifact", None)
    payload.pop("output_artifacts", None)
    encoded = _json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _autonomous_vector_runtime_binding_error(
    review_input: Any,
    todo: Any,
    evidence: Any,
    *,
    state: Any = None,
) -> str | None:
    """Bind compact review projections and the complete card to producers.

    The final card intentionally omits large sequence-bearing fields. Each
    projection therefore binds to its complete machine artifact by immutable
    path/file/payload hashes, while the entire compact review binds to the
    deterministic ``vector_frame_review_payload`` producer digest.
    """

    route = _todo_vector_authority_route(todo)
    if route not in {"autonomous_recommendation", "explicit_exact_artifact"}:
        return None
    prefix = (
        "autonomous_vector"
        if route == "autonomous_recommendation"
        else "explicit_vector"
    )
    if not isinstance(review_input, Mapping):
        return f"{prefix}_review_payload_missing"
    data = review_input.get("data")
    if not isinstance(data, Mapping):
        return f"{prefix}_review_data_missing"
    authority_role = (
        "vector_recommendation"
        if route == "autonomous_recommendation"
        else "vector_source_decision"
    )
    other_authority_role = (
        "vector_source_decision"
        if authority_role == "vector_recommendation"
        else "vector_recommendation"
    )
    if isinstance(data.get(other_authority_role), Mapping):
        return f"{prefix}_authority_conflict"
    objects = {
        authority_role: data.get(authority_role),
        "resolved_vector": data.get("source_vector_evidence"),
        "vector_junction_proposal": data.get("vector_junction_proposal"),
        "insert_frame_validation": data.get("frame_validation"),
        "vector_assembly_design": data.get("vector_design"),
    }
    bindings = data.get("artifact_bindings")
    binding_items = (
        list(bindings.values())
        if isinstance(bindings, Mapping)
        else list(bindings)
        if isinstance(bindings, list)
        else []
    )
    for value in objects.values():
        if isinstance(value, Mapping) and isinstance(value.get("artifact"), Mapping):
            binding_items.append(value.get("artifact"))

    snapshot = evidence.get("snapshot") if isinstance(evidence, Mapping) else {}
    snapshot = snapshot if isinstance(snapshot, Mapping) else {}
    runtime_items = snapshot.get("verifiable_artifacts")
    runtime_items = runtime_items if isinstance(runtime_items, list) else []

    def indexed(items: list[Any], role: str) -> set[tuple[str, str, str]]:
        return {
            (
                str(item.get("path") or "").strip(),
                str(item.get("sha256") or "").strip().lower(),
                str(item.get("payload_sha256") or "").strip().lower(),
            )
            for item in items
            if isinstance(item, Mapping)
            and str(item.get("role") or "").strip().lower() == role
            and str(item.get("path") or "").strip()
            and _STRICT_RUNTIME_ARTIFACT_SHA256_RE.fullmatch(
                str(item.get("sha256") or "").strip().lower()
            )
            and _STRICT_RUNTIME_ARTIFACT_SHA256_RE.fullmatch(
                str(item.get("payload_sha256") or "").strip().lower()
            )
        }

    proposal = objects.get("vector_junction_proposal")
    proposal = proposal if isinstance(proposal, Mapping) else {}
    proposal_source = str(
        proposal.get("proposal_source") or "versioned_junction_profile"
    ).strip()
    reviewed_decisions = indexed(binding_items, "vector_junction_decision")
    runtime_decisions = indexed(runtime_items, "vector_junction_decision")
    embedded_decision = _strict_vector_json_artifact_binding(
        proposal.get("explicit_junction_decision"),
        role="vector_junction_decision",
        schema_version="vector_junction_decision.v1",
    )
    if proposal_source == "explicit_reviewed_configuration":
        if route != "explicit_exact_artifact":
            return f"{prefix}_junction_decision_authority_conflict"
        embedded_identity = (
            {_runtime_artifact_identity(embedded_decision)}
            if embedded_decision is not None
            else set()
        )
        if (
            len(reviewed_decisions) != 1
            or len(runtime_decisions) != 1
            or reviewed_decisions != runtime_decisions
            or reviewed_decisions != embedded_identity
        ):
            return "explicit_vector_junction_decision_artifact_binding_conflict"
    elif proposal_source == "versioned_junction_profile":
        if (
            proposal.get("explicit_junction_decision") is not None
            or data.get("vector_junction_decision") is not None
            or reviewed_decisions
            or runtime_decisions
        ):
            return f"{prefix}_profile_junction_decision_authority_conflict"
    else:
        return f"{prefix}_junction_proposal_source_invalid"

    for role, machine_object in objects.items():
        if not isinstance(machine_object, Mapping):
            return f"{prefix}_{role}_object_missing"
        reviewed_refs = indexed(binding_items, role)
        runtime_refs = indexed(runtime_items, role)
        if len(reviewed_refs) != 1 or len(runtime_refs) != 1:
            return f"{prefix}_{role}_artifact_binding_missing_or_ambiguous"
        if reviewed_refs != runtime_refs:
            return f"{prefix}_{role}_artifact_binding_conflict"
    producer_refs = indexed(runtime_items, "vector_frame_review_payload")
    if len(producer_refs) != 1:
        return f"{prefix}_review_payload_artifact_missing_or_ambiguous"
    expected_review_sha = next(iter(producer_refs))[2]
    if _semantic_review_payload_sha256(review_input) != expected_review_sha:
        return f"{prefix}_review_payload_binding_conflict"
    if isinstance(state, Mapping):
        return _vector_frame_direct_tool_binding_error(
            state,
            review_input,
            todo,
        )
    return None


def _explicit_vector_junction_producer_argument_error(
    tokens: list[str],
    *,
    todo: Any,
    proposal_artifact: Mapping[str, Any],
    decision_artifact: Mapping[str, Any],
    resolved_artifact: Mapping[str, Any],
) -> str | None:
    """Bind the explicit producer argv to persisted typed review values."""

    configuration, configuration_error = _todo_reviewed_vector_configuration(todo)
    if configuration_error is not None or configuration is None:
        return configuration_error
    context = (
        todo.get("context")
        if isinstance(todo, Mapping) and isinstance(todo.get("context"), Mapping)
        else {}
    )
    host = str(
        context.get("confirmed_expression_host")
        or context.get("expression_host")
        or ""
    ).strip()
    use_case = str(context.get("vector_use_case") or "protein_expression").strip()
    expected_text = {
        "--resolved-vector": str(resolved_artifact.get("path") or ""),
        "--output": str(proposal_artifact.get("path") or ""),
        "--output-decision": str(decision_artifact.get("path") or ""),
        "--junction-mode": str(configuration.get("junction_mode") or ""),
        "--expression-host": host,
        "--use-case": use_case,
        "--selection-marker": str(configuration.get("selection_marker") or ""),
        "--plate-antibiotic": str(configuration.get("plate_antibiotic") or ""),
        "--selection-confirmation-basis": str(
            configuration.get("selection_confirmation_basis") or ""
        ),
        "--selection-evidence-reference": str(
            configuration.get("selection_evidence_reference") or ""
        ),
    }
    if any(
        not expected
        or _command_option_values(tokens, option) != [expected]
        for option, expected in expected_text.items()
    ):
        return "explicit_vector_direct_junction_producer_argument_conflict"
    if _command_option_values(tokens, "--profile-id"):
        return "explicit_vector_direct_junction_profile_authority_conflict"

    boolean_flags = {
        "n_terminal_tag": ("--n-terminal-tag", "--no-n-terminal-tag"),
        "c_terminal_tag": ("--c-terminal-tag", "--no-c-terminal-tag"),
        "expect_insert_start": (
            "--expect-insert-start",
            "--no-expect-insert-start",
        ),
        "expect_insert_stop": (
            "--expect-insert-stop",
            "--no-expect-insert-stop",
        ),
    }
    for key, (positive, negative) in boolean_flags.items():
        expected = configuration.get(key)
        if not isinstance(expected, bool):
            return "explicit_junction_reviewed_configuration_incomplete"
        expected_flag, forbidden_flag = (
            (positive, negative) if expected else (negative, positive)
        )
        if tokens.count(expected_flag) != 1 or tokens.count(forbidden_flag):
            return "explicit_vector_direct_junction_boolean_argument_conflict"

    def one_number(option: str) -> float | None:
        values = _command_option_values(tokens, option)
        if len(values) != 1:
            return None
        try:
            return float(values[0])
        except (TypeError, ValueError):
            return None

    bases = configuration.get("bases_before_insert")
    concentration = configuration.get("plate_antibiotic_concentration_ug_ml")
    if (
        isinstance(bases, bool)
        or not isinstance(bases, int)
        or one_number("--bases-before-insert") != float(bases)
        or isinstance(concentration, bool)
        or not isinstance(concentration, (int, float))
        or one_number("--plate-antibiotic-concentration-ug-ml")
        != float(concentration)
    ):
        return "explicit_vector_direct_junction_numeric_argument_conflict"
    for option, expected in (("--arm-length", 20.0), ("--primer-length", 24.0)):
        values = _command_option_values(tokens, option)
        if values and (len(values) != 1 or one_number(option) != expected):
            return "explicit_vector_direct_junction_derived_parameter_conflict"

    mode = str(configuration.get("junction_mode") or "")
    if mode == "coordinates":
        for option, key in (
            ("--junction-start", "junction_start"),
            ("--junction-end", "junction_end"),
        ):
            value = configuration.get(key)
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or one_number(option) != float(value)
            ):
                return "explicit_vector_direct_junction_coordinate_conflict"
        if any(
            _command_option_values(tokens, option)
            for option in (
                "--site-5",
                "--site-3",
                "--site-5-position",
                "--site-3-position",
            )
        ):
            return "explicit_vector_direct_junction_mode_conflict"
    elif mode == "restriction_sites":
        for option, key in (("--site-5", "site_5"), ("--site-3", "site_3")):
            expected = str(configuration.get(key) or "")
            if not expected or _command_option_values(tokens, option) != [expected]:
                return "explicit_vector_direct_junction_site_conflict"
        for option, key in (
            ("--site-5-position", "site_5_position"),
            ("--site-3-position", "site_3_position"),
        ):
            expected = configuration.get(key)
            values = _command_option_values(tokens, option)
            if expected is None:
                if values:
                    return "explicit_vector_direct_junction_site_conflict"
            elif (
                isinstance(expected, bool)
                or not isinstance(expected, int)
                or one_number(option) != float(expected)
            ):
                return "explicit_vector_direct_junction_site_conflict"
        if any(
            _command_option_values(tokens, option)
            for option in ("--junction-start", "--junction-end")
        ):
            return "explicit_vector_direct_junction_mode_conflict"
    else:
        return "explicit_junction_reviewed_configuration_incomplete"
    return None


def _vector_frame_direct_tool_binding_error(
    state: Any,
    review_input: Any,
    todo: Any,
) -> str | None:
    """Bind the final card to direct producers in the active Todo timeline."""

    route = _todo_vector_authority_route(todo)
    if route not in {"autonomous_recommendation", "explicit_exact_artifact"}:
        return None
    prefix = (
        "autonomous_vector"
        if route == "autonomous_recommendation"
        else "explicit_vector"
    )
    if not isinstance(state, Mapping) or not isinstance(review_input, Mapping):
        return f"{prefix}_active_todo_binding_missing"
    current_todo_id = str(state.get("current_todo") or "").strip()
    todo_id = str(todo.get("id") or "").strip() if isinstance(todo, Mapping) else ""
    if not current_todo_id or todo_id != current_todo_id:
        return f"{prefix}_active_todo_binding_conflict"
    data = review_input.get("data")
    if not isinstance(data, Mapping):
        return f"{prefix}_review_data_missing"

    runs: list[Mapping[str, Any]] = []
    for step in state.get("steps") or []:
        if not isinstance(step, Mapping) or str(step.get("todo_id") or "").strip() != (
            current_todo_id
        ):
            continue
        runs.extend(
            run
            for run in (step.get("tool_runs") or [])
            if isinstance(run, Mapping)
        )

    builder_index = -1
    builder_run: Mapping[str, Any] | None = None
    builder_tokens: list[str] | None = None
    for index in range(len(runs) - 1, -1, -1):
        run = runs[index]
        if str(run.get("name") or "") != "run_command":
            continue
        tokens = _canonical_vector_frame_review_builder_tokens(
            run.get("input") if isinstance(run.get("input"), dict) else None
        )
        if tokens is not None:
            builder_index = index
            builder_run = run
            builder_tokens = tokens
            break
    if builder_run is None or builder_tokens is None:
        return f"{prefix}_direct_review_builder_missing"
    if (
        not _vector_frame_review_builder_matches_todo(builder_tokens, todo)
        or str(builder_run.get("status") or "").strip().lower() != "done"
        or builder_run.get("error")
    ):
        return f"{prefix}_direct_review_builder_conflict"
    builder_record = _vector_frame_review_producer_record(builder_run.get("output"))
    if (
        builder_record is None
        or builder_record.get("review_payload_sha256")
        != _semantic_review_payload_sha256(review_input).removeprefix("sha256:")
    ):
        return f"{prefix}_direct_review_builder_output_conflict"

    authority_role = (
        "vector_recommendation"
        if route == "autonomous_recommendation"
        else "vector_source_decision"
    )
    authority = data.get(authority_role)
    resolved = data.get("source_vector_evidence")
    proposal = data.get("vector_junction_proposal")
    frame = data.get("frame_validation")
    design = data.get("vector_design")
    target = data.get("expected_post_pcr_reference")
    objects = {
        authority_role: authority,
        "resolved_vector": resolved,
        "vector_junction_proposal": proposal,
        "insert_frame_validation": frame,
        "vector_assembly_design": design,
        "pca_assembly_target_fasta": target,
    }

    def artifact(value: Any) -> Mapping[str, Any]:
        if not isinstance(value, Mapping):
            return {}
        bound = value.get("artifact")
        if isinstance(bound, Mapping):
            return bound
        return value if value.get("role") else {}

    reviewed_artifacts = {role: artifact(value) for role, value in objects.items()}
    proposal_source = str(
        (
            proposal.get("proposal_source")
            if isinstance(proposal, Mapping)
            else ""
        )
        or "versioned_junction_profile"
    ).strip()
    decision_artifact = _strict_vector_json_artifact_binding(
        (
            proposal.get("explicit_junction_decision")
            if isinstance(proposal, Mapping)
            else None
        ),
        role="vector_junction_decision",
        schema_version="vector_junction_decision.v1",
    )
    builder_outputs = builder_record.get("output_artifacts")
    builder_outputs = builder_outputs if isinstance(builder_outputs, list) else []
    builder_decisions = [
        item
        for item in builder_outputs
        if isinstance(item, Mapping)
        and str(item.get("role") or "").strip().lower()
        == "vector_junction_decision"
    ]
    if proposal_source == "explicit_reviewed_configuration":
        if (
            route != "explicit_exact_artifact"
            or decision_artifact is None
            or len(builder_decisions) != 1
            or _runtime_artifact_identity(builder_decisions[0])
            != _runtime_artifact_identity(decision_artifact)
        ):
            return f"{prefix}_direct_junction_decision_builder_conflict"
    elif proposal_source == "versioned_junction_profile":
        if decision_artifact is not None or builder_decisions:
            return f"{prefix}_direct_profile_junction_decision_conflict"
    else:
        return f"{prefix}_direct_junction_proposal_source_invalid"
    authority_binding = reviewed_artifacts[authority_role]
    builder_authority = _vector_frame_review_builder_authority_route(builder_tokens)
    if (
        builder_authority is None
        or builder_authority[0] != route
        or builder_authority[1] != authority_binding.get("path")
    ):
        return f"{prefix}_direct_review_authority_conflict"
    builder_flag_roles = {
        "--resolved-vector": "resolved_vector",
        "--junction-proposal": "vector_junction_proposal",
        "--frame-validation": "insert_frame_validation",
        "--vector-design": "vector_assembly_design",
        "--assembly-target-fasta": "pca_assembly_target_fasta",
    }
    if any(
        _command_option_values(builder_tokens, flag)
        != [str(reviewed_artifacts[role].get("path") or "")]
        for flag, role in builder_flag_roles.items()
    ):
        return f"{prefix}_direct_review_input_conflict"
    if _command_option_values(builder_tokens, "--output") != [
        str((builder_record.get("review_artifact") or {}).get("path") or "")
    ]:
        return f"{prefix}_direct_review_output_conflict"

    resolver_index = -1
    resolver_run: Mapping[str, Any] | None = None
    resolver_tokens: list[str] | None = None
    for index in range(builder_index - 1, -1, -1):
        run = runs[index]
        if str(run.get("name") or "") != "run_command":
            continue
        tokens = _canonical_vector_sequence_resolver_tokens(
            run.get("input") if isinstance(run.get("input"), dict) else None
        )
        if tokens is not None:
            resolver_index = index
            resolver_run = run
            resolver_tokens = tokens
            break
    if resolver_run is None or resolver_tokens is None:
        return f"{prefix}_direct_vector_resolver_missing"
    if (
        str(resolver_run.get("status") or "").strip().lower() != "done"
        or resolver_run.get("error")
    ):
        return f"{prefix}_direct_vector_resolver_failed"
    resolver_payloads = [
        payload
        for status, payload in _status_payloads(resolver_run.get("output"))
        if status == "success" and isinstance(payload.get("output_artifacts"), list)
    ]
    if len(resolver_payloads) != 1:
        return f"{prefix}_direct_vector_resolver_output_missing"
    resolver_payload = resolver_payloads[0]

    def output_artifact(role: str) -> Mapping[str, Any]:
        matches = [
            item
            for item in resolver_payload.get("output_artifacts") or []
            if isinstance(item, Mapping)
            and str(item.get("role") or "").strip().lower() == role
        ]
        return matches[0] if len(matches) == 1 else {}

    def artifact_identity(value: Mapping[str, Any]) -> tuple[str, str, str]:
        return (
            str(value.get("path") or "").strip(),
            str(value.get("sha256") or "").strip().lower(),
            str(value.get("payload_sha256") or "").strip().lower(),
        )

    if artifact_identity(output_artifact("resolved_vector")) != artifact_identity(
        reviewed_artifacts["resolved_vector"]
    ):
        return f"{prefix}_direct_resolved_vector_artifact_conflict"
    if _command_option_values(resolver_tokens, "--output") != [
        str(reviewed_artifacts["resolved_vector"].get("path") or "")
    ]:
        return f"{prefix}_direct_resolved_vector_output_conflict"

    if proposal_source == "explicit_reviewed_configuration":
        proposer_run: Mapping[str, Any] | None = None
        proposer_tokens: list[str] | None = None
        for index in range(builder_index - 1, resolver_index, -1):
            run = runs[index]
            if str(run.get("name") or "") != "run_command":
                continue
            tokens = _canonical_vector_junction_proposer_tokens(
                run.get("input") if isinstance(run.get("input"), dict) else None
            )
            if tokens is not None:
                proposer_run = run
                proposer_tokens = tokens
                break
        if proposer_run is None or proposer_tokens is None:
            return "explicit_vector_direct_junction_producer_missing"
        if (
            str(proposer_run.get("status") or "").strip().lower() != "done"
            or proposer_run.get("error")
        ):
            return "explicit_vector_direct_junction_producer_failed"
        proposer_payloads = [
            payload
            for status, payload in _status_payloads(proposer_run.get("output"))
            if status == "success"
            and isinstance(payload.get("output_artifacts"), list)
        ]
        if len(proposer_payloads) != 1:
            return "explicit_vector_direct_junction_producer_output_missing"
        proposer_outputs = proposer_payloads[0].get("output_artifacts") or []

        def unique_proposer_artifact(role: str) -> Mapping[str, Any]:
            matches = [
                item
                for item in proposer_outputs
                if isinstance(item, Mapping)
                and str(item.get("role") or "").strip().lower() == role
            ]
            return matches[0] if len(matches) == 1 else {}

        if (
            artifact_identity(
                unique_proposer_artifact("vector_junction_proposal")
            )
            != artifact_identity(reviewed_artifacts["vector_junction_proposal"])
            or _command_option_values(proposer_tokens, "--resolved-vector")
            != [str(reviewed_artifacts["resolved_vector"].get("path") or "")]
            or _command_option_values(proposer_tokens, "--output")
            != [
                str(
                    reviewed_artifacts["vector_junction_proposal"].get("path")
                    or ""
                )
            ]
        ):
            return "explicit_vector_direct_junction_proposal_artifact_conflict"
        assert decision_artifact is not None
        if artifact_identity(
            unique_proposer_artifact("vector_junction_decision")
        ) != artifact_identity(decision_artifact):
            return "explicit_vector_direct_junction_decision_artifact_conflict"
        producer_argument_error = (
            _explicit_vector_junction_producer_argument_error(
                proposer_tokens,
                todo=todo,
                proposal_artifact=reviewed_artifacts[
                    "vector_junction_proposal"
                ],
                decision_artifact=decision_artifact,
                resolved_artifact=reviewed_artifacts["resolved_vector"],
            )
        )
        if producer_argument_error is not None:
            return producer_argument_error

    if route == "explicit_exact_artifact":
        resolver_argument_error = _explicit_vector_resolver_argument_error(
            resolver_tokens,
            todo,
        )
        if resolver_argument_error is not None:
            return resolver_argument_error
        decision = authority if isinstance(authority, Mapping) else {}
        query = decision.get("query")
        query = query if isinstance(query, Mapping) else {}
        declared = decision.get("declared_artifact")
        declared = declared if isinstance(declared, Mapping) else {}
        if artifact_identity(output_artifact("vector_source_decision")) != (
            artifact_identity(authority_binding)
        ):
            return "explicit_vector_direct_source_decision_artifact_conflict"
        expected_options = {
            "--vector-file": str(declared.get("path") or ""),
            "--output-source-decision": str(authority_binding.get("path") or ""),
        }
        requested_vector = str(query.get("requested_vector") or "").strip()
        for option, expected in expected_options.items():
            if not expected or _command_option_values(resolver_tokens, option) != [expected]:
                return "explicit_vector_direct_resolver_argument_conflict"
        for option, query_field in (
            ("--expression-host", "expression_host"),
            ("--use-case", "use_case"),
        ):
            values = _command_option_values(resolver_tokens, option)
            normalized = (
                re.sub(r"[^a-z0-9]+", "_", values[0].casefold()).strip("_")
                if len(values) == 1
                else ""
            )
            if normalized != str(query.get(query_field) or ""):
                return "explicit_vector_direct_resolver_argument_conflict"
        requested_values = _command_option_values(
            resolver_tokens,
            "--requested-vector",
        )
        if requested_values != ([requested_vector] if requested_vector else []):
            return "explicit_vector_direct_resolver_argument_conflict"
        return None

    recommendation = authority if isinstance(authority, Mapping) else {}
    handoff = recommendation.get("sequence_resolution_handoff")
    handoff = handoff if isinstance(handoff, Mapping) else {}
    resolver_arguments = handoff.get("resolver_arguments")
    resolver_arguments = (
        resolver_arguments if isinstance(resolver_arguments, Mapping) else {}
    )
    resolver_argument_flags = {
        "--requested-vector": "requested_vector",
        "--official-provider-catalog": "official_provider_catalog",
        "--provider-catalog-record-id": "provider_catalog_record_id",
        "--expected-provider-catalog-sha256": "expected_provider_catalog_sha256",
        "--expected-file-sha256": "expected_file_sha256",
        "--expected-sequence-sha256": "expected_sequence_sha256",
        "--expected-canonical-circular-sha256": (
            "expected_canonical_circular_sha256"
        ),
        "--expected-junction-profile-id": "expected_junction_profile_id",
    }
    if any(
        _command_option_values(resolver_tokens, flag)
        != [str(resolver_arguments.get(key) or "")]
        for flag, key in resolver_argument_flags.items()
    ):
        return "autonomous_vector_direct_resolver_argument_conflict"

    recommender_run: Mapping[str, Any] | None = None
    recommender_tokens: list[str] | None = None
    for index in range(resolver_index - 1, -1, -1):
        run = runs[index]
        if str(run.get("name") or "") != "run_command":
            continue
        tokens = _canonical_vector_recommender_tokens(
            run.get("input") if isinstance(run.get("input"), dict) else None
        )
        if tokens is not None:
            recommender_run = run
            recommender_tokens = tokens
            break
    if recommender_run is None or recommender_tokens is None:
        return "autonomous_vector_direct_recommender_missing"
    if (
        str(recommender_run.get("status") or "").strip().lower() != "done"
        or recommender_run.get("error")
    ):
        return "autonomous_vector_direct_recommender_failed"
    recommendation_payloads = [
        payload
        for status, payload in _status_payloads(recommender_run.get("output"))
        if status == "ready_for_resolution"
        and isinstance(payload.get("output_artifacts"), list)
    ]
    if len(recommendation_payloads) != 1:
        return "autonomous_vector_direct_recommender_output_missing"
    recommendation_outputs = [
        item
        for item in recommendation_payloads[0].get("output_artifacts") or []
        if isinstance(item, Mapping) and item.get("role") == "vector_recommendation"
    ]
    if (
        len(recommendation_outputs) != 1
        or artifact_identity(recommendation_outputs[0])
        != artifact_identity(authority_binding)
        or _command_option_values(recommender_tokens, "--output")
        != [str(authority_binding.get("path") or "")]
    ):
        return "autonomous_vector_direct_recommendation_artifact_conflict"
    recommendation_query = recommendation.get("query")
    recommendation_query = (
        recommendation_query if isinstance(recommendation_query, Mapping) else {}
    )
    for option, query_field in (
        ("--expression-host", "expression_host"),
        ("--use-case", "use_case"),
    ):
        values = _command_option_values(recommender_tokens, option)
        normalized = (
            re.sub(r"[^a-z0-9]+", "_", values[0].casefold()).strip("_")
            if len(values) == 1
            else ""
        )
        if normalized != str(recommendation_query.get(query_field) or ""):
            return "autonomous_vector_direct_recommender_argument_conflict"
    requested = str(recommendation_query.get("requested_vector") or "").strip()
    if _command_option_values(recommender_tokens, "--requested-vector") != (
        [requested] if requested else []
    ):
        return "autonomous_vector_direct_recommender_argument_conflict"
    return None


def _sequence_candidate_review_target_error(
    state: AgentState,
    review_input: Any,
) -> SequenceIdentityApprovalError | None:
    """Bind only UniProt's single-identity source card to one Todo target.

    A gene-owned sequence panel also uses ``sequence_selection`` and carries a
    candidates array, but every row in that interaction has its own target and
    hash. Applying this scalar guard to that card incorrectly rejects a valid
    multi-target selection. The ordinary Skill selection validator continues
    to enforce every row for both interaction types.
    """

    if not isinstance(review_input, dict) or (
        str(review_input.get("review_type") or "").strip()
        != "sequence_selection"
    ):
        return None
    if sequence_identity_review_has_v3_marker(review_input):
        return None
    data = review_input.get("data")
    if not isinstance(data, dict) or not any(
        isinstance(data.get(key), list)
        for key in ("candidates", "results_brief", "results")
    ):
        return None
    current_todo = _current_todo_payload(state) or {}
    if not _todo_declares_sequence_selection(current_todo):
        return None
    binding, binding_error = _declared_skill_interaction_binding(
        review_input,
        expected_kind="selection",
    )
    interaction_id = ""
    interaction_owner = ""
    if binding_error is None and isinstance(binding, Mapping):
        try:
            _manifest, _interaction, reference = load_skill_interaction(
                binding,
                expected_kind="selection",
            )
        except SkillInteractionContractError:
            reference = {}
        interaction_id = str(reference.get("interaction_id") or "").strip()
        interaction_owner = str(reference.get("owner_skill") or "").strip()
        # The auxiliary gene-owned panel carries independently bound target rows
        # and has its own source-artifact validator. It is not a scalar identity
        # card and must not be rejected by this single-Todo target guard.
        if interaction_owner == "gene-assembly-workflow":
            return None
        if interaction_owner and (
            interaction_owner != "uniprot-search"
            or interaction_id
            not in {"candidate_set_selection", "candidate_source_selection"}
        ):
            return None
    trusted_target, trusted_variant = _trusted_sequence_target(state)
    trusted_effective_variant = trusted_variant or trusted_target
    if interaction_id == "candidate_set_selection":
        context = (
            current_todo.get("context")
            if isinstance(current_todo.get("context"), Mapping)
            else {}
        )
        declared_targets = current_todo.get("requested_targets")
        if not isinstance(declared_targets, list) or not declared_targets:
            declared_targets = context.get("requested_targets")
        if isinstance(declared_targets, list) and declared_targets:
            normalized_targets = [
                str(value or "").strip() for value in declared_targets
            ]
        else:
            normalized_targets = [trusted_target] if trusted_target else []
        rows = data.get("candidates")
        reviewed_targets = [
            str(row.get("requested_target") or "").strip()
            for row in rows
            if isinstance(row, Mapping) and row.get("eligible") is True
        ] if isinstance(rows, list) else []
        todo_run_id = str(
            current_todo.get("workflow_run_id")
            or context.get("workflow_run_id")
            or ""
        ).strip()
        todo_instance_id = str(
            current_todo.get("workflow_instance_id")
            or context.get("workflow_instance_id")
            or ""
        ).strip()
        if (
            not normalized_targets
            or not reviewed_targets
            or any(target not in normalized_targets for target in reviewed_targets)
            or not todo_run_id
            or data.get("workflow_run_id") != todo_run_id
            or not todo_instance_id
            or data.get("workflow_instance_id") != todo_instance_id
        ):
            return SequenceIdentityApprovalError(
                "sequence_candidate_target_mismatch",
                "sequence candidate-set review does not match the active Todo targets or Run",
            )
        return None
    reviewed_target = str(data.get("requested_target") or "").strip()
    reviewed_variant = str(
        data.get("requested_variant") or reviewed_target
    ).strip()
    if not trusted_target or reviewed_target != trusted_target:
        return SequenceIdentityApprovalError(
            "sequence_candidate_target_mismatch",
            "sequence candidate review requested_target does not match the active Todo",
        )
    if reviewed_variant != trusted_effective_variant:
        return SequenceIdentityApprovalError(
            "sequence_candidate_variant_mismatch",
            "sequence candidate review requested_variant does not match the active Todo",
        )
    return None


def _sandbox_json_stdout(result: Any, *, operation: str) -> dict[str, Any]:
    if not isinstance(result, dict):
        raise SequenceIdentityApprovalError(
            "sandbox_io_failed", f"{operation} returned a non-object result"
        )
    if int(result.get("exit_code") or 0) != 0:
        detail = str(result.get("stderr") or result.get("error") or "unknown error")
        raise SequenceIdentityApprovalError(
            "sandbox_io_failed", f"{operation} failed: {detail[:500]}"
        )
    stdout = str(result.get("stdout") or "").strip()
    try:
        payload = _json.loads(stdout)
    except Exception as exc:
        raise SequenceIdentityApprovalError(
            "sandbox_io_failed", f"{operation} returned invalid JSON: {exc}"
        ) from exc
    if not isinstance(payload, dict) or payload.get("status") != "success":
        raise SequenceIdentityApprovalError(
            "sandbox_io_failed", f"{operation} did not report success"
        )
    return payload


async def _sequence_identity_sandbox_manager(session_id: str, user_id: str):
    manager = await sandbox_manager.get_or_create_manager(session_id, user_id)
    if not manager.is_running():
        sandbox_id = await asyncio.to_thread(manager.ensure_sandbox)
        if sandbox_id:
            await sandbox_manager.persist_sandbox_id(session_id, sandbox_id)
    return manager


async def _read_sequence_identity_from_sandbox(
    *,
    session_id: str,
    user_id: str,
    workspace_root: str,
    artifact_path: str,
) -> bytes:
    """Read one regular, non-symlink identity file through trusted sandbox IO."""

    manager = await _sequence_identity_sandbox_manager(session_id, user_id)
    code = f"""
import base64, json
from pathlib import Path

root = Path({_json.dumps(workspace_root)}).resolve(strict=True)
declared = Path({_json.dumps(artifact_path)})
if declared.is_symlink():
    raise RuntimeError("identity artifact must not be a symlink")
candidate = declared.resolve(strict=True)
if candidate != root and root not in candidate.parents:
    raise RuntimeError("identity artifact escaped workspace")
if not candidate.is_file():
    raise RuntimeError("identity artifact is not a regular file")
if candidate.stat().st_size > 1000000:
    raise RuntimeError("identity artifact exceeds 1 MB")
raw = candidate.read_bytes()
print(json.dumps({{"status": "success", "content_base64": base64.b64encode(raw).decode("ascii")}}))
"""
    result = await asyncio.to_thread(manager.run_code, code=code, language="python", timeout=30)
    payload = _sandbox_json_stdout(result, operation="read pending sequence identity")
    try:
        return base64.b64decode(str(payload["content_base64"]), validate=True)
    except Exception as exc:
        raise SequenceIdentityApprovalError(
            "sandbox_io_failed", "pending identity content was not valid base64"
        ) from exc


async def _write_sequence_identity_approval_to_sandbox(
    *,
    session_id: str,
    user_id: str,
    workspace_root: str,
    materialization: ApprovalMaterialization,
) -> None:
    """Create approved identity and receipt without overwriting existing bytes."""

    manager = await _sequence_identity_sandbox_manager(session_id, user_id)
    root = str(PurePosixPath(workspace_root))
    outputs = []
    for relative_path, content in (
        (materialization.approved_path, materialization.approved_bytes),
        (materialization.receipt_path, materialization.receipt_bytes),
    ):
        pure = PurePosixPath(relative_path)
        if pure.is_absolute() or ".." in pure.parts:
            raise SequenceIdentityApprovalError(
                "workspace_path_escape", "approval output path is not workspace-relative"
            )
        outputs.append(
            {
                "path": str(PurePosixPath(root) / pure),
                "content_base64": base64.b64encode(content).decode("ascii"),
            }
        )
    code = f"""
import base64, json, os
from pathlib import Path

root = Path({_json.dumps(workspace_root)}).resolve(strict=True)
outputs = {_json.dumps(outputs, ensure_ascii=False)}
written = []
def receipt_replay_matches(existing, expected):
    def strict_object(pairs):
        result = {{}}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate receipt key: " + key)
            result[key] = value
        return result
    try:
        actual_payload = json.loads(existing.decode("utf-8"), object_pairs_hook=strict_object)
        expected_payload = json.loads(expected.decode("utf-8"), object_pairs_hook=strict_object)
    except Exception:
        return False
    if not isinstance(actual_payload, dict) or set(actual_payload) != set(expected_payload):
        return False
    for key, value in expected_payload.items():
        if key != "created_at" and actual_payload.get(key) != value:
            return False
    try:
        from datetime import datetime
        parsed = datetime.fromisoformat(str(actual_payload.get("created_at") or "").replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None

for item in outputs:
    declared = Path(item["path"])
    if declared.is_symlink():
        raise RuntimeError("approval output must not be a symlink")
    parent = declared.parent.resolve(strict=True)
    if parent != root and root not in parent.parents:
        raise RuntimeError("approval output escaped workspace")
    expected = base64.b64decode(item["content_base64"], validate=True)
    if declared.exists():
        existing = declared.read_bytes() if declared.is_file() else b""
        is_receipt = str(declared).endswith("_sequence_identity_approval_receipt.json")
        if not declared.is_file() or (
            existing != expected
            and not (is_receipt and receipt_replay_matches(existing, expected))
        ):
            raise RuntimeError("immutable approval artifact conflict: " + str(declared))
        written.append({{"path": str(declared), "status": "already_identical"}})
        continue
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(declared), flags, 0o600)
    try:
        offset = 0
        while offset < len(expected):
            offset += os.write(fd, expected[offset:])
        os.fsync(fd)
    finally:
        os.close(fd)
    written.append({{"path": str(declared), "status": "created"}})
print(json.dumps({{"status": "success", "written": written}}))
"""
    result = await asyncio.to_thread(manager.run_code, code=code, language="python", timeout=30)
    _sandbox_json_stdout(result, operation="write approved sequence identity")
    await sandbox_manager.update_last_active(session_id)


async def _materialize_sequence_identity_review_approval(
    *,
    review_input: dict[str, Any],
    expert_response: Any,
    approval_provenance: Mapping[str, Any] | None = None,
    session_id: str,
    user_id: str,
    workspace_root: str,
) -> ApprovalMaterialization | None:
    """Materialize V3 identity approval, or preserve ordinary library reviews."""

    if not sequence_identity_review_is_declared(review_input):
        return None
    artifact_path = sequence_identity_artifact_path(review_input, workspace_root)
    original = await _read_sequence_identity_from_sandbox(
        session_id=session_id,
        user_id=user_id,
        workspace_root=workspace_root,
        artifact_path=artifact_path,
    )
    materialization = prepare_sequence_identity_approval(
        workspace_root=workspace_root,
        review_input=review_input,
        expert_response=expert_response,
        original_bytes=original,
        approval_provenance=approval_provenance,
    )
    await _write_sequence_identity_approval_to_sandbox(
        session_id=session_id,
        user_id=user_id,
        workspace_root=workspace_root,
        materialization=materialization,
    )
    return materialization


def _reuse_approved_review_decision(
    state: AgentState, review_input: Dict[str, Any]
) -> Any | None:
    """Reuse only an approval for the exact canonical review input.

    Todo id and review type are routing metadata, not artifact identity.  A
    changed bundle hash, revision, payload, option set, or evidence snapshot is
    a new approval object and must interrupt again.  Rejected/feedback/no
    response is likewise never reused.
    """
    review_type = str(review_input.get("review_type") or "")
    if not review_type:
        return None
    todo = _current_todo(state)
    todo_id = str((todo or {}).get("id") or state.get("current_todo") or "")
    if not todo_id:
        return None
    memory = state.get("dbtl_memory") or {}
    attempts = (memory.get("attempts") or {}).get(todo_id) or []
    try:
        current_fingerprint = _json.dumps(
            review_input,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
    except Exception:
        return None
    for attempt in reversed(attempts):
        if str(attempt.get("tool_name") or "") != "request_expert_review":
            continue
        tool_input = attempt.get("tool_input") or {}
        if str(tool_input.get("review_type") or "") != review_type:
            continue
        try:
            historical_fingerprint = _json.dumps(
                tool_input,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            )
        except Exception:
            return None
        if historical_fingerprint != current_fingerprint:
            logger.info(
                "[tools_node] prior approval input changed; review must be "
                f"re-requested (todo={todo_id}, review_type={review_type})"
            )
            return None
        output = attempt.get("output")
        parsed = _parse_structured_value(output) if output is not None else None
        candidate = parsed if parsed is not None else output
        if _review_response_is_approved(
            candidate,
            str(output) if output else None,
            review_card=tool_input,
        ):
            logger.info(
                f"[tools_node] reuse exact-input approved review decision "
                f"(todo={todo_id}, review_type={review_type})"
            )
            return candidate
        # A latest non-approved review of the same type requires another review.
        return None
    return None


def _review_response_is_cancel(
    response: Any,
    *,
    review_card: Mapping[str, Any],
) -> bool:
    """Return whether the exact submitted card action declares cancel effect."""

    return review_decision_has_effect(
        response,
        review_card=review_card,
        effect="cancel",
    )


def _extract_soft_warnings(review_input: Any) -> list[str]:
    """Collect non-blocking (soft) warning strings from a review payload.

    Looks in the common shapes producers use: ``warnings`` / ``soft_warnings``
    at the top level or nested under ``data`` / ``validation`` (dict-of-list or
    list-of-str). Blocking errors are intentionally NOT collected here.
    """

    found: list[str] = []
    seen: set[str] = set()

    def _add(value: Any) -> None:
        if isinstance(value, str):
            text = value.strip()
            if text and text not in seen:
                seen.add(text)
                found.append(text)
        elif isinstance(value, dict):
            for item in value.values():
                _add(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                _add(item)

    def _scan(container: Any, depth: int = 0) -> None:
        if depth > 4 or not isinstance(container, dict):
            return
        for key in ("warnings", "soft_warnings", "accepted_warnings"):
            if key in container:
                _add(container.get(key))
        for nested_key in ("data", "validation", "result", "report"):
            nested = container.get(nested_key)
            if isinstance(nested, dict):
                _scan(nested, depth + 1)

    _scan(review_input)
    return found


def _is_v9_review_todo(todo: dict[str, Any] | None) -> bool:
    if not todo:
        return False
    contract = todo_contract(todo)
    context = todo.get("context") if isinstance(todo.get("context"), dict) else {}
    return (
        contract.get("mode") == "review"
        # The consolidated automation stage is build_and_confirm, with confirmation
        # inside the same Todo. Rejection must repair and re-review that same stage.
        or contract.get("mode") == "build_and_confirm"
        or todo.get("mode") == "build_and_confirm"
        or bool(context.get("build_and_confirm"))
        or contract.get("todo_type") == "code_design_review"
        or bool(context.get("review_only"))
    )


def _extract_review_feedback(response: Any, output: str) -> str:
    if isinstance(response, str) and response.startswith("feedback:"):
        return response[len("feedback:"):].strip()
    if isinstance(response, dict):
        for key in ("feedback", "reason", "comment", "message", "summary"):
            value = response.get(key)
            if value:
                return str(value).strip()
    return str(output or response or "review_rejected").strip()


def _phase_plan_from_todos(todos: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build one outward phase row per canonical absolute phase.

    Repair and re-review Todos are internal attempts of the same phase.  They
    must never become extra numbered business phases in the UI/state contract.
    """

    phase_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    status_priority = {
        "running": 60,
        "pending": 50,
        "planned": 40,
        "done": 30,
        "accepted_with_risk": 30,
        "failed": 20,
        "cancelled": 10,
        "superseded": 0,
    }
    for todo in sorted(
        todos,
        key=lambda item: (
            int(item.get("phase_index") or 0),
            int(item.get("phase_revision") or 1),
            str(item.get("phase_id") or ""),
            str(item.get("id") or ""),
        ),
    ):
        phase_id = todo.get("phase_id")
        if not phase_id:
            continue
        context = todo.get("context") if isinstance(todo.get("context"), dict) else {}
        workflow = str(todo.get("workflow") or context.get("workflow") or "")
        workflow_instance = str(
            todo.get("workflow_instance_id")
            or context.get("workflow_instance_id")
            or ""
        )
        key = (workflow, workflow_instance, str(phase_id))
        item = {
            "workflow_name": workflow or None,
            "workflow_instance_id": workflow_instance or None,
            "phase_id": phase_id,
            "phase_template_id": todo.get("phase_template_id")
            or context.get("phase_template_id"),
            "phase_name": (
                context.get("canonical_phase_name")
                or todo.get("phase_name")
                or todo.get("name")
                or ""
            ),
            "phase_index": todo.get("phase_index"),
            "phase_total": todo.get("phase_total"),
            "phase_status": todo.get("phase_status") or todo.get("status"),
            "validation_status": todo.get("validation_status"),
            "validation_summary": todo.get("validation_summary"),
            "phase_revision": todo.get("phase_revision") or 1,
            "entry_artifact": todo.get("entry_artifact"),
            "stage_skill": todo.get("stage_skill"),
            "review_type": context.get("review_type"),
            "expected_outputs": context.get("expected_outputs", []),
            "is_active": False,
            "plan_action": todo.get("plan_action"),
        }
        previous = phase_by_key.get(key)
        current_rank = status_priority.get(str(item["phase_status"]), 0)
        previous_rank = status_priority.get(
            str((previous or {}).get("phase_status") or ""), 0
        )
        if previous is None or current_rank > previous_rank or (
            current_rank == previous_rank
            and int(item.get("phase_revision") or 1)
            >= int(previous.get("phase_revision") or 1)
        ):
            phase_by_key[key] = item

    phase_items = sorted(
        phase_by_key.values(),
        key=lambda item: (
            int(item.get("phase_index") or 0),
            str(item.get("phase_id") or ""),
        ),
    )
    for item in phase_items:
        item["is_active"] = item.get("phase_status") in {"pending", "running"}
    return phase_items


def _build_repair_todos_after_rejected_review(
    state: AgentState,
    *,
    review_todo: dict[str, Any],
    review_input: Any,
    review_response: Any,
    review_output: str,
) -> dict[str, Any]:
    """Return rejected-review findings to the Planner without authoring science.

    The runtime owns only the control invariant: the rejected review and every
    not-yet-executed row at or after that phase are superseded, so no downstream
    Todo can run. The Planner must use the request, workflow/skill context,
    frozen artifact contract, and reviewer findings to author the next
    same-phase revision.
    """

    todos = [dict(todo) for todo in list(state.get("todos") or [])]
    current_id = str(review_todo.get("id") or state.get("current_todo") or "")
    context = (
        dict(review_todo.get("context"))
        if isinstance(review_todo.get("context"), dict)
        else {}
    )
    repair_contract = (
        copy.deepcopy(context.get("repair_contract"))
        if isinstance(context.get("repair_contract"), dict)
        else {}
    )
    workflow = str(
        review_todo.get("workflow") or context.get("workflow") or ""
    ).strip()
    workflow_instance_id = str(
        review_todo.get("workflow_instance_id")
        or context.get("workflow_instance_id")
        or ""
    ).strip()
    phase_id = str(
        review_todo.get("phase_id")
        or context.get("phase_id")
        or context.get("stage_phase_id")
        or ""
    ).strip()
    phase_index = int(
        review_todo.get("phase_index") or context.get("phase_index") or 0
    )
    phase_total = int(
        review_todo.get("phase_total") or context.get("phase_total") or 0
    )
    current_revision = int(
        review_todo.get("phase_revision")
        or context.get("phase_revision")
        or 1
    )
    stage = str(
        review_todo.get("stage")
        or context.get("stage")
        or repair_contract.get("stage")
        or ""
    ).strip()
    stage_skill = str(
        review_todo.get("stage_skill")
        or context.get("stage_skill")
        or repair_contract.get("stage_skill")
        or ""
    ).strip()
    review_type = str(
        (review_input.get("review_type") if isinstance(review_input, dict) else "")
        or context.get("review_type")
        or ""
    ).strip()
    feedback = _extract_review_feedback(review_response, review_output)
    blocked_todo_ids: list[str] = []

    for todo in todos:
        todo_context = (
            dict(todo.get("context"))
            if isinstance(todo.get("context"), dict)
            else {}
        )
        todo_id = str(todo.get("id") or "")
        todo_workflow = str(
            todo.get("workflow") or todo_context.get("workflow") or ""
        ).strip()
        todo_instance = str(
            todo.get("workflow_instance_id")
            or todo_context.get("workflow_instance_id")
            or ""
        ).strip()
        todo_phase_index = int(
            todo.get("phase_index") or todo_context.get("phase_index") or 0
        )
        same_instance = (
            todo_workflow == workflow
            and (
                not workflow_instance_id
                or todo_instance == workflow_instance_id
            )
        )
        is_current_review = todo_id == current_id
        is_unfinished_at_or_after_rejection = (
            same_instance
            and str(todo.get("status") or "")
            not in {"done", "failed", "cancelled", "superseded"}
            and (
                is_current_review
                or phase_index <= 0
                or todo_phase_index <= 0
                or todo_phase_index >= phase_index
            )
        )
        if not (is_current_review or is_unfinished_at_or_after_rejection):
            continue

        todo["status"] = "superseded"
        if todo.get("phase_id") or todo_context.get("phase_id"):
            todo["phase_status"] = "superseded"
        todo["validation_status"] = "fail"
        todo["validation_summary"] = (
            "review_rejected"
            if is_current_review
            else "blocked_by_pending_review_repair"
        )
        todo["result"] = (
            "The review was rejected and requires a Planner-authored "
            "same-phase revision."
            if is_current_review
            else "Superseded because an earlier phase review was rejected."
        )
        if is_current_review:
            todo_context["review_result"] = {
                "decision": "rejected",
                "feedback": feedback,
                "review_output": review_output,
            }
        todo_context["pending_review_repair"] = {
            "source_review_todo_id": current_id,
            "phase_id": phase_id or None,
            "required_phase_revision": current_revision + 1,
        }
        todo["context"] = todo_context
        if todo_id:
            blocked_todo_ids.append(todo_id)

    normalize_todo_phase_statuses(todos)
    repair_request = {
        "schema_version": "review_repair_request.v1",
        "status": "pending_planner_revision",
        "plan_action": "revise_phase",
        "source_review_todo_id": current_id,
        "workflow": workflow or None,
        "workflow_instance_id": workflow_instance_id or None,
        "phase_id": phase_id or None,
        "phase_index": phase_index,
        "phase_total": phase_total,
        "required_phase_revision": current_revision + 1,
        "stage": stage or None,
        "stage_skill": stage_skill or None,
        "review_type": review_type or None,
        "findings": {
            "decision": "rejected",
            "feedback": feedback,
            "review_output": review_output,
        },
        "repair_contract": repair_contract,
        "blocked_todo_ids": list(dict.fromkeys(blocked_todo_ids)),
        "runtime_invariants": {
            "same_workflow_instance": True,
            "same_phase": True,
            "no_downstream_skip": True,
            "minimum_phase_revision": current_revision + 1,
        },
    }

    return {
        "todos": sorted(
            todos,
            key=lambda item: (
                int(item.get("phase_index") or 0),
                str(item.get("id") or ""),
            ),
        ),
        "current_todo": None,
        "active_phase": None,
        "phase_plan": _phase_plan_from_todos(todos),
        "plan_action": "revise_phase",
        "routing_plan_action": "revise_phase",
        "review_repair_request": repair_request,
    }


def _summarize_tool_run(run_item: Dict[str, Any], lang: str | None = None) -> str:
    lang = normalize_language(lang if lang is not None else _run_language.get())
    name = str(run_item.get("name") or "")
    is_error = run_item.get("status") == "error"
    payload = _parse_json_payload(run_item.get("output")) or {}
    check = None
    if run_item.get("status") == "done" and not run_item.get("error"):
        check = compare_observation(run_item.get("input"), run_item.get("output"))
    if check is not None:
        return observation_summary(check)
    outcome_transition = _recorded_skill_outcome_transition(run_item)
    if outcome_transition is not None:
        summary = str(outcome_transition.get("summary") or "").strip()
        if summary:
            return summary

    if name == "read_skill_file":
        return (
            t("toolsum.skill_load_failed", lang)
            if is_error
            else t("toolsum.skill_loaded", lang)
        )

    if name == "run_command":
        if is_error:
            error = str(payload.get("error") or run_item.get("error") or "").strip()
            return (
                t("toolsum.analysis_failed", lang, error=error[:120])
                if error
                else t("toolsum.analysis_failed_plain", lang)
            )
        summary = str(payload.get("summary") or "").strip()
        status = str(payload.get("status") or "").strip().lower()
        if summary:
            return t("toolsum.analysis_done", lang, summary=summary[:160])
        if status == "success":
            return t("toolsum.analysis_done_data", lang)
        return t("toolsum.analysis_done_generic", lang)

    if name == "run_code":
        if is_error:
            error = str(payload.get("error") or run_item.get("error") or "").strip()
            return (
                t("toolsum.data_failed", lang, error=error[:120])
                if error
                else t("toolsum.data_failed_plain", lang)
            )
        summary = str(payload.get("summary") or "").strip()
        return (
            t("toolsum.data_done", lang, summary=summary[:160])
            if summary
            else t("toolsum.data_done_plain", lang)
        )

    if name == "download_file_from_server_to_sandbox":
        return t("toolsum.download_done", lang)

    if name == "upload_file_from_sandbox_to_server":
        return t("toolsum.upload_done", lang)

    if name == "request_expert_review":
        if str(payload.get("status") or "").strip() == "skill_recovery_required":
            return str(payload.get("summary") or t("toolsum.review_done", lang))
        return t("toolsum.review_done", lang)

    if is_error:
        error = str(payload.get("error") or run_item.get("error") or "").strip()
        return (
            t("toolsum.step_failed", lang, error=error[:120])
            if error
            else t("toolsum.step_failed_plain", lang)
        )

    return t("toolsum.step_done", lang)


def _parse_json_payload(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        return None
    try:
        parsed = _json.loads(value)
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


def _current_todo(state: AgentState) -> Dict[str, Any] | None:
    current_todo_id = state.get("current_todo")
    for todo in state.get("todos") or []:
        if todo.get("id") == current_todo_id:
            return todo
    return None


def _declared_validator_directive(
    todo: Mapping[str, Any] | None, missing: list[str]
) -> str | None:
    """Name the exact validator command the plan already declared.

    When a review is blocked only because a validator pass is missing, the
    executor otherwise re-requests the same review without running the validator
    (observed with weaker models). The planner records the producer/validator
    scripts in a ``*_command_contract`` Todo-context entry that no other runtime
    code surfaces; restate it as a concrete run_command directive so the executor
    runs the validator instead of looping on the review.
    """
    if "validator_pass" not in missing:
        return None
    context = (
        todo.get("context")
        if isinstance(todo, Mapping) and isinstance(todo.get("context"), Mapping)
        else {}
    )
    for key, value in context.items():
        if not (
            isinstance(key, str)
            and key.endswith("_command_contract")
            and isinstance(value, Mapping)
        ):
            continue
        validator_script = str(value.get("validator_script") or "").strip()
        if not validator_script:
            continue
        runner_script = str(value.get("runner_script") or "").strip() or "the producer"
        args = " ".join(str(a) for a in (value.get("validator_required_args") or []))
        return (
            f"Run the declared validator before requesting this review: with "
            f"run_command, execute `{validator_script} {args}`".rstrip()
            + f" on the design JSON that {runner_script} wrote, and obtain a pass. "
            "Producing the design alone does not satisfy the review contract; do "
            "not re-request approval until the validator has passed."
        )
    return None


def _nested_payload(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    parsed_values = _embedded_structured_values(value)
    if len(parsed_values) == 1:
        return parsed_values[0]
    if parsed_values:
        return parsed_values
    return value


def _status_payloads(value: Any) -> list[tuple[str, dict[str, Any]]]:
    statuses: list[tuple[str, dict[str, Any]]] = []
    for payload in _iter_tool_payloads(value):
        status = _payload_status(payload)
        if status:
            statuses.append((status, payload))
    return statuses


def _find_status(value: Any, *, depth: int = 0) -> str | None:
    del depth  # retained for compatibility with older internal callers
    statuses = _status_payloads(value)
    if not statuses:
        return None

    priority_groups = (
        _FAILED_STATUS_VALUES,
        _REQUIRES_INPUT_STATUS_VALUES,
        _REQUIRES_REVIEW_STATUS_VALUES,
        _WARN_STATUS_VALUES,
        _PASS_STATUS_VALUES,
    )
    for group in priority_groups:
        for status, _payload in statuses:
            if status in group:
                return status
    return statuses[0][0]


def _find_status_payload(value: Any, *, depth: int = 0) -> dict[str, Any] | None:
    """Return the nested structured payload that carries an actionable status."""
    del depth  # retained for compatibility with older internal callers
    statuses = _status_payloads(value)
    for group in (_REQUIRES_INPUT_STATUS_VALUES, _REQUIRES_REVIEW_STATUS_VALUES):
        for status, payload in statuses:
            if status in group:
                return payload
    return None


def _missing_fields_from_payload(payload: Any) -> list[str]:
    if not isinstance(payload, dict):
        return []

    fields: list[str] = []
    for key in _STRUCTURED_INPUT_REQUIREMENT_KEYS:
        raw = payload.get(key)
        if isinstance(raw, str):
            code = _exact_input_requirement_code(raw)
            if code:
                fields.append(code)
            continue
        if not isinstance(raw, list):
            continue
        for item in raw:
            candidate = (
                item.get("code")
                if key == "required_inputs" and isinstance(item, Mapping)
                else item
            )
            code = _exact_input_requirement_code(candidate)
            if code:
                fields.append(code)

    unresolved = payload.get("unresolved")
    if isinstance(unresolved, list):
        for item in unresolved:
            if not isinstance(item, Mapping):
                continue
            code = _exact_input_requirement_code(item.get("code"))
            if code:
                fields.append(code)
    return list(dict.fromkeys(fields))


def _normalized_blocker_owner(value: Any) -> str:
    normalized = str(value or "").strip().lower()
    if normalized in {"agent", "ai", "runtime", "system", "workflow"}:
        return "system"
    if normalized in {"expert", "human", "operator", "user"}:
        return "user"
    return ""


def _input_required_review_layers(review_input: Any) -> list[dict[str, Any]]:
    """Return the bounded structured layers relevant to an input review."""

    if not isinstance(review_input, dict):
        return []
    layers = [review_input]
    data = review_input.get("data")
    if isinstance(data, dict):
        layers.insert(0, data)
        for key in ("review", "review_payload"):
            nested = _parse_structured_value(data.get(key))
            if isinstance(nested, dict):
                layers.insert(0, nested)
    return layers


def _exact_input_requirement_code(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    code = value.strip()
    if (
        not code
        or not _EXACT_INPUT_REQUIREMENT_CODE_RE.fullmatch(code)
        or code.casefold() in _NON_SPECIFIC_INPUT_REQUIREMENT_CODES
    ):
        return ""
    return code


def _structured_input_review_requirements(
    review_input: Any,
) -> tuple[list[str], str | None]:
    """Extract exact missing-input codes without accepting prose placeholders.

    A direct ``request_expert_review`` call is model-authored. Requiring a
    machine-readable list here prevents the frontend from falling back to an
    opaque "unspecified fields" prompt. ``required_inputs`` and ``unresolved``
    may use objects carrying an exact ``code`` value. A redundant malformed
    legacy field cannot invalidate exact codes already supplied elsewhere in
    the same payload.
    """

    requirements: list[str] = []
    malformed_keys: list[str] = []
    for layer in _input_required_review_layers(review_input):
        for key in _STRUCTURED_INPUT_REQUIREMENT_KEYS:
            if key not in layer:
                continue
            raw = layer.get(key)
            if raw in (None, []):
                continue
            if not isinstance(raw, list):
                malformed_keys.append(key)
                continue
            valid_codes: list[str] = []
            malformed_item = False
            for item in raw:
                candidate = (
                    item.get("code")
                    if key == "required_inputs" and isinstance(item, Mapping)
                    else item
                )
                code = _exact_input_requirement_code(candidate)
                if code:
                    valid_codes.append(code)
                else:
                    malformed_item = True
            requirements.extend(valid_codes)
            if malformed_item or not valid_codes:
                malformed_keys.append(key)

        if "unresolved" not in layer:
            continue
        unresolved = layer.get("unresolved")
        if unresolved in (None, []):
            continue
        if not isinstance(unresolved, list):
            malformed_keys.append("unresolved")
            continue
        codes: list[str] = []
        malformed_item = False
        for blocker in unresolved:
            code = (
                _exact_input_requirement_code(blocker.get("code"))
                if isinstance(blocker, Mapping)
                else ""
            )
            if not code:
                malformed_item = True
                continue
            codes.append(code)
        requirements.extend(codes)
        if malformed_item or not codes:
            malformed_keys.append("unresolved")

    unique_requirements = list(dict.fromkeys(requirements))
    # Exact codes are authoritative. Some legacy producers redundantly emit a
    # prose or object-shaped alias beside them; rejecting the entire card in
    # that case caused a correct user-owned boundary to loop forever.
    if unique_requirements:
        return unique_requirements, None
    if malformed_keys:
        return [], f"malformed_{malformed_keys[0]}"
    return [], "missing_structured_requirements"


def _input_required_review_owner(review_input: Any) -> str:
    """Return ``system`` or ``user`` only when the payload declares ownership."""

    layers = _input_required_review_layers(review_input)
    owners = {
        _normalized_blocker_owner(layer.get(key))
        for layer in layers
        for key in ("decision_owner", "owner")
        if layer.get(key) is not None
    }
    owners.discard("")

    if any(
        layer.get("recoverable_by_agent") is True
        or layer.get("agent_owned") is True
        for layer in layers
    ):
        owners.add("system")

    blocker_owners: set[str] = set()
    for layer in layers:
        unresolved = layer.get("unresolved")
        if not isinstance(unresolved, list):
            continue
        for blocker in unresolved:
            if not isinstance(blocker, dict):
                continue
            owner = _normalized_blocker_owner(
                blocker.get("decision_owner") or blocker.get("owner")
            )
            if owner:
                blocker_owners.add(owner)
    if blocker_owners == {"system"}:
        owners.add("system")
    elif "user" in blocker_owners:
        owners.add("user")

    # Conflicting ownership is not safe to present as a purely user-owned
    # request. The executor must separate system repair from the real user
    # decision and submit a new card for the latter.
    if "system" in owners:
        return "system"
    if "user" in owners:
        return "user"
    return ""


def _input_required_review_guard_payload(
    review_input: Any,
) -> dict[str, Any] | None:
    """Reject non-user-actionable or structurally vague input-review calls.

    This guard applies only to direct input-required review calls. It does not
    approve anything, and it leaves scientific approval/selection review types
    untouched.
    """

    if not isinstance(review_input, dict):
        return None
    review_type = str(review_input.get("review_type") or "").strip().lower()
    if review_type not in _INPUT_REQUIRED_REVIEW_TYPES:
        return None

    layers = _input_required_review_layers(review_input)
    source_outcome = next(
        (
            str(layer.get("source_outcome") or "").strip()
            for layer in layers
            if str(layer.get("source_outcome") or "").strip()
        ),
        "",
    )
    ranked_candidates_remaining = (
        source_outcome.casefold() == "ranked_candidates_remaining"
    )
    owner = _input_required_review_owner(review_input)
    requirements, requirement_error = _structured_input_review_requirements(
        review_input
    )

    if ranked_candidates_remaining or owner == "system":
        instruction = (
            "Do not interrupt the user. Continue bounded source recovery from "
            "the resolver payload: fetch the next untried accession from "
            "recovery.next_candidate or recovery.next_fetch_accessions, preserve "
            "the requested target and metadata rank, and rerun the identity "
            "resolver. Request an exact accession or FASTA from the user only "
            "after ranked-candidate recovery is exhausted and a new resolver "
            "result explicitly assigns the decision to the user."
            if ranked_candidates_remaining
            else (
                "Do not interrupt the user. Resolve the listed inputs from the "
                "current tool result, workspace artifacts, prior approved "
                "evidence, or the assigned upstream skill, then rerun the failed "
                "producer. If existing evidence cannot resolve a genuinely "
                "user-owned fact, submit a new input-required review that names "
                "only that fact with exact structured codes and concrete actions."
            )
        )
        return {
            "status": "invalid_expert_review_input_contract",
            "tool": "request_expert_review",
            "error_type": "agent_owned_input_review_forbidden",
            "review_type": review_type,
            "decision_owner": "agent" if ranked_candidates_remaining else "system",
            "source_outcome": source_outcome or None,
            "missing_fields": requirements,
            "requirement_contract_error": requirement_error,
            "retryable": True,
            "fallback_allowed": False,
            "instruction": instruction,
        }

    if requirement_error:
        return {
            "status": "invalid_expert_review_input_contract",
            "tool": "request_expert_review",
            "error_type": "missing_exact_user_input_requirements",
            "review_type": review_type,
            "decision_owner": owner or "undeclared",
            "missing_fields": requirements,
            "requirement_contract_error": requirement_error,
            "retryable": True,
            "fallback_allowed": False,
            "instruction": (
                "Do not interrupt the user with an unspecified input request. "
                "Rebuild request_expert_review.data with a non-empty JSON list "
                "of exact field codes in missing_fields, required_inputs, or "
                "missing_inputs, or with unresolved objects that each contain "
                "an exact code. Set decision_owner=user for a genuine user-only "
                "fact and provide an option or input control that collects each "
                "named field."
            ),
        }

    return None


_INPUT_COLLECTION_PARAM_TYPES = {
    "number",
    "select",
    "slider",
    "string",
    "text",
    "textarea",
}


def _review_action_collects_input(option: Any) -> bool:
    """Return whether an action explicitly declares an input transport."""

    if not isinstance(option, Mapping):
        return False
    if not str(option.get("id") or "").strip():
        return False
    resume_kind = str(option.get("resume_kind") or "").strip()
    params = option.get("params")
    if resume_kind == "typed_params" and isinstance(params, list) and any(
        isinstance(param, Mapping)
        and bool(
            _exact_input_requirement_code(param.get("name"))
            or _exact_input_requirement_code(param.get("key"))
        )
        and str(param.get("type") or "").strip().casefold()
        in _INPUT_COLLECTION_PARAM_TYPES
        for param in params
    ):
        return True
    return bool(
        resume_kind == "verified_upload"
        and isinstance(option.get("upload_policy"), Mapping)
    )


def _input_required_review_actionability_guard_payload(
    review_input: Any,
) -> dict[str, Any] | None:
    """Reject a user-owned input boundary that has no usable UI control.

    This check is intentionally run after option normalization. Otherwise a
    label-only model action can look non-empty here and then disappear before
    ``interrupt()``, which is the exact empty-card failure this guard prevents.
    """

    if not isinstance(review_input, dict):
        return None
    review_type = str(review_input.get("review_type") or "").strip().lower()
    if review_type not in _INPUT_REQUIRED_REVIEW_TYPES:
        return None
    if _input_required_review_owner(review_input) != "user":
        return None

    options = _normalize_scalar_review_options(review_input.get("options"))
    if any(_review_action_collects_input(option) for option in options):
        return None

    requirements, requirement_error = _structured_input_review_requirements(
        review_input
    )
    return {
        "status": "invalid_expert_review_input_contract",
        "tool": "request_expert_review",
        "error_type": "missing_user_input_control",
        "review_type": review_type,
        "decision_owner": "user",
        "missing_fields": requirements,
        "requirement_contract_error": requirement_error,
        "retryable": True,
        "fallback_allowed": False,
        "instruction": (
            "Do not interrupt the user with an empty or non-collecting input "
            "card. Add at least one normalized action with a stable scalar id "
            "and either typed params, a supported upload/paste/clarification "
            "control, or an exact scalar choice for the named field."
        ),
    }


def _enrich_unresolved_blockers(
    payload: dict[str, Any],
) -> list[dict[str, Any]]:
    """Preserve structured blockers and add missing ownership/remediation.

    Explicit producer fields always win. This normalization keeps old compiler
    and checkpoint payloads readable without weakening fail-closed behavior.
    """

    raw = payload.get("unresolved")
    if not isinstance(raw, list):
        return []
    payload_owner = _normalized_blocker_owner(
        payload.get("owner") or payload.get("decision_owner")
    )
    blockers: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        blocker = dict(item)
        code = str(blocker.get("code") or "").strip()
        message = str(blocker.get("message") or "").strip()
        if not code and not message:
            continue
        declared_owner = _normalized_blocker_owner(
            blocker.get("owner") or blocker.get("decision_owner")
        )
        owner = declared_owner or payload_owner or "system"
        remediation = str(blocker.get("remediation") or "").strip()
        blocker["code"] = code or "unresolved_input"
        blocker["message"] = message or blocker["code"]
        blocker["owner"] = owner
        if remediation:
            blocker["remediation"] = remediation
        else:
            blocker["remediation"] = (
                "The producing tool must declare an exact remediation before "
                "this blocker can be presented."
            )
            blocker["interaction_contract_error"] = (
                "missing_blocker_remediation"
            )
        if not declared_owner and not payload_owner:
            blocker["interaction_contract_error"] = (
                "missing_blocker_owner"
            )
        blockers.append(blocker)
    return blockers


def _terminal_vector_source_fallback_receipt_is_valid(
    payload: Any,
    todo: Any,
) -> bool:
    """Validate the aggregate proof that user fallback is truly last.

    Individual provider-attempt rows do not prove adapter coverage: one
    SnapGene source can emit detail and download rows, while one ENA name
    source can emit several exact-record rows.  This receipt therefore binds
    stable aggregate source IDs and fails closed on suppression, remaining
    sources, configuration errors, or an unverified recommendation handoff.
    """

    if not isinstance(payload, Mapping):
        return False
    receipt = payload.get("source_exhaustion")
    if not isinstance(receipt, Mapping):
        return False
    configured = receipt.get("configured_source_ids")
    attempted = receipt.get("attempted_source_ids")
    outcomes = receipt.get("terminal_outcomes")
    missing_fields = _missing_fields_from_payload(dict(payload))
    if (
        receipt.get("schema_version") != "vector_source_exhaustion.v1"
        or receipt.get("complete") is not True
        or receipt.get("local_evidence_checked") is not True
        or not isinstance(configured, list)
        or not configured
        or not isinstance(attempted, list)
        or set(map(str, configured)) != set(map(str, attempted))
        or receipt.get("remaining_source_ids") != []
        or receipt.get("suppressed_source_ids") != []
        or receipt.get("configuration_errors") != []
        or receipt.get("eligible_candidate_count") != 0
        or payload.get("fallback_allowed") is not True
        or payload.get("retryable") is not False
        or str(payload.get("decision_owner") or "").strip().lower() != "user"
        or missing_fields != ["exact_vector_sequence_source"]
    ):
        return False
    resolution_state = str(payload.get("resolution_state") or "").strip()
    if (
        resolution_state
        not in {
            "provider_binding_failed",
            "sources_unavailable",
            "exact_source_required",
        }
        or receipt.get("resolution_state") != resolution_state
    ):
        return False
    if not isinstance(outcomes, list) or {
        str(item.get("source_id") or "")
        for item in outcomes
        if isinstance(item, Mapping)
    } != set(map(str, configured)):
        return False
    if any(
        not isinstance(item, Mapping)
        or str(item.get("outcome") or "")
        not in {"no_match", "unavailable", "invalid_record"}
        for item in outcomes
    ):
        return False
    identity_basis = str(receipt.get("identity_basis") or "").strip()
    if _todo_uses_autonomous_vector_resolution(todo):
        return identity_basis == "frozen_recommendation_handoff"
    return identity_basis in {"frozen_recommendation_handoff", "explicit_query"}


def _terminal_vector_source_fallback_is_runtime_bound(
    state: AgentState,
    payload: Any,
    todo: Any,
) -> bool:
    """Bind a fallback card to the newest direct resolver run in this Todo."""

    if not _terminal_vector_source_fallback_receipt_is_valid(payload, todo):
        return False
    current_todo_id = str(state.get("current_todo") or "").strip()
    if not current_todo_id:
        return False

    def resolved_artifact(value: Any) -> dict[str, Any] | None:
        if not isinstance(value, Mapping):
            return None
        matches = [
            item
            for item in value.get("output_artifacts") or []
            if isinstance(item, Mapping) and item.get("role") == "resolved_vector"
        ]
        if len(matches) != 1:
            return None
        item = dict(matches[0])
        if not (
            _STRICT_RUNTIME_ARTIFACT_SHA256_RE.fullmatch(
                str(item.get("sha256") or "").strip().lower()
            )
            and _STRICT_RUNTIME_ARTIFACT_SHA256_RE.fullmatch(
                str(item.get("payload_sha256") or "").strip().lower()
            )
        ):
            return None
        return item

    submitted_artifact = resolved_artifact(payload)
    if submitted_artifact is None:
        return False

    runs: list[Mapping[str, Any]] = []
    for step in list(state.get("steps") or []):
        if not isinstance(step, Mapping) or str(
            step.get("todo_id") or ""
        ).strip() != current_todo_id:
            continue
        runs.extend(
            item
            for item in (step.get("tool_runs") or [])
            if isinstance(item, Mapping)
        )

    resolver_index = -1
    resolver_tokens: list[str] | None = None
    resolver_run: Mapping[str, Any] | None = None
    for index in range(len(runs) - 1, -1, -1):
        run_item = runs[index]
        if str(run_item.get("name") or "") != "run_command":
            continue
        tokens = _canonical_vector_sequence_resolver_tokens(
            run_item.get("input")
            if isinstance(run_item.get("input"), dict)
            else None
        )
        if tokens is not None:
            resolver_index = index
            resolver_tokens = tokens
            resolver_run = run_item
            break
    if resolver_run is None or resolver_tokens is None:
        return False

    # The newest direct resolver supersedes every older result. Never resurrect
    # an earlier terminal receipt after a later retry.
    produced = _find_status_payload(resolver_run.get("output")) or {}
    if not _terminal_vector_source_fallback_receipt_is_valid(produced, todo):
        return False
    for key in (
        "resolution_state",
        "decision_owner",
        "fallback_allowed",
        "retryable",
        "missing_fields",
        "source_exhaustion",
    ):
        if payload.get(key) != produced.get(key):
            return False
    if submitted_artifact != resolved_artifact(produced):
        return False

    receipt = produced.get("source_exhaustion")
    identity_basis = str(
        receipt.get("identity_basis") if isinstance(receipt, Mapping) else ""
    ).strip()
    if identity_basis != "frozen_recommendation_handoff":
        return True

    required_resolver_options = (
        "--requested-vector",
        "--official-provider-catalog",
        "--provider-catalog-record-id",
        "--expected-provider-catalog-sha256",
        "--expected-file-sha256",
        "--expected-sequence-sha256",
        "--expected-canonical-circular-sha256",
        "--expected-junction-profile-id",
    )
    resolver_values = {
        option: _command_option_values(resolver_tokens, option)
        for option in required_resolver_options
    }
    if any(len(values) != 1 for values in resolver_values.values()):
        return False

    recommender_run: Mapping[str, Any] | None = None
    recommender_tokens: list[str] | None = None
    for index in range(resolver_index - 1, -1, -1):
        run_item = runs[index]
        if str(run_item.get("name") or "") != "run_command":
            continue
        tokens = _canonical_vector_recommender_tokens(
            run_item.get("input")
            if isinstance(run_item.get("input"), dict)
            else None
        )
        if tokens is not None:
            recommender_run = run_item
            recommender_tokens = tokens
            break
    if recommender_run is None or recommender_tokens is None:
        return False
    # ``ready_for_resolution`` is an intermediate handoff status, not an
    # actionable review/input status.  ``_find_status_payload`` intentionally
    # filters it out, so select this one status explicitly while retaining the
    # same nested/serialized payload handling as the rest of the runtime gate.
    recommendation_status = next(
        (
            status_payload
            for status, status_payload in _status_payloads(
                recommender_run.get("output")
            )
            if status == "ready_for_resolution"
        ),
        {},
    )
    if (
        recommendation_status.get("status") != "ready_for_resolution"
        or recommendation_status.get("selection_required") is not False
        or recommendation_status.get("selection_mode")
        not in _READY_VECTOR_RECOMMENDATION_SELECTION_MODES
        or str(recommendation_status.get("selected_candidate_id") or "").strip()
        != resolver_values["--provider-catalog-record-id"][0]
    ):
        return False

    recommendation_outputs = _command_option_values(
        recommender_tokens,
        "--output",
    )
    recommendation_artifacts = [
        item
        for item in recommendation_status.get("output_artifacts") or []
        if isinstance(item, Mapping)
        and item.get("role") == "vector_recommendation"
    ]
    if (
        len(recommendation_outputs) != 1
        or len(recommendation_artifacts) != 1
        or str(recommendation_artifacts[0].get("path") or "")
        != recommendation_outputs[0]
        or not _STRICT_RUNTIME_ARTIFACT_SHA256_RE.fullmatch(
            str(recommendation_artifacts[0].get("sha256") or "").strip().lower()
        )
        or not _STRICT_RUNTIME_ARTIFACT_SHA256_RE.fullmatch(
            str(
                recommendation_artifacts[0].get("payload_sha256") or ""
            ).strip().lower()
        )
    ):
        return False

    context = todo.get("context") if isinstance(todo, Mapping) else {}
    context = context if isinstance(context, Mapping) else {}
    expected_host = str(
        context.get("confirmed_expression_host")
        or context.get("expression_host")
        or ""
    ).strip()
    expected_use_case = str(
        context.get("vector_use_case") or "protein_expression"
    ).strip()
    recommender_hosts = _command_option_values(
        recommender_tokens,
        "--expression-host",
    )
    recommender_use_cases = _command_option_values(
        recommender_tokens,
        "--use-case",
    )
    if (
        len(recommender_hosts) != 1
        or len(recommender_use_cases) != 1
        or expected_host
        and recommender_hosts[0] != expected_host
        or recommender_use_cases[0] != expected_use_case
    ):
        return False
    declared_vector = str(
        todo.get("target_vector")
        or context.get("target_vector")
        or ""
    ).strip()
    recommender_requested = _command_option_values(
        recommender_tokens,
        "--requested-vector",
    )
    if declared_vector and (
        len(recommender_requested) != 1
        or recommender_requested[0].casefold() != declared_vector.casefold()
    ):
        return False
    if not declared_vector and len(recommender_requested) > 1:
        return False
    return True


def _requires_input_can_be_agent_recovered(
    *,
    state: AgentState,
    run_item: Dict[str, Any],
    status_payload: dict[str, Any],
) -> bool:
    """Return whether a requires_input tool result should loop back to executor.

    User interrupts are for user-only decisions. Missing workflow identity such
    as accession/source organism may be recovered from prior artifacts,
    conversation context, or a rerun of the upstream search skill. Expression
    host is intentionally excluded: it must come from the current Todo's
    explicit host-confirmation path, never a prior workspace or conversation.
    """

    blocking_level = str(status_payload.get("blocking_level") or "").strip().lower()
    decision_owner = str(status_payload.get("decision_owner") or "").strip().lower()
    current_todo = _current_todo(state) or {}

    # The host is a user-owned scientific decision even if a malformed tool
    # labels it as recoverable.  Keep this check ahead of producer hints.
    if is_host_confirmation_todo(current_todo):
        return False

    if _todo_uses_autonomous_vector_resolution(current_todo):
        current_context = (
            current_todo.get("context")
            if isinstance(current_todo.get("context"), Mapping)
            else {}
        )
        if current_context.get("vector_source_user_boundary_required") is True:
            return False
        explicit_user_fallback = (
            _terminal_vector_source_fallback_is_runtime_bound(
                state,
                status_payload,
                current_todo,
            )
        )
        if not explicit_user_fallback and decision_owner in {
            "agent",
            "system",
            "agent_or_user",
        }:
            return True

    if blocking_level in {"soft", "optional", "warning", "non_blocking"}:
        return True
    if decision_owner in {"agent", "system"}:
        return True
    return False


def _agent_recovery_message(
    state: AgentState,
    run_item: Dict[str, Any],
    status_payload: dict[str, Any],
) -> HumanMessage:
    fields = _missing_fields_from_payload(status_payload)
    current_todo = _current_todo(state) or {}
    tool_name = str(run_item.get("name") or "unknown_tool")
    field_text = ", ".join(fields) if fields else "unknown fields"
    error = (
        status_payload.get("error")
        or status_payload.get("message")
        or run_item.get("error")
        or "tool requires input"
    )
    return HumanMessage(
        content=(
            "System Recovery Instruction: The previous tool returned "
            f"status=requires_input from {tool_name}, but the missing fields "
            f"({field_text}) are workflow identity metadata that the agent must "
            "recover before asking the user. Do not ask the user to choose a "
            "tool strategy. Inspect workspace artifacts, prior conversation "
            "context, assigned skill docs, and upstream search/optimization/"
            "primer outputs; if needed rerun the appropriate upstream lookup "
            "or create a trusted metadata artifact only from reviewed evidence. "
            "Then rerun the failed tool with corrected inputs. Ask the user "
            "only if those sources cannot determine the missing facts. "
            f"Current todo: {current_todo.get('name') or state.get('current_todo')}. "
            f"Tool reason: {error}."
        )
    )


def _agent_vector_discovery_message(
    state: AgentState,
    run_item: Dict[str, Any],
    status_payload: Mapping[str, Any] | None = None,
) -> HumanMessage:
    """Steer the executor from a catalog miss into exact public discovery.

    This is intentionally an internal steering message.  It is not rendered
    as a user review and it never treats a display name or catalog metadata as
    sequence evidence.  The next executor action must invoke the canonical
    vector resolver with a bounded exact name/accession (or an already known
    resolver candidate), then let that resolver emit its hash-bound candidate
    or source-exhaustion review.
    """

    payload = status_payload if isinstance(status_payload, Mapping) else {}
    query = payload.get("query") if isinstance(payload.get("query"), Mapping) else {}
    requested_vector = str(
        query.get("requested_vector")
        or payload.get("requested_vector")
        or ""
    ).strip()
    current_todo = _current_todo(state) or {}
    return HumanMessage(
        content=(
            "System Recovery Instruction: vector-recommendation did not find a "
            "host-compatible installed catalog record. This is not a user input "
            "boundary. Continue Agent-owned exact vector discovery with the "
            "canonical vector-sequence-resolution resolver. Use the confirmed "
            "host/use-case and, when available, a bounded exact vector name or "
            "accession; fetch full public records and preserve candidate hashes, "
            "topology, and provenance. Do not invent bases, do not ask the user "
            "to upload a file yet, and do not treat a catalog/name hit as an "
            "approved vector. If multiple exact records are returned, submit the "
            "resolver's hash-bound vector_selection review. Only a complete "
            "vector_source_exhaustion receipt may open the terminal user fallback. "
            f"Current todo: {current_todo.get('name') or state.get('current_todo')}. "
            + (f"Initial vector query: {requested_vector}." if requested_vector else "")
        )
    )


def _dbtl_status_for_tool_run(run_item: Dict[str, Any]) -> str:
    declared_status = _skill_outcome_effect(run_item, "dbtl_status")
    if isinstance(declared_status, str) and declared_status:
        return declared_status
    status = _find_status(run_item.get("output"))
    # ``no_compatible_vector`` is emitted by vector-recommendation when its
    # installed acceleration catalog is insufficient.  It is deliberately
    # agent-owned and retryable; do not let the generic input/review machinery
    # turn it into an exact-source form before vector-sequence-resolution has
    # exhausted public sources.
    for candidate_status, payload in _status_payloads(run_item.get("output")):
        if candidate_status in _AGENT_RECOVERY_STATUS_VALUES:
            return "agent_recovery"
        if (
            candidate_status == "no_compatible_vector"
            and isinstance(payload, Mapping)
            and payload.get("agent_discovery_required") is True
        ):
            return "agent_recovery"
    if status == "no_compatible_vector":
        return "agent_recovery"
    if status in _PASS_STATUS_VALUES:
        return "pass"
    if status in _WARN_STATUS_VALUES:
        return "warn"
    if status in _REQUIRES_INPUT_STATUS_VALUES:
        return "requires_input"
    if status in _REQUIRES_REVIEW_STATUS_VALUES:
        return "requires_review"
    if status in _FAILED_STATUS_VALUES:
        return "fail" if status in {"fail", "failed", "failure"} else "error"
    if run_item.get("status") == "error":
        return "error"
    return "unknown"


def _vector_catalog_miss_requires_user_input(
    state: AgentState,
    run_item: Mapping[str, Any],
) -> bool:
    """Identify a catalog miss that cannot enter autonomous discovery.

    ``no_compatible_vector`` is normally an Agent-owned recovery signal: when
    the user named a vector, the resolver can still perform bounded public
    discovery for that exact name.  A bare workflow request has no vector
    identity to search, though.  Treating that case as an internal retry makes
    the canonical route eventually fail with the opaque
    ``canonical_progression_route_ambiguous`` error.  It is a user boundary:
    ask for an exact vector source (or an upload) with the Skill-owned card.
    """

    payload = next(
        (
            candidate
            for status, candidate in _status_payloads(run_item.get("output"))
            if status == "no_compatible_vector"
        ),
        None,
    )
    if not isinstance(payload, Mapping):
        return False
    # An explicit Agent-owned discovery marker remains internal.  This keeps
    # the established exact-name discovery route unchanged.
    if payload.get("agent_discovery_required") is True:
        return False

    query = payload.get("query") if isinstance(payload.get("query"), Mapping) else {}
    requested = str(
        query.get("requested_vector")
        or payload.get("requested_vector")
        or ""
    ).strip()
    if not requested:
        tool_input = run_item.get("input")
        if isinstance(tool_input, Mapping):
            tokens = _canonical_vector_recommender_tokens(dict(tool_input))
            if tokens is not None:
                values = _command_option_values(tokens, "--requested-vector")
                if len(values) == 1:
                    requested = values[0].strip()
    if not requested:
        todo = _current_todo(state) or {}
        context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
        requested = str(
            todo.get("target_vector")
            or context.get("target_vector")
            or ""
        ).strip()
    return not requested


def _persist_vector_source_user_boundary(state: AgentState) -> dict[str, Any]:
    """Persist the user-owned exact-vector-source boundary on the active Todo."""

    current_todo_id = str(state.get("current_todo") or "").strip()
    if not current_todo_id:
        return {}
    todos = copy.deepcopy(list(state.get("todos") or []))
    matches = [
        todo
        for todo in todos
        if isinstance(todo, dict)
        and str(todo.get("id") or "").strip() == current_todo_id
    ]
    if len(matches) != 1:
        return {}
    todo = matches[0]
    context = (
        dict(todo.get("context"))
        if isinstance(todo.get("context"), Mapping)
        else {}
    )
    if (
        todo.get("vector_source_user_boundary_required") is True
        and context.get("vector_source_user_boundary_required") is True
    ):
        return {}
    todo["vector_source_user_boundary_required"] = True
    context["vector_source_user_boundary_required"] = True
    todo["context"] = context
    return {"todos": todos}


_TOOL_REVIEW_CONTROL_KEYS = {
    "data",
    "options",
    "reasoning",
    "review",
    "review_payload",
    "review_type",
    "summary",
}

def _tool_review_descriptor(status_payload: dict[str, Any]) -> dict[str, Any]:
    """Return an inline tool-authored review descriptor, when present.

    Tools may return either ``review``/``review_payload`` as an object or as a
    JSON-encoded object.  A path such as ``output/foo_review_payload.json`` is
    an artifact reference, not an inline descriptor, and is deliberately left
    to the ordinary payload-data preservation path.
    """

    for key in ("review", "review_payload"):
        parsed = _parse_structured_value(status_payload.get(key))
        if isinstance(parsed, dict) and any(
            field in parsed
            for field in (
                "candidates",
                "data",
                "decision",
                "options",
                "reasoning",
                "results",
                "results_brief",
                "review_type",
                "summary",
            )
        ):
            return parsed
    return {}


def _tool_review_candidate_rows(*payloads: Any) -> list[dict[str, Any]]:
    """Return the first structured candidate collection carried by a result."""

    for payload in payloads:
        if not isinstance(payload, dict):
            continue
        nested_data = _parse_structured_value(payload.get("data"))
        sources = (
            [nested_data, payload]
            if isinstance(nested_data, dict)
            else [payload]
        )
        for source in sources:
            for key in ("candidates", "results_brief", "results"):
                rows = source.get(key)
                if isinstance(rows, list):
                    return [row for row in rows if isinstance(row, dict)]
    return []


def _todo_declares_sequence_selection(todo: dict[str, Any]) -> bool:
    context = todo.get("context") if isinstance(todo.get("context"), dict) else {}
    review_type = str(todo.get("review_type") or context.get("review_type") or "").strip()
    return review_type == "sequence_selection" or bool(
        context.get("requires_sequence_selection_review")
    )


def _explicit_tool_review_type(
    status_payload: dict[str, Any],
    descriptor: dict[str, Any],
) -> str:
    for payload in (descriptor, status_payload):
        value = payload.get("review_type") if isinstance(payload, dict) else None
        if isinstance(value, str) and re.fullmatch(
            r"[A-Za-z0-9_:-]{1,80}", value.strip()
        ):
            return value.strip()
    return ""


def _preserved_tool_review_data(
    status_payload: dict[str, Any],
    descriptor: dict[str, Any],
    *,
    lang: str,
) -> dict[str, Any]:
    """Keep domain payloads for the review UI while dropping runtime plumbing."""

    status_control_keys = set(_TOOL_REVIEW_CONTROL_KEYS)
    # A string-valued review_payload is commonly an artifact reference.  Only
    # consume this key as control metadata when it was parsed as the inline
    # descriptor above; otherwise keep the reference visible in review data.
    if not descriptor:
        status_control_keys.discard("review")
        status_control_keys.discard("review_payload")
    merged: dict[str, Any] = {
        key: value
        for key, value in status_payload.items()
        if key not in status_control_keys
    }

    status_data = _parse_structured_value(status_payload.get("data"))
    if isinstance(status_data, dict):
        merged.update(status_data)

    if descriptor:
        merged.update(
            {
                key: value
                for key, value in descriptor.items()
                if key not in _TOOL_REVIEW_CONTROL_KEYS
            }
        )
        descriptor_data = _parse_structured_value(descriptor.get("data"))
        if isinstance(descriptor_data, dict):
            merged.update(descriptor_data)

    cleaned = _sanitize_user_facing_review_payload(merged, lang=lang)
    return cleaned if isinstance(cleaned, dict) else {}


def _canonical_vector_input_field(value: Any) -> str:
    """Normalize a stable field code without assigning scientific meaning."""

    field = str(value or "").strip().lower().lstrip("-")
    return re.sub(r"[^a-z0-9]+", "_", field).strip("_")


def _vector_input_required_review(
    *,
    current_todo: Mapping[str, Any],
    data: dict[str, Any],
    missing_fields: list[str],
    status: str,
    terminal_source_fallback: bool = False,
) -> dict[str, Any] | None:
    """Build the exact vector input card declared by the producing skill."""

    if status != "requires_input":
        return None
    context = (
        current_todo.get("context")
        if isinstance(current_todo.get("context"), Mapping)
        else {}
    )
    phase_id = str(
        current_todo.get("phase_id") or context.get("phase_id") or ""
    ).strip()
    stage_skill = str(
        current_todo.get("stage_skill") or context.get("stage_skill") or ""
    ).strip()
    if phase_id != "vector-frame-validation" and stage_skill not in {
        "vector-sequence-resolution",
        "vector-assembly-design",
        "insert-frame-validation",
    }:
        return None

    assigned_skills = {
        str(value).strip()
        for value in [
            current_todo.get("stage_skill"),
            context.get("stage_skill"),
            *(current_todo.get("skills") or []),
            *(context.get("skills") or []),
        ]
        if str(value or "").strip()
    }
    materialized, contract_error = _materialize_declared_skill_interaction(
        data,
        expected_kind="input",
        required_fields=missing_fields,
        allowed_skills=assigned_skills or None,
    )
    if materialized is None:
        return {
            "review_type": "requires_input",
            "summary": "The skill interaction contract must be repaired.",
            "reasoning": (
                "The producing tool did not provide a valid hash-bound input "
                "contract, so the runtime cannot safely invent controls."
            ),
            "data": {
                **dict(data),
                "decision_owner": "system",
                "missing_fields": list(missing_fields),
                "interaction_contract_error": contract_error
                or "missing_skill_interaction_declaration",
                "recoverable_by_agent": True,
            },
            "requires_input": True,
            "requires_review": False,
            "force_review": False,
            "options": [],
            "_internal_repair_required": True,
        }
    reference = materialized["interaction_contract"]
    if terminal_source_fallback != (
        reference.get("interaction_id") == "exhausted_exact_vector_source"
    ):
        return {
            "review_type": "requires_input",
            "summary": "The skill interaction contract must be repaired.",
            "reasoning": (
                "The declared vector-source interaction does not match the "
                "verified source-exhaustion state."
            ),
            "data": {
                **dict(data),
                "decision_owner": "system",
                "missing_fields": list(missing_fields),
                "interaction_contract_error": (
                    "vector_source_exhaustion_interaction_mismatch"
                ),
                "recoverable_by_agent": True,
            },
            "requires_input": True,
            "requires_review": False,
            "force_review": False,
            "options": [],
            "_internal_repair_required": True,
        }

    vector_data = dict(data)
    # Preserve the already-confirmed host as display context for a terminal
    # vector-source card. This is guidance only; it never turns a suggested
    # vector name into sequence evidence or changes the exact-source contract.
    confirmed_host = str(
        context.get("confirmed_expression_host")
        or context.get("expression_host")
        or ""
    ).strip()
    if confirmed_host and "expression_host" not in vector_data:
        vector_data["expression_host"] = confirmed_host
    # The original tool event remains the audit source for the rejected token.
    # Do not echo a control ID onto the user-facing replacement card where an
    # executor or legacy client could mistake it for a selectable/vector value.
    vector_data.pop("leaked_controls", None)
    vector_data["missing_fields"] = list(missing_fields)
    vector_data["input_contract_id"] = reference["contract_id"]
    vector_data["input_contract"] = reference
    vector_data["interaction_contract"] = reference
    metadata = materialized.get("contract_metadata")
    if isinstance(metadata, Mapping) and metadata:
        vector_data["vector_input_contract"] = copy.deepcopy(metadata)
    # Replace generic tool/runtime wording while retaining the structured
    # original error in the tool event itself for diagnostics.
    vector_data["error"] = materialized["summary"]
    return {
        "review_type": materialized["review_type"],
        "summary": materialized["summary"],
        "reasoning": materialized["reasoning"],
        "data": vector_data,
        "requires_input": True,
        "requires_review": False,
        "force_review": True,
        "options": materialized["options"],
    }


def _skill_interaction_internal_repair_payload(
    review_input: Mapping[str, Any],
) -> dict[str, Any]:
    data = review_input.get("data")
    data = data if isinstance(data, Mapping) else {}
    contract_error = str(
        data.get("interaction_contract_error")
        or "missing_skill_interaction_declaration"
    )
    authorization_error = contract_error in {
        "skill interaction owner is not assigned to the active Todo",
        "assigned Skill interaction delegation is invalid",
    }
    return {
        "status": "invalid_skill_interaction_contract",
        "decision_owner": "agent",
        "retryable": not authorization_error,
        "fallback_allowed": False,
        "error_type": contract_error,
        "instruction": (
            (
                "Do not rerun the producer or invent replacement controls. The "
                "active Todo's assigned Skill execution contract must authorize "
                "this exact interaction binding before a user interrupt is safe."
            )
            if authorization_error
            else (
                "Rerun the assigned skill producer so it emits a valid "
                "interaction contract ID and exact path/SHA-256 binding. Do not "
                "interrupt the user or invent replacement controls or review copy."
            )
        ),
    }


_VECTOR_IDENTITY_COMMAND_FLAGS = {
    "--requested-vector",
    "--requested_vector",
    "--vector",
    "--vector-name",
    "--vector_name",
    "--vector-accession",
    "--vector_accession",
    "--accession",
}
_VECTOR_IDENTITY_INPUT_KEYS = {
    "requested_vector",
    "vector",
    "vector_name",
    "vector_accession",
    "accession",
}
_MALFORMED_VECTOR_REVIEW_ESCAPE_THRESHOLD = 2
_VECTOR_UPLOAD_ARTIFACT_ID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_VECTOR_FASTA_SUFFIXES = {".fasta", ".fa", ".fna"}
_VECTOR_EMBEDDED_TOPOLOGY_SUFFIXES = {
    ".gb",
    ".gbk",
    ".gbff",
    ".genbank",
    ".dna",
}
_VECTOR_UPLOAD_SOURCE_FORMATS = {
    ".fasta": "fasta",
    ".fa": "fasta",
    ".fna": "fasta",
    ".gb": "genbank",
    ".gbk": "genbank",
    ".gbff": "genbank",
    ".genbank": "genbank",
    ".dna": "snapgene",
}


def _is_vector_input_phase(todo: Any) -> bool:
    if not isinstance(todo, Mapping):
        return False
    context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
    phase_id = str(todo.get("phase_id") or context.get("phase_id") or "").strip()
    stage_skill = str(
        todo.get("stage_skill") or context.get("stage_skill") or ""
    ).strip()
    return phase_id == "vector-frame-validation" or stage_skill in {
        "vector-sequence-resolution",
        "vector-assembly-design",
        "insert-frame-validation",
    }


def _todo_assigned_skills(todo: Any) -> set[str]:
    if not isinstance(todo, Mapping):
        return set()
    context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
    return {
        str(value).strip()
        for value in [
            todo.get("stage_skill"),
            context.get("stage_skill"),
            *(todo.get("skills") or []),
            *(context.get("skills") or []),
        ]
        if str(value or "").strip()
    }


def _normalized_vector_action_id(value: Any) -> str:
    return str(value or "").strip().lower().replace("-", "_")


def _vector_review_option_ids(review_input: Any) -> set[str]:
    if not isinstance(review_input, dict):
        return set()
    return {
        _normalized_vector_action_id(option.get("id") or option.get("value"))
        for option in _normalize_scalar_review_options(review_input.get("options"))
        if isinstance(option, dict)
        and _normalized_vector_action_id(option.get("id") or option.get("value"))
    }


def _vector_review_missing_fields(review_input: Any) -> list[str]:
    """Return exact field codes declared on a vector input card."""

    if not isinstance(review_input, dict):
        return []
    data = review_input.get("data")
    data = data if isinstance(data, dict) else {}
    missing_fields = _missing_fields_from_payload(data)
    if not missing_fields:
        missing_fields = _missing_fields_from_payload(review_input)

    return list(dict.fromkeys(field for field in missing_fields if field))


def _canonicalize_legacy_vector_input_review(
    review_input: Any,
    todo: Any,
    *,
    state: AgentState | None = None,
) -> dict[str, Any] | None:
    """Upgrade a legacy/model-authored vector-input card without trusting it.

    A control option can describe how the browser should collect a fact, but it
    cannot itself *be* that fact. Rebuilding the card here also means an old
    checkpoint action is validated against the Skill-owned compatibility
    resource and current typed actions, rather than echoed to the executor.
    """

    if (
        not isinstance(review_input, dict)
        or not _is_vector_input_phase(todo)
        or _vector_frame_review_claims_design_approval(review_input)
    ):
        return None
    review_type = str(review_input.get("review_type") or "").strip().lower()
    if review_type == "vector_selection":
        # A valid resolver candidate table is a separate, hash-bound protocol.
        return None
    missing_fields = _vector_review_missing_fields(review_input)
    option_ids = _vector_review_option_ids(review_input)
    input_like = review_type in (
        _INPUT_REQUIRED_REVIEW_TYPES
        | {"vector_input_required", "vector_frame_review"}
    )
    current_action_ids = installed_skill_interaction_action_ids(
        owner_skills=_todo_assigned_skills(todo) or None,
        review_type="vector_input_required"
    )
    compatibility_action_ids = set(
        installed_skill_interaction_compatibility_actions(
            owner_skills=_todo_assigned_skills(todo) or None,
            review_type="vector_input_required",
        )
    )
    has_vector_control = bool(
        option_ids.intersection(current_action_ids | compatibility_action_ids)
    )
    if not (input_like or has_vector_control) or (
        not missing_fields and not has_vector_control
    ):
        return None

    if not missing_fields:
        return {
            "review_type": "requires_input",
            "summary": "The skill interaction contract must be repaired.",
            "reasoning": (
                "The checkpoint does not declare exact required field codes, "
                "so the runtime cannot reconstruct a scientific input card."
            ),
            "data": {
                "decision_owner": "system",
                "missing_fields": [],
                "interaction_contract_error": (
                    "missing_structured_skill_input_requirements"
                ),
                "recoverable_by_agent": True,
            },
            "requires_input": True,
            "requires_review": False,
            "force_review": False,
            "options": [],
            "_internal_repair_required": True,
        }
    original_data = (
        review_input.get("data")
        if isinstance(review_input.get("data"), dict)
        else {}
    )
    explicit_terminal_fallback = (
        _terminal_vector_source_fallback_is_runtime_bound(
            state,
            original_data,
            todo,
        )
        if state is not None
        else False
    )
    todo_context = (
        todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
    )
    user_source_boundary = (
        todo_context.get("vector_source_user_boundary_required") is True
        or todo.get("vector_source_user_boundary_required") is True
    )
    if (
        _todo_uses_autonomous_vector_resolution(todo)
        and not explicit_terminal_fallback
        and not user_source_boundary
    ):
        return {
            "review_type": "requires_input",
            "summary": "Autonomous vector resolution must continue before review.",
            "reasoning": (
                "A UI action is not vector evidence. Run vector-recommendation "
                "and the exact provider resolver instead of interrupting the user."
            ),
            "data": {
                "decision_owner": "agent",
                "missing_fields": [
                    _canonical_vector_input_field(field)
                    for field in missing_fields
                ],
                "fallback_allowed": False,
            },
            "options": [],
        }
    data = dict(original_data)
    data["decision_owner"] = "user"
    canonical = _vector_input_required_review(
        current_todo=todo,
        data=data,
        missing_fields=missing_fields,
        status="requires_input",
        terminal_source_fallback=explicit_terminal_fallback,
    )
    if canonical is None:
        return None
    return _normalize_review_options(canonical, "en")


def _agent_owned_autonomous_vector_recovery_payload(
    review_input: Any,
    todo: Any,
) -> dict[str, Any] | None:
    """Turn an agent-owned vector input marker back into executor guidance.

    Tool-level review markers are normally resumed through ``interrupt()``.
    In the no-upload route, however, missing vector/provider/junction artifacts
    are intermediate work assigned to the Agent.  Showing such a marker to the
    user creates an empty, unanswerable card and violates the skill's fallback
    order.  Only an explicit, user-owned terminal fallback may cross this gate.
    """

    if (
        not _todo_uses_autonomous_vector_resolution(todo)
        or not isinstance(review_input, dict)
    ):
        return None
    todo_context = (
        todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
    )
    if (
        todo_context.get("vector_source_user_boundary_required") is True
        or todo.get("vector_source_user_boundary_required") is True
    ):
        return None
    review_type = str(review_input.get("review_type") or "").strip().lower()
    if review_type not in _INPUT_REQUIRED_REVIEW_TYPES:
        return None
    data = review_input.get("data")
    if not isinstance(data, dict):
        return None
    owner = str(data.get("decision_owner") or "").strip().lower()
    if owner not in {"agent", "system", "agent_or_user"}:
        return None
    if _terminal_vector_source_fallback_receipt_is_valid(data, todo):
        return None
    missing_fields = [
        _canonical_vector_input_field(field)
        for field in _missing_fields_from_payload(data)
    ]
    return {
        "status": "agent_recovery_required",
        "decision_owner": "agent",
        "retryable": True,
        "fallback_allowed": False,
        "missing_fields": list(dict.fromkeys(filter(None, missing_fields))),
        "instruction": (
            "Continue the assigned autonomous vector skill chain. Inspect the "
            "latest bound artifacts, then run vector recommendation, exact "
            "sequence resolution, junction proposal, frame validation, and "
            "vector design in dependency order. Do not interrupt the user for "
            "a vector file, accession, or raw coordinates while a configured "
            "trusted source and reviewed profile remain available."
        ),
    }


def _malformed_vector_review_kind(review_input: Any, todo: Any) -> str | None:
    selection_error = _skill_selection_review_contract_error(
        review_input,
        allowed_skills=_todo_assigned_skills(todo) or None,
    )
    if selection_error is not None:
        return f"skill_selection:{selection_error[0]}"
    input_error = _invalid_vector_input_review_contract_payload(review_input, todo)
    if input_error is not None:
        return str(input_error.get("error_type") or "vector_input_contract")
    if (
        isinstance(review_input, dict)
        and str(review_input.get("review_type") or "").strip().lower()
        == "vector_frame_review"
        and not _vector_frame_review_claims_design_approval(review_input)
        and not _vector_review_missing_fields(review_input)
    ):
        return "vector_frame_review_missing_design_or_input_contract"
    return None


def _prior_malformed_vector_review_count(state: AgentState, todo: Any) -> int:
    memory = state.get("dbtl_memory")
    if not isinstance(memory, dict):
        return 0
    todo_id = str(
        (todo or {}).get("id") if isinstance(todo, Mapping) else ""
    ).strip() or str(state.get("current_todo") or "")
    attempts = (memory.get("attempts") or {}).get(todo_id) or []
    return sum(
        1
        for attempt in attempts
        if isinstance(attempt, dict)
        and str(attempt.get("tool_name") or "") == "request_expert_review"
        and _malformed_vector_review_kind(attempt.get("tool_input"), todo)
        is not None
    )


def _repeated_malformed_vector_review_escape(
    state: AgentState,
    review_input: Any,
    todo: Any,
) -> dict[str, Any] | None:
    """Replace the second malformed vector review with one deterministic card."""

    error_kind = _malformed_vector_review_kind(review_input, todo)
    if (
        error_kind is None
        or not _is_vector_input_phase(todo)
        or _prior_malformed_vector_review_count(state, todo) + 1
        < _MALFORMED_VECTOR_REVIEW_ESCAPE_THRESHOLD
    ):
        return None
    missing_fields = _vector_review_missing_fields(review_input)
    if not missing_fields:
        return {
            "review_type": "requires_input",
            "summary": "The skill interaction contract must be repaired.",
            "reasoning": (
                "The malformed review does not declare exact required field "
                "codes and cannot be converted into a scientific input card."
            ),
            "data": {
                "decision_owner": "system",
                "missing_fields": [],
                "interaction_contract_error": (
                    "missing_structured_skill_input_requirements"
                ),
                "recoverable_by_agent": True,
            },
            "requires_input": True,
            "requires_review": False,
            "force_review": False,
            "options": [],
            "_internal_repair_required": True,
        }
    if _todo_uses_autonomous_vector_resolution(todo):
        return {
            "review_type": "requires_input",
            "summary": "Repair the autonomous vector review contract.",
            "reasoning": (
                "Rerun the deterministic recommender/resolver/proposal chain; "
                "do not ask the user for technical vector inputs."
            ),
            "data": {
                "decision_owner": "agent",
                "missing_fields": [
                    _canonical_vector_input_field(field)
                    for field in missing_fields
                ],
                "contract_recovery": {
                    "status": "agent_retry_required",
                    "reason": error_kind,
                    "malformed_attempts": _prior_malformed_vector_review_count(
                        state, todo
                    )
                    + 1,
                },
            },
            "options": [],
        }
    original_data = (
        review_input.get("data")
        if isinstance(review_input, dict)
        and isinstance(review_input.get("data"), dict)
        else {}
    )
    # Candidate rows on a malformed selection card are not trustworthy input
    # evidence.  Preserve only routing/context metadata on the recovery card.
    data = {
        key: value
        for key, value in original_data.items()
        if key
        not in {
            "candidates",
            "results",
            "results_brief",
            "options",
            "review_payload",
        }
    }
    data.update(
        {
            "decision_owner": "user",
            "contract_recovery": {
                "status": "deterministic_escape",
                "reason": error_kind,
                "malformed_attempts": _prior_malformed_vector_review_count(
                    state, todo
                )
                + 1,
            },
        }
    )
    canonical = _vector_input_required_review(
        current_todo=todo,
        data=data,
        missing_fields=missing_fields,
        status="requires_input",
        terminal_source_fallback=False,
    )
    if canonical is None:
        return None
    return _normalize_review_options(canonical, "en")


def _vector_control_action_command_violation(
    *,
    tool_name: str,
    tool_input: Dict[str, Any] | None,
    todo: Any,
) -> str | None:
    """Block UI action IDs used as vector resolver/scientific arguments."""

    if tool_name != "run_command" or not _is_vector_input_phase(todo):
        return None
    values: list[tuple[str, str]] = []
    raw_input = tool_input or {}
    for key in _VECTOR_IDENTITY_INPUT_KEYS:
        value = raw_input.get(key)
        if isinstance(value, str) and value.strip():
            values.append((key, value.strip()))

    command = raw_input.get("command")
    if isinstance(command, str) and command.strip():
        try:
            tokens = shlex.split(command, comments=True, posix=True)
        except ValueError:
            tokens = []
        for flag in _VECTOR_IDENTITY_COMMAND_FLAGS:
            values.extend((flag, value) for value in _command_option_values(tokens, flag))

    context = todo.get("context") if isinstance(todo, Mapping) else {}
    context = context if isinstance(context, Mapping) else {}
    assigned_skills = {
        str(value).strip()
        for value in [
            todo.get("stage_skill") if isinstance(todo, Mapping) else None,
            context.get("stage_skill"),
            *((todo.get("skills") or []) if isinstance(todo, Mapping) else []),
            *(context.get("skills") or []),
        ]
        if str(value or "").strip()
    }
    control_action_ids = installed_skill_interaction_action_ids(
        owner_skills=assigned_skills or None,
        review_type="vector_input_required",
    ) | set(
        installed_skill_interaction_compatibility_actions(
            review_type="vector_input_required",
        )
    )
    leaked = [
        {"field": field, "action_id": _normalized_vector_action_id(value)}
        for field, value in values
        if _normalized_vector_action_id(value) in control_action_ids
    ]
    if not leaked:
        return None
    return _json.dumps(
        {
            "status": "requires_input",
            "tool": tool_name,
            "error_type": "vector_control_action_used_as_identity",
            "error": (
                "A vector UI action identifier was supplied where an exact "
                "vector name, accession, or sequence source was required."
            ),
            "missing_fields": ["exact_vector_identity"],
            "decision_owner": "agent",
            "source_outcome": "not_attempted",
            "leaked_controls": leaked,
            "retryable": True,
            "fallback_allowed": False,
            "instruction": (
                "Do not execute this command. Action IDs are control metadata "
                "and can never be resolver query values. Run the deterministic "
                "vector recommender, then pass only its exact provider-bound "
                "scientific handoff to the resolver."
            ),
        },
        ensure_ascii=False,
    )


def _canonicalize_legacy_vector_input_response(
    response: Any,
    *,
    owner_skills: set[str] | None = None,
) -> Any:
    """Map safe legacy typed actions while leaving unavailable catalog actions invalid."""

    parsed = _parse_structured_value(response)
    if not isinstance(parsed, dict):
        return response
    action_key = "id" if parsed.get("id") is not None else "action"
    action_id = _normalized_vector_action_id(parsed.get(action_key))
    canonical_id = installed_skill_interaction_compatibility_actions(
        owner_skills=owner_skills,
        review_type="vector_input_required",
    ).get(action_id)
    if canonical_id is None:
        return response
    normalized = dict(parsed)
    normalized.pop("action", None)
    normalized["id"] = canonical_id
    return (
        _json.dumps(normalized, ensure_ascii=False)
        if isinstance(response, str)
        else normalized
    )


def _canonical_vector_scientific_values(
    values: Mapping[str, Any],
    option: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply only coercions declared by the reviewed skill action."""

    param_specs = {
        str(param.get("name") or "").strip(): param
        for param in ((option or {}).get("params") or [])
        if isinstance(param, Mapping) and str(param.get("name") or "").strip()
    }
    normalized: dict[str, Any] = {}
    for raw_key, raw_value in values.items():
        key = _canonical_vector_input_field(raw_key)
        value = raw_value
        coercion = str((param_specs.get(key) or {}).get("coerce") or "").strip()
        if coercion == "boolean" and isinstance(value, str):
            if value == "true":
                value = True
            elif value == "false":
                value = False
        if (
            coercion == "integer"
            and not isinstance(value, bool)
            and isinstance(value, (int, float))
            and float(value).is_integer()
        ):
            value = int(value)
        normalized[key] = value.strip() if isinstance(value, str) else value
    return normalized


def _vector_input_executor_visible_response(
    response: Any,
    review_input: Mapping[str, Any] | None = None,
) -> Any:
    """Expose validated scientific values without replaying the UI action ID."""

    parsed = _parse_structured_value(response)
    if not isinstance(parsed, dict):
        return response
    action_id = _normalized_vector_action_id(
        parsed.get("id") or parsed.get("action")
    )
    reviewed_options = _normalize_scalar_review_options(
        (review_input or {}).get("options")
    )
    reviewed_option = next(
        (
            option
            for option in reviewed_options
            if str(option.get("id") or "") == action_id
        ),
        None,
    )
    if isinstance(reviewed_option, Mapping) and (
        reviewed_option.get("resume_kind") == "agent_retry"
    ):
        return {
            "status": "agent_recovery_requested",
            "review_type": "vector_input_required",
            "retry_scope": "configured_trusted_vector_sources",
            "instruction": (
                "Retry the assigned vector recommendation and exact resolution "
                "chain. Do not use this UI action as a vector identity."
            ),
        }
    input_kind = str((reviewed_option or {}).get("input_kind") or "").strip()
    if not input_kind:
        return response
    payload: dict[str, Any] = {
        "status": "vector_input_recorded",
        "review_type": "vector_input_required",
        "input_kind": input_kind,
        "instruction": (
            "Use only the validated scientific_values or verified_artifacts "
            "below. The UI control action has been intentionally removed and "
            "must never be used as a vector name, accession, or resolver query."
        ),
    }
    params = parsed.get("params")
    if isinstance(params, dict):
        payload["scientific_values"] = _canonical_vector_scientific_values(
            params,
            reviewed_option,
        )
    verified_upload = _verified_vector_upload_artifact(parsed, review_input)
    if verified_upload is not None:
        payload["verified_artifacts"] = [copy.deepcopy(verified_upload)]
        payload["vector_upload_authority"] = copy.deepcopy(
            verified_upload["upload_authority"]
        )
        payload["topology_decision"] = copy.deepcopy(
            verified_upload["topology_decision"]
        )
    else:
        artifacts = parsed.get("artifacts")
        if isinstance(artifacts, list):
            payload["verified_artifacts"] = copy.deepcopy(artifacts)
    return payload


def _is_canonical_vector_input_boundary(
    review_input: Any,
    todo: Any,
) -> bool:
    """Recognize only the non-approvable exact-vector input boundary.

    The phase binding and deterministic option allowlist prevent a model from
    relabeling a completed vector/frame design as an input card to bypass the
    artifact evidence gate.
    """

    if not isinstance(review_input, dict) or not _is_vector_input_phase(todo):
        return False
    if str(review_input.get("review_type") or "").strip().lower() != (
        "vector_input_required"
    ):
        return False
    if _vector_frame_review_claims_design_approval(review_input):
        return False
    data = review_input.get("data")
    if not isinstance(data, dict):
        return False
    missing_fields = _missing_fields_from_payload(data)
    if not missing_fields:
        return False
    context = todo.get("context") if isinstance(todo, Mapping) else {}
    context = context if isinstance(context, Mapping) else {}
    assigned_skills = {
        str(value).strip()
        for value in [
            todo.get("stage_skill") if isinstance(todo, Mapping) else None,
            context.get("stage_skill"),
            *((todo.get("skills") or []) if isinstance(todo, Mapping) else []),
            *(context.get("skills") or []),
        ]
        if str(value or "").strip()
    }
    materialized, contract_error = _materialize_declared_skill_interaction(
        review_input,
        expected_kind="input",
        required_fields=missing_fields,
        allowed_skills=assigned_skills or None,
    )
    if materialized is None or contract_error:
        return False
    return (
        review_input.get("summary") == materialized["summary"]
        and review_input.get("reasoning") == materialized["reasoning"]
        and _normalize_scalar_review_options(review_input.get("options"))
        == _normalize_scalar_review_options(materialized["options"])
    )


def _invalid_vector_input_review_contract_payload(
    review_input: Any,
    todo: Any,
) -> dict[str, Any] | None:
    if not isinstance(review_input, dict) or str(
        review_input.get("review_type") or ""
    ).strip().lower() != "vector_input_required":
        return None
    if _is_canonical_vector_input_boundary(review_input, todo):
        return None
    return {
        "status": "invalid_vector_input_review_contract",
        "tool": "request_expert_review",
        "error_type": "vector_input_review_not_bound_to_active_vector_phase",
        "review_type": "vector_input_required",
        "retryable": True,
        "fallback_allowed": False,
        "instruction": (
            "Do not interrupt or approve this card. A vector-input boundary must "
            "belong to the active vector-frame-validation phase, name exact "
            "missing_fields, carry the deterministic vector_input_contract, and "
            "offer only the canonical vector identity, upload, junction, or "
            "configuration actions."
        ),
    }


def _verified_vector_upload_artifact(
    response: Any,
    review_input: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Return one contract-bound, server-canonicalized vector upload."""

    payload = response
    if isinstance(payload, str):
        payload = _parse_structured_value(payload)
    if not isinstance(payload, dict) or not isinstance(review_input, Mapping):
        return None
    action_id = str(payload.get("id") or "").strip()
    reviewed_options = _normalize_scalar_review_options(
        review_input.get("options")
    )
    reviewed_option = next(
        (
            option
            for option in reviewed_options
            if str(option.get("id") or "").strip() == action_id
        ),
        None,
    )
    materialized, contract_error = _materialize_declared_skill_interaction(
        review_input,
        expected_kind="input",
        required_fields=_vector_review_missing_fields(review_input),
    )
    binding = (
        materialized.get("interaction_contract")
        if isinstance(materialized, Mapping)
        else None
    )
    canonicalizer = str(
        (reviewed_option or {}).get("receipt_canonicalizer") or ""
    ).strip()
    input_kind = str((reviewed_option or {}).get("input_kind") or "").strip()
    upload_policy = (reviewed_option or {}).get("upload_policy")
    if (
        payload.get("schema_version")
        != "skill_interaction_upload_receipt.v1"
        or payload.get("decision") != "interaction_files_uploaded"
        or payload.get("review_type") != review_input.get("review_type")
        or not isinstance(reviewed_option, Mapping)
        or reviewed_option.get("resume_kind") != "verified_upload"
        or payload.get("resume_kind") != "verified_upload"
        or not input_kind
        or payload.get("input_kind") != input_kind
        or not canonicalizer
        or payload.get("receipt_canonicalizer") != canonicalizer
        or canonicalizer != "vector_upload_topology.v1"
        or contract_error is not None
        or not isinstance(materialized, Mapping)
        or not isinstance(binding, Mapping)
        or payload.get("interaction_contract") != dict(binding)
        or not isinstance(upload_policy, Mapping)
        or _normalize_scalar_review_options(review_input.get("options"))
        != _normalize_scalar_review_options(materialized.get("options"))
    ):
        return None
    artifacts = payload.get("artifacts")
    max_files = upload_policy.get("max_files")
    if (
        not isinstance(artifacts, list)
        or len(artifacts) != 1
        or max_files != 1
    ):
        return None
    artifact = artifacts[0]
    if not isinstance(artifact, dict):
        return None
    path = str(artifact.get("path") or "").strip()
    bucket_prefix = "/home/user/bucket/"
    path_relative_key = (
        path.removeprefix(bucket_prefix) if path.startswith(bucket_prefix) else ""
    )
    relative_key = str(artifact.get("key") or "").strip()
    storage_key = str(artifact.get("storage_key") or "").strip()
    sha256 = str(artifact.get("sha256") or "").strip().lower()
    artifact_id = str(artifact.get("artifact_id") or "").strip().lower()
    name = str(artifact.get("name") or "").strip()
    size_bytes = artifact.get("size_bytes")
    relative_path = PurePosixPath(relative_key)
    storage_path = PurePosixPath(storage_key)
    name_path = PurePosixPath(name)
    suffix = name_path.suffix.casefold()
    source_format = _VECTOR_UPLOAD_SOURCE_FORMATS.get(suffix)
    accepted_extensions = upload_policy.get("accept")
    if (
        not path_relative_key
        or relative_key != path_relative_key
        or relative_path.is_absolute()
        or ".." in relative_path.parts
        or str(relative_path) != relative_key
        or not relative_path.parts
        or relative_path.parts[0] != "uploads"
        or name_path.is_absolute()
        or ".." in name_path.parts
        or len(name_path.parts) != 1
        or name_path.name != name
        or "\\" in name
        or any(ord(char) < 32 for char in name)
        or relative_path.name != name
        or not isinstance(accepted_extensions, list)
        or suffix not in accepted_extensions
        or source_format is None
        or storage_path.is_absolute()
        or ".." in storage_path.parts
        or str(storage_path) != storage_key
        or "\\" in relative_key
        or "\\" in storage_key
        or not storage_key.endswith("/" + relative_key)
        or not _STRICT_RUNTIME_ARTIFACT_SHA256_RE.fullmatch(sha256)
        or not _VECTOR_UPLOAD_ARTIFACT_ID_RE.fullmatch(artifact_id)
        or isinstance(size_bytes, bool)
        or not isinstance(size_bytes, int)
        or size_bytes <= 0
    ):
        return None

    confirmation_policy = upload_policy.get("confirmation_policy")
    confirmation_extensions = (
        confirmation_policy.get("required_for_extensions")
        if isinstance(confirmation_policy, Mapping)
        else None
    )
    expected_confirmation = (
        (reviewed_option.get("upload_confirmation") or {}).get(
            "metadata_payload"
        )
        if isinstance(reviewed_option.get("upload_confirmation"), Mapping)
        else None
    )
    confirmation_payload = payload.get("confirmation_payload")
    if not isinstance(confirmation_extensions, list) or (
        suffix in confirmation_extensions
        and confirmation_payload != expected_confirmation
    ) or (
        suffix not in confirmation_extensions
        and confirmation_payload is not None
    ):
        return None
    canonicalization = payload.get("canonicalization")
    if (
        not isinstance(canonicalization, Mapping)
        or set(canonicalization) != {"canonicalizer_id", "receipt"}
        or canonicalization.get("canonicalizer_id") != canonicalizer
    ):
        return None
    upload_authority = canonicalization.get("receipt")
    if not isinstance(upload_authority, dict) or set(upload_authority) != {
        "schema_version",
        "source_route",
        "artifact_id",
        "artifact_sha256",
        "source_format",
        "topology_decision",
    }:
        return None
    if (
        upload_authority.get("schema_version") != "vector_upload_authority.v1"
        or upload_authority.get("source_route") != "explicit_exact_artifact"
        or str(upload_authority.get("artifact_id") or "").strip().lower()
        != artifact_id
        or str(upload_authority.get("artifact_sha256") or "").strip().lower()
        != sha256
        or upload_authority.get("source_format") != source_format
    ):
        return None
    topology = upload_authority.get("topology_decision")
    if not isinstance(topology, dict) or set(topology) != {
        "schema_version",
        "decision",
        "required_topology",
        "topology",
        "authority",
        "record_scope",
        "source_format",
        "resolver_argument",
        "artifact_id",
        "artifact_sha256",
    }:
        return None
    if (
        topology.get("schema_version")
        != "vector_upload_topology_decision.v1"
        or topology.get("decision") != "server_canonicalized"
        or topology.get("required_topology") != "circular"
        or topology.get("record_scope") != "full_length_uploaded_vector"
        or topology.get("source_format") != source_format
        or str(topology.get("artifact_id") or "").strip().lower() != artifact_id
        or str(topology.get("artifact_sha256") or "").strip().lower() != sha256
    ):
        return None
    if suffix in _VECTOR_FASTA_SUFFIXES:
        if (
            topology.get("authority") != "user_confirmation"
            or topology.get("topology") != "circular"
            or topology.get("resolver_argument") != "circular"
        ):
            return None
    elif suffix in _VECTOR_EMBEDDED_TOPOLOGY_SUFFIXES:
        if (
            topology.get("authority") != "embedded_record"
            or topology.get("topology") != "read_from_record"
            or topology.get("resolver_argument") is not None
        ):
            return None
    else:
        return None
    return {
        "schema_version": "verified_vector_upload.v1",
        "name": name,
        "path": path,
        "key": relative_key,
        "storage_key": storage_key,
        "sha256": sha256,
        "artifact_id": artifact_id,
        "size_bytes": size_bytes,
        "source_format": source_format,
        "topology_decision": copy.deepcopy(topology),
        "upload_authority": copy.deepcopy(upload_authority),
        "source_kind": "user_upload",
        "verification": "skill_interaction_upload_receipt",
        "interaction_contract": copy.deepcopy(dict(binding)),
        "receipt_canonicalizer": canonicalizer,
    }


def _vector_upload_artifact_paths(
    response: Any,
    review_input: Mapping[str, Any] | None = None,
) -> list[str]:
    artifact = _verified_vector_upload_artifact(response, review_input)
    return [str(artifact["path"])] if artifact is not None else []


def _persist_vector_input_state(
    state: Any,
    response: Any,
    review_input: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist verified upload authority and sequential reviewed vector facts."""

    artifact = _verified_vector_upload_artifact(response, review_input)
    parsed = _parse_structured_value(response)
    if not isinstance(parsed, dict) or not isinstance(state, Mapping):
        return {}
    action_id = _normalized_vector_action_id(
        parsed.get("id") or parsed.get("action")
    )
    reviewed_option = next(
        (
            option
            for option in _normalize_scalar_review_options(
                (review_input or {}).get("options")
            )
            if str(option.get("id") or "") == action_id
        ),
        None,
    )
    scientific_values = (
        _canonical_vector_scientific_values(
            parsed.get("params"),
            reviewed_option,
        )
        if isinstance(parsed.get("params"), Mapping)
        else {}
    )
    if artifact is None and action_id not in {
        "provide_vector_junction",
        "provide_vector_configuration",
    }:
        return {}
    current_todo_id = str(state.get("current_todo") or "").strip()
    if not current_todo_id:
        return {}
    todos = copy.deepcopy(list(state.get("todos") or []))
    active_todo = next(
        (
            todo
            for todo in todos
            if isinstance(todo, dict)
            and str(todo.get("id") or "").strip() == current_todo_id
        ),
        None,
    )
    if not isinstance(active_todo, dict) or not _is_vector_input_phase(active_todo):
        return {}
    active_context = (
        active_todo.get("context")
        if isinstance(active_todo.get("context"), Mapping)
        else {}
    )
    workflow_instance_id = str(
        active_todo.get("workflow_instance_id")
        or active_context.get("workflow_instance_id")
        or ""
    ).strip()

    if artifact is not None:
        from agent_worker.vector_request_context import vector_phase_use_case
        use_case = vector_phase_use_case(active_todo)
        uploaded_label = PurePosixPath(str(artifact["name"])).stem.strip()
        for todo in todos:
            if not isinstance(todo, dict):
                continue
            context = (
                dict(todo.get("context"))
                if isinstance(todo.get("context"), Mapping)
                else {}
            )
            todo_workflow_instance = str(
                todo.get("workflow_instance_id")
                or context.get("workflow_instance_id")
                or ""
            ).strip()
            same_workflow = bool(
                workflow_instance_id
                and todo_workflow_instance == workflow_instance_id
            ) or str(todo.get("id") or "").strip() == current_todo_id
            if not same_workflow:
                continue
            obsolete_target = str(
                todo.get("target_vector") or context.get("target_vector") or ""
            ).strip()
            if obsolete_target:
                context.setdefault(
                    "superseded_target_vector_request",
                    obsolete_target,
                )
            # The exact uploaded bytes now own identity. A stale requested name
            # and the upload filename remain audit labels only; neither may
            # relabel the molecule. Final review later propagates the resolved
            # record name to every Todo in this workflow instance.
            todo["target_vector"] = None
            context["target_vector"] = None
            if str(todo.get("id") or "").strip() == current_todo_id:
                if use_case and not context.get("vector_use_case"):
                    context["vector_use_case"] = use_case
                    context["vector_use_case_source"] = "skill_execution_contract"
                context.update(
                    {
                        "requires_vector_recommendation": False,
                        "autonomous_vector_resolution": False,
                        "vector_authority_route": "explicit_exact_artifact",
                        "vector_resolution_entry": (
                            "declared_exact_sequence_artifact"
                        ),
                        "exact_vector_artifact_path": artifact["path"],
                        "exact_vector_artifact_sha256": artifact["sha256"],
                        "exact_vector_artifact_receipt": copy.deepcopy(artifact),
                        "exact_vector_topology_decision": copy.deepcopy(
                            artifact["topology_decision"]
                        ),
                        "uploaded_vector_filename": artifact["name"],
                        "uploaded_vector_label": uploaded_label,
                        "uploaded_vector_label_is_identity": False,
                        "vector_upload_is_last_fallback": True,
                    }
                )
                todo["requires_vector_recommendation"] = False
                todo["autonomous_vector_resolution"] = False
                todo["vector_authority_route"] = "explicit_exact_artifact"
                todo["vector_resolution_entry"] = (
                    "declared_exact_sequence_artifact"
                )
                todo["exact_vector_artifact_path"] = artifact["path"]
                todo["exact_vector_artifact_sha256"] = artifact["sha256"]
            todo["context"] = context

    if scientific_values:
        for todo in todos:
            if not isinstance(todo, dict) or str(todo.get("id") or "").strip() != (
                current_todo_id
            ):
                continue
            context = (
                dict(todo.get("context"))
                if isinstance(todo.get("context"), Mapping)
                else {}
            )
            reviewed = context.get("reviewed_vector_configuration")
            reviewed = dict(reviewed) if isinstance(reviewed, Mapping) else {}
            if (((review_input or {}).get("data") or {}).get("interaction_contract") or {}).get("interaction_id") == "private_vector_configuration":
                # A full private-vector card replaces its prior configuration;
                # stale fields from the other junction mode cannot survive.
                reviewed = {}
            reviewed.update(scientific_values)
            receipts = context.get("vector_input_receipts")
            receipts = dict(receipts) if isinstance(receipts, Mapping) else {}
            input_kind = (
                "insertion_junction"
                if action_id == "provide_vector_junction"
                else "vector_configuration"
            )
            receipts[input_kind] = {
                "schema_version": "vector_input_receipt.v1",
                "review_type": "vector_input_required",
                "input_kind": input_kind,
                "decision_owner": "user",
                "scientific_values": copy.deepcopy(scientific_values),
            }
            context["reviewed_vector_configuration"] = reviewed
            context["vector_input_receipts"] = receipts
            todo["reviewed_vector_configuration"] = copy.deepcopy(reviewed)
            todo["vector_input_receipts"] = copy.deepcopy(receipts)
            todo["context"] = context
            break
    return {"todos": todos}


def _persist_verified_vector_upload_route(
    state: Any,
    response: Any,
    review_input: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compatibility wrapper for the expanded vector-input persistence gate."""

    return _persist_vector_input_state(state, response, review_input)


def _vector_config_param_error(
    option: dict[str, Any],
    payload: dict[str, Any],
) -> tuple[str, str] | None:
    raw_params = payload.get("params")
    if not isinstance(raw_params, dict):
        return (
            "vector_configuration_params_missing",
            "Submit the structured vector configuration fields shown on this card.",
        )
    definitions = option.get("params")
    if not isinstance(definitions, list) or not definitions:
        return (
            "vector_configuration_schema_missing",
            "The current card has no valid vector-configuration schema; refresh it.",
        )

    known_keys = {
        str(item.get("key") or item.get("name") or "").strip()
        for item in definitions
        if isinstance(item, dict)
        and str(item.get("key") or item.get("name") or "").strip()
    }
    unknown_keys = sorted(str(key) for key in raw_params if str(key) not in known_keys)
    if unknown_keys:
        return (
            "unknown_vector_configuration_fields",
            "Remove fields that are not present on this exact review card: "
            + ", ".join(unknown_keys),
        )

    conditional_rules = option.get("conditional_requirements") or []
    controlled = {str(field) for rule in conditional_rules if isinstance(rule, Mapping)
                  for field in rule.get("required") or []}
    active = {str(field) for rule in conditional_rules if isinstance(rule, Mapping)
              and isinstance(rule.get("when"), Mapping)
              and str(raw_params.get(str(rule["when"].get("field")), "")) == str(rule["when"].get("equals"))
              for field in rule.get("required") or []}
    if any(raw_params.get(key) not in (None, "") for key in controlled - active):
        return (
            "inactive_vector_configuration_fields",
            "Submit only the fields belonging to the selected junction mode.",
        )

    for definition in definitions:
        if not isinstance(definition, dict):
            return (
                "malformed_vector_configuration_schema",
                "The current vector-configuration schema is malformed; refresh it.",
            )
        key = str(definition.get("key") or definition.get("name") or "").strip()
        if not key:
            return (
                "malformed_vector_configuration_schema",
                "The current vector-configuration schema is missing a field id.",
            )
        value = raw_params.get(key)
        if definition.get("required") is True and (
            value is None or (isinstance(value, str) and not value.strip())
        ):
            return (
                "required_vector_configuration_field_missing",
                f"Provide a value for {key}.",
            )

        param_type = str(definition.get("type") or "").strip().lower()
        if value is None:
            continue
        if param_type in {"number", "slider"}:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return (
                    "invalid_vector_configuration_field_type",
                    f"{key} must be a number.",
                )
            numeric = float(value)
            if not math.isfinite(numeric):
                return (
                    "invalid_vector_configuration_field_type",
                    f"{key} must be a finite number.",
                )
            minimum = definition.get("min")
            maximum = definition.get("max")
            if isinstance(minimum, (int, float)) and numeric < float(minimum):
                return (
                    "vector_configuration_field_out_of_range",
                    f"{key} must be at least {minimum}.",
                )
            if isinstance(maximum, (int, float)) and numeric > float(maximum):
                return (
                    "vector_configuration_field_out_of_range",
                    f"{key} must be at most {maximum}.",
                )
            if definition.get("step") == 1 and not numeric.is_integer():
                return (
                    "invalid_vector_configuration_field_type",
                    f"{key} must be an integer.",
                )
            multiple_of = definition.get("multiple_of")
            if (
                isinstance(multiple_of, (int, float))
                and not isinstance(multiple_of, bool)
                and numeric % float(multiple_of) != 0
            ):
                return (
                    "vector_configuration_field_multiple_invalid",
                    f"{key} must be a multiple of {multiple_of}.",
                )
        elif param_type == "select":
            allowed_values = {
                str(item.get("value"))
                for item in (definition.get("options") or [])
                if isinstance(item, dict) and str(item.get("value") or "").strip()
            }
            if not isinstance(value, str) or value not in allowed_values:
                return (
                    "invalid_vector_configuration_selection",
                    f"{key} must use one of the options on this exact card.",
                )
        elif param_type in {"text", "string", "textarea"}:
            if not isinstance(value, str) or not value.strip():
                return (
                    "invalid_vector_configuration_field_type",
                    f"{key} must be non-empty text.",
                )
        else:
            return (
                "unsupported_vector_configuration_field_type",
                f"The current card uses an unsupported field type for {key}.",
            )
    for rule in option.get("conditional_requirements") or []:
        if not isinstance(rule, Mapping):
            return (
                "malformed_vector_configuration_schema",
                "The current vector-configuration condition is malformed; refresh it.",
            )
        when = rule.get("when")
        required = rule.get("required")
        if not isinstance(when, Mapping) or not isinstance(required, list):
            return (
                "malformed_vector_configuration_schema",
                "The current vector-configuration condition is malformed; refresh it.",
            )
        when_field = str(when.get("field") or "").strip()
        when_value = str(when.get("equals") or "")
        if str(raw_params.get(when_field) or "") != when_value:
            continue
        missing = [
            str(field)
            for field in required
            if raw_params.get(str(field)) is None
            or isinstance(raw_params.get(str(field)), str)
            and not str(raw_params.get(str(field))).strip()
        ]
        if missing:
            return (
                "conditional_vector_configuration_fields_missing",
                "Provide the fields required by the selected mode: "
                + ", ".join(missing),
            )
    return None


def _vector_input_resume_error(
    review_input: dict[str, Any],
    response: Any,
) -> dict[str, Any] | None:
    """Validate one resume against the exact vector-input card."""

    options = _normalize_scalar_review_options(review_input.get("options"))
    by_id = {str(option.get("id") or ""): option for option in options}

    artifact_paths = _vector_upload_artifact_paths(response, review_input)
    if artifact_paths:
        if not any(
            option.get("resume_kind") == "verified_upload"
            for option in by_id.values()
        ):
            return {
                "status": "invalid_vector_input_response",
                "error_type": "stale_vector_upload_action",
                "message": "This exact card does not request a vector upload.",
            }
        return None

    payload = response
    if isinstance(payload, str):
        parsed = _parse_structured_value(payload)
        payload = parsed if isinstance(parsed, dict) else {"id": payload.strip()}
    if not isinstance(payload, dict):
        return {
            "status": "invalid_vector_input_response",
            "error_type": "malformed_vector_input_response",
            "message": (
                "Use one action on this exact card. Vector uploads must include "
                "a successfully uploaded /home/user/bucket/uploads/*.fasta or "
                "GenBank artifact path."
            ),
        }

    action_id = str(payload.get("id") or payload.get("action") or "").strip()
    option = by_id.get(action_id)
    if option is None:
        return {
            "status": "invalid_vector_input_response",
            "error_type": "vector_input_action_not_offered",
            "message": "Choose one action offered on this exact card.",
        }
    resume_kind = str(option.get("resume_kind") or "").strip()
    if resume_kind == "verified_upload":
        return {
            "status": "invalid_vector_input_response",
            "error_type": "vector_upload_artifact_missing",
            "message": (
                "Upload one vector file first. The response must carry the "
                "server-verified session artifact id, storage key, size, and "
                "SHA-256 returned by the upload API; free-text paths are not accepted."
            ),
        }
    if resume_kind == "agent_retry":
        return None
    if resume_kind == "typed_params":
        param_error = _vector_config_param_error(option, payload)
        if param_error is not None:
            error_type, message = param_error
            return {
                "status": "invalid_vector_input_response",
                "error_type": error_type,
                "message": message,
            }
        return None
    return {
        "status": "invalid_vector_input_response",
        "error_type": "vector_input_action_not_supported",
        "message": "Choose a supported vector-input action on this exact card.",
    }


def _vector_input_retry_card(
    review_input: dict[str, Any],
    error: dict[str, Any],
) -> dict[str, Any]:
    retry_card = copy.deepcopy(review_input)
    data = retry_card.get("data")
    data = dict(data) if isinstance(data, dict) else {}
    data["resume_validation_error"] = dict(error)
    retry_card["data"] = data
    return retry_card


def _interrupt_vector_input_until_valid(
    interrupt_fn: Any,
    review_input: dict[str, Any],
    *,
    owner_skills: set[str] | None = None,
) -> Any:
    """Re-present one exact card until a bound vector-input response is valid."""

    card = review_input
    while True:
        response = interrupt_fn(card)
        response = _canonicalize_legacy_vector_input_response(
            response,
            owner_skills=owner_skills,
        )
        error = _vector_input_resume_error(review_input, response)
        if error is None:
            return response
        logger.warning(
            "[tools_node] rejected vector-input resume and re-presented exact "
            f"card (code={error.get('error_type')})"
        )
        card = _vector_input_retry_card(review_input, error)


def _blocking_tool_review_input(
    state: AgentState,
    run_item: Dict[str, Any],
    status: str,
) -> dict[str, Any]:
    """Build an expert-review interrupt for tool-level requires_input/review."""

    _lang = normalize_language(state.get("response_language"))
    status_payload = _find_status_payload(run_item.get("output")) or {}
    # A recommender's ``no_compatible_vector`` payload carries the exact
    # vector-input interaction, but it intentionally is not classified as a
    # generic ``requires_input`` status while an exact-name discovery route is
    # still possible.  When the caller has already converted a bare-request
    # catalog miss into a user boundary, retain that producer payload so the
    # vector-sequence-resolution contract can materialize the correct card.
    if not status_payload and status == "requires_input":
        status_payload = next(
            (
                payload
                for candidate_status, payload in _status_payloads(
                    run_item.get("output")
                )
                if candidate_status == "no_compatible_vector"
            ),
            {},
        )
    descriptor = _tool_review_descriptor(status_payload)
    current_todo = _current_todo(state) or {}
    error = (
        status_payload.get("error")
        or status_payload.get("message")
        or status_payload.get("reason")
        or status_payload.get("summary")
        or run_item.get("error")
        or "Tool requested human input or review."
    )
    tool_name = str(run_item.get("name") or "unknown_tool")
    review_type = _explicit_tool_review_type(status_payload, descriptor)
    if not review_type:
        if status == "requires_input":
            review_type = "tool_requires_input"
        else:
            review_type = "tool_requires_review"
    missing_fields = _missing_fields_from_payload(status_payload)
    recoverable_by_agent = (
        status == "requires_input"
        and _requires_input_can_be_agent_recovered(
            state=state,
            run_item=run_item,
            status_payload=status_payload,
        )
    )
    terminal_vector_source_fallback = bool(
        status == "requires_input"
        and _terminal_vector_source_fallback_is_runtime_bound(
            state,
            status_payload,
            current_todo,
        )
    )

    data = _preserved_tool_review_data(
        status_payload,
        descriptor,
        lang=_lang,
    )
    if terminal_vector_source_fallback:
        # These normally-internal control fields are safe to retain only after
        # the aggregate receipt has been bound to this Todo's newest canonical
        # resolver run and exact output artifact. They are required again when
        # the checkpointed typed card is resumed.
        for key in (
            "decision_owner",
            "fallback_allowed",
            "retryable",
            "resolution_state",
            "missing_fields",
            "source_exhaustion",
            "output_artifacts",
        ):
            if key in status_payload:
                data[key] = copy.deepcopy(status_payload[key])
    unresolved = _enrich_unresolved_blockers(data)
    if unresolved:
        data["unresolved"] = unresolved
    if review_type == "sequence_selection" and _tool_review_candidate_rows(data):
        requested_target, requested_variant = _trusted_sequence_target(state)
        data["requested_target"] = requested_target
        data["requested_variant"] = requested_variant or requested_target
    data.update(
        {
            "status": status,
            "tool": tool_name,
            "error": _sanitize_user_facing_review_text(str(error), _lang),
            "recoverable_by_agent": recoverable_by_agent,
            "todo": {
                "id": current_todo.get("id") or state.get("current_todo"),
                "name": _sanitize_user_facing_review_text(
                    str(current_todo.get("name") or ""), _lang
                ),
                "description": _sanitize_user_facing_review_text(
                    str(current_todo.get("description") or ""), _lang
                ),
                "stage_skill": current_todo.get("stage_skill"),
                "phase_id": current_todo.get("phase_id"),
            },
        }
    )
    if missing_fields:
        data["missing_fields"] = missing_fields
    for key in (
        "partial_identity",
        "hint",
        "required_inputs",
        "available_inputs",
    ):
        if isinstance(status_payload, dict) and key in status_payload:
            data[key] = status_payload[key]

    vector_input_review = _vector_input_required_review(
        current_todo=current_todo,
        data=data,
        missing_fields=missing_fields,
        status=status,
        terminal_source_fallback=terminal_vector_source_fallback,
    )
    if vector_input_review is not None:
        return _normalize_review_options(vector_input_review, _lang)

    declared_input, input_contract_error = _materialize_declared_skill_interaction(
        data,
        expected_kind="input",
        required_fields=missing_fields,
        allowed_skills=_todo_assigned_skills(current_todo) or None,
    )
    if status == "requires_input" and declared_input is not None:
        reference = declared_input["interaction_contract"]
        input_data = dict(data)
        input_data["decision_owner"] = "user"
        input_data["input_contract_id"] = reference["contract_id"]
        input_data["input_contract"] = reference
        input_data["interaction_contract"] = reference
        return _normalize_review_options(
            {
                "review_type": declared_input["review_type"],
                "summary": declared_input["summary"],
                "reasoning": declared_input["reasoning"],
                "data": input_data,
                "requires_input": True,
                "requires_review": False,
                "force_review": True,
                "options": declared_input["options"],
            },
            _lang,
        )
    if status == "requires_input" and (
        input_contract_error
        or _todo_declares_sequence_selection(current_todo)
        and not recoverable_by_agent
    ):
        return {
            "review_type": "requires_input",
            "summary": "The skill interaction contract must be repaired.",
            "reasoning": (
                "The producing tool did not provide a valid hash-bound input "
                "contract, so the runtime cannot safely invent controls."
            ),
            "data": {
                **data,
                "decision_owner": "system",
                "interaction_contract_error": input_contract_error
                or "missing_skill_interaction_declaration",
                "recoverable_by_agent": True,
            },
            "requires_input": True,
            "requires_review": False,
            "force_review": False,
            "options": [],
            "_internal_repair_required": True,
        }

    if status == "requires_input":
        # Missing inputs must be collected by a producing Skill's typed input
        # interaction.  A generic feedback box does not identify which facts,
        # coercions, upload receipts, or evidence the producer can consume.
        return {
            "review_type": review_type,
            "summary": "The producing Skill interaction must be repaired.",
            "reasoning": (
                "The tool did not provide a valid typed input interaction, so "
                "the runtime cannot create controls or ask the user to choose "
                "an executor recovery strategy."
            ),
            "data": {
                **data,
                "decision_owner": "agent" if recoverable_by_agent else "system",
                "interaction_contract_error": input_contract_error
                or "missing_skill_interaction_declaration",
                "recoverable_by_agent": True,
            },
            "requires_input": True,
            "requires_review": False,
            "force_review": False,
            "options": [],
            "_internal_repair_required": True,
        }

    declared_selection, selection_contract_error = (
        _materialize_declared_selection_interaction(
            {
                "review_type": review_type,
                "data": dict(data),
            },
            allowed_skills=_todo_assigned_skills(current_todo) or None,
        )
    )
    if declared_selection is not None:
        declared_selection.update(
            {
                "requires_input": False,
                "requires_review": True,
                "force_review": True,
            }
        )
        return _normalize_review_options(declared_selection, _lang)
    if selection_contract_error:
        return {
            "review_type": review_type,
            "summary": "The producing Skill interaction must be repaired.",
            "reasoning": (
                "The tool emitted an invalid selectable-table contract, so the "
                "runtime cannot expose candidate controls."
            ),
            "data": {
                **data,
                "decision_owner": "agent",
                "interaction_contract_error": selection_contract_error,
                "recoverable_by_agent": True,
            },
            "requires_input": False,
            "requires_review": True,
            "force_review": False,
            "options": [],
            "_internal_repair_required": True,
        }

    declared_review, review_contract_error = (
        _materialize_declared_skill_interaction(
            data,
            expected_kind="review",
            required_fields=[],
            allowed_skills=_todo_assigned_skills(current_todo) or None,
        )
    )
    if declared_review is not None:
        reference = declared_review["interaction_contract"]
        review_data = dict(data)
        review_data["review_contract_required"] = True
        review_data["review_contract_id"] = reference["contract_id"]
        review_data["review_contract"] = reference
        review_data["interaction_contract"] = reference
        return _normalize_review_options(
            {
                "review_type": declared_review["review_type"],
                "summary": declared_review["summary"],
                "reasoning": declared_review["reasoning"],
                "data": review_data,
                "review_contract_required": True,
                "review_contract_id": reference["contract_id"],
                "review_contract": reference,
                "requires_input": False,
                "requires_review": True,
                "force_review": True,
                "options": declared_review["options"],
            },
            _lang,
        )

    # A deterministic tool may already have emitted a complete typed surface,
    # such as a candidate table or strategy-selection payload. Preserve that
    # producer output, but never manufacture fallback copy or actions here.
    summary_value = descriptor.get("summary") or status_payload.get("summary")
    reasoning_value = descriptor.get("reasoning") or status_payload.get("reasoning")
    raw_options = descriptor.get("options", status_payload.get("options"))
    parsed_options = _parse_structured_value(raw_options)
    producer_options = (
        _sanitize_user_facing_review_payload(parsed_options, lang=_lang)
        if isinstance(parsed_options, list)
        else None
    )
    producer_has_non_button_selection = bool(
        _tool_review_candidate_rows(data, descriptor, status_payload)
    )
    if (
        not isinstance(summary_value, str)
        or not summary_value.strip()
        or not isinstance(reasoning_value, str)
        or not reasoning_value.strip()
        or (
            not isinstance(producer_options, list)
            and not producer_has_non_button_selection
        )
    ):
        return {
            "review_type": review_type,
            "summary": "The producing Skill interaction must be repaired.",
            "reasoning": (
                "The tool did not emit a complete typed review interaction; "
                "the runtime cannot invent replacement copy or actions."
            ),
            "data": {
                **data,
                "decision_owner": "agent",
                "interaction_contract_error": review_contract_error
                or "missing_skill_interaction_declaration",
                "recoverable_by_agent": True,
            },
            "requires_input": False,
            "requires_review": True,
            "force_review": False,
            "options": [],
            "_internal_repair_required": True,
        }
    summary = _sanitize_user_facing_review_text(summary_value, _lang)
    reasoning = _sanitize_user_facing_review_text(reasoning_value, _lang)
    options = producer_options or []

    review_input = {
        "review_type": review_type,
        "summary": summary,
        "reasoning": reasoning,
        "data": data,
        "requires_input": status == "requires_input",
        "requires_review": status == "requires_review",
        "force_review": True,
        "options": options,
    }
    review_input = _enrich_review_input_with_metric_trends(state, review_input)
    return _normalize_review_options(review_input, _lang)


def _blocking_tool_review_message(review_input: dict[str, Any], response: Any) -> HumanMessage:
    """Convert a resumed tool-level review into executor-visible context."""

    if isinstance(response, dict):
        response_text = _json.dumps(response, ensure_ascii=False)
    else:
        response_text = str(response or "")

    summary = str(review_input.get("summary") or "")

    if review_decision_is_approved(response, review_card=review_input):
        content = (
            "User Feedback: Tool-level review approved. "
            f"{summary} Continue from the latest tool output and DBTL memory; "
            "do not repeat the same failed command unless the missing input or "
            "strategy has changed."
        )
    else:
        content = (
            "User Feedback: Tool-level review response. "
            f"{summary} User response: {response_text}"
        )
    return HumanMessage(content=content)


def _extract_summary(value: Any, fallback: str) -> str:
    payload = _nested_payload(value)
    if isinstance(payload, dict):
        for key in ("summary", "message", "reason", "error", "hint"):
            candidate = payload.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return _short_reason(candidate, max_chars=800)
        for key in ("stdout", "output", "result", "review_payload"):
            if key in payload:
                nested = _extract_summary(payload[key], "")
                if nested:
                    return nested
    if isinstance(payload, list):
        for item in payload:
            nested = _extract_summary(item, "")
            if nested:
                return nested
    return fallback


def _extract_metrics(value: Any, *, max_metrics: int = 24) -> List[Dict[str, Any]]:
    metrics: List[Dict[str, Any]] = []

    def add_metric(
        *,
        name: str,
        metric_value: Any = None,
        status: str | None = None,
        target: Any = None,
        summary: str | None = None,
        source: str | None = None,
    ) -> None:
        if len(metrics) >= max_metrics or not name:
            return
        metrics.append(
            {
                "name": name,
                "value": metric_value,
                "target": target,
                "status": status or "unknown",
                "source": source,
                "summary": summary,
            }
        )

    def walk(obj: Any, source: str | None = None, depth: int = 0) -> None:
        if len(metrics) >= max_metrics or depth > 5:
            return
        payload = _nested_payload(obj)
        if isinstance(payload, dict):
            name = payload.get("name") or payload.get("metric")
            if isinstance(name, str) and (
                "value" in payload or "status" in payload or "target" in payload
            ):
                add_metric(
                    name=name,
                    metric_value=payload.get("value"),
                    status=payload.get("status"),
                    target=payload.get("target") or payload.get("threshold"),
                    summary=payload.get("summary") or payload.get("reason"),
                    source=source,
                )

            for key, item in payload.items():
                key_text = str(key)
                key_lower = key_text.lower()
                if key_lower in _METRIC_KEYS and isinstance(
                    item, (int, float, str, bool)
                ):
                    add_metric(name=key_text, metric_value=item, source=source)
                    continue
                if key_lower in {"metrics", "checks", "quality_checks", "criteria"}:
                    walk(item, source=key_text, depth=depth + 1)
                    continue
                if isinstance(item, (dict, list, str)):
                    walk(item, source=source, depth=depth + 1)
        elif isinstance(payload, list):
            for item in payload:
                walk(item, source=source, depth=depth + 1)

    walk(value)
    return metrics


def _looks_like_artifact_path(value: str) -> bool:
    if not value:
        return False
    if value.startswith(("/home/", "/tmp/", "./", "../")):
        return True
    return any(
        value.endswith(ext)
        for ext in (".json", ".csv", ".md", ".py", ".fasta", ".fa", ".txt")
    )


def _extract_artifacts(value: Any, *, max_artifacts: int = 16) -> List[Dict[str, Any]]:
    artifacts: List[Dict[str, Any]] = []
    seen: set[str] = set()

    def add_path(
        path: str,
        *,
        label: str | None = None,
        source_tool: str | None = None,
    ) -> None:
        if len(artifacts) >= max_artifacts or path in seen:
            return
        seen.add(path)
        artifacts.append(
            {
                "path": path,
                "label": label,
                "source_tool": source_tool,
            }
        )

    def walk(obj: Any, key_hint: str | None = None, depth: int = 0) -> None:
        if len(artifacts) >= max_artifacts or depth > 5:
            return
        payload = _nested_payload(obj)
        if isinstance(payload, dict):
            for key, item in payload.items():
                key_text = str(key)
                key_lower = key_text.lower()
                if isinstance(item, str) and (
                    any(marker in key_lower for marker in _ARTIFACT_KEY_MARKERS)
                    or _looks_like_artifact_path(item)
                ):
                    if _looks_like_artifact_path(item):
                        add_path(item, label=key_text)
                    continue
                walk(item, key_hint=key_text, depth=depth + 1)
        elif isinstance(payload, list):
            for item in payload:
                walk(item, key_hint=key_hint, depth=depth + 1)
        elif isinstance(payload, str) and _looks_like_artifact_path(payload):
            add_path(payload, label=key_hint)

    walk(value)
    return artifacts


def _failure_modes_for_tool_run(run_item: Dict[str, Any]) -> List[str]:
    modes: List[str] = []
    error = run_item.get("error")
    if error:
        modes.append(_short_reason(str(error), max_chars=800))
    status = _find_status(run_item.get("output"))
    if status in _WARN_STATUS_VALUES:
        modes.append(f"tool status={status}")
    return modes


def _todo_declares_review_preparation(todo: Mapping[str, Any] | None) -> bool:
    """Return an exact typed review-preparation declaration.

    Review preparation affects DBTL accounting only.  It must come from the
    Todo execution mode plus a declared review tool boundary; executor prose is
    never interpreted as control state.
    """

    if not isinstance(todo, Mapping):
        return False
    context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
    contract = todo_contract(dict(todo))
    review_mode = contract.get("mode") == "review" or (
        todo.get("review_only") is True or context.get("review_only") is True
    )
    if not review_mode:
        return False
    declared_tools = {
        str(tool_name).strip()
        for tool_name in (todo.get("tools") or [])
        if str(tool_name).strip()
    }
    skill_tools: set[str] = set()
    for execution_contract in skill_execution_contracts(
        ordered_todo_skill_names(dict(todo))
    ):
        skill_tools.update(execution_contract.get("required_tools") or [])
        skill_tools.update(execution_contract.get("optional_tools") or [])
    return "request_expert_review" in declared_tools | skill_tools


def _dbtl_operation_kind_for_tool_run(
    run_item: Dict[str, Any],
    *,
    todo: Mapping[str, Any] | None = None,
) -> str:
    """Classify DBTL tool events for budget accounting.

    Budget should model scientific validation cycles, not every tool event.
    A generation command followed by a validator is one iteration; a broken
    generation command is a checkpoint because it already consumed an attempt.
    """

    tool_name = str(run_item.get("name") or "")
    if tool_name in _CONTROL_TOOL_NAMES:
        return "control"
    if run_item.get("error") == "tool_not_allowed_for_todo":
        # Runtime policy rejection has no scientific observation and consumes
        # no DBTL iteration, including when replaying an old checkpoint.
        return "control"
    declared_operation = _skill_outcome_effect(run_item, "dbtl_operation_kind")
    if isinstance(declared_operation, str) and declared_operation:
        return declared_operation

    if tool_name == "run_code" and _todo_declares_review_preparation(todo):
        return "preparation"
    status = _dbtl_status_for_tool_run(run_item)
    if run_item.get("status") == "error" or status in {"fail", "error"}:
        return "checkpoint"
    return "unknown"


def _sequence_review_record_for_resolver_run(
    state: AgentState,
    run_item: Dict[str, Any],
) -> dict[str, str] | None:
    """Mint a compact review receipt from one trusted resolver success.

    The receipt is created by worker code, never copied from model-authored
    state.  Explicit selection must bind the latest human-selected candidate;
    an automatic result is accepted only before any selection exists.  In both
    modes the output binds its accession, candidate id, sequence digest, and
    Todo target.
    """

    if str(run_item.get("name") or "") != "run_command":
        return None
    tool_input = run_item.get("input")
    if not isinstance(tool_input, dict):
        return None
    tokens = _canonical_identity_resolver_tokens(tool_input)
    if tokens is None or _resolver_selection_violation(
        tool_name="run_command",
        tool_input=tool_input,
        state=state,
    ) is not None:
        return None
    has_explicit_selection = bool(
        _command_option_values(tokens, "--selected-accession")
        or _command_option_values(tokens, "--selected-candidate-id")
    )
    if run_item.get("status") != "done" or run_item.get("error"):
        return None

    resolved_review = _sequence_identity_next_review(run_item.get("output"))
    if resolved_review is None:
        return None
    _success_payload, next_review = resolved_review

    review_input = {
        "review_type": "sequence_selection",
        "data": next_review["data"],
    }
    try:
        sequence_identity_artifact_path(
            review_input,
            str(state.get("workspace") or "/home/user/bucket"),
        )
        review_data_sha256 = sequence_identity_review_data_sha256(review_input)
    except SequenceIdentityApprovalError:
        return None

    data = next_review["data"]
    binding = data.get("sequence_identity")
    recommended = data.get("recommended_candidate")
    if not isinstance(binding, dict):
        return None
    candidate_id = str(data.get("selected_candidate_id") or "").strip()
    if not candidate_id and isinstance(recommended, dict):
        candidate_id = str(recommended.get("candidate_id") or "").strip()
    accession = str(binding.get("source_accession") or "").strip()
    sequence_sha256 = str(
        binding.get("selected_sequence_sha256") or ""
    ).strip().lower()
    requested_target = str(binding.get("requested_target") or "").strip()
    requested_variant = str(
        data.get("requested_variant") or requested_target
    ).strip()
    trusted_target, trusted_variant = _trusted_sequence_target(state)
    trusted_effective_variant = trusted_variant or trusted_target
    trusted_selections = _trusted_sequence_selections(state)

    def matches_latest_selection(item: dict[str, str]) -> bool:
        return (
            (not item.get("candidate_id") or item["candidate_id"] == candidate_id)
            and (
                not item.get("accession")
                or _stable_accession(item["accession"])
                == _stable_accession(accession)
            )
            and item.get("sequence_sha256") == sequence_sha256
        )

    selection_is_bound = (
        has_explicit_selection
        and bool(trusted_selections)
        and any(matches_latest_selection(item) for item in trusted_selections)
    )
    selected_kind = str(
        (
            data.get("selected_sequence")
            if isinstance(data.get("selected_sequence"), dict)
            else {}
        ).get("kind")
        or ""
    ).strip().lower()

    def is_selectable_source(row: Any) -> bool:
        """Count sources for the selected molecule kind, not all evidence.

        UniProt rows can remain eligible protein-reference evidence beside an
        assembly-ready CDS. They must not turn one DNA source into an
        artificial multi-source ambiguity. Conversely, a separately reviewed
        protein/back-translation path may count protein rows, but not DNA rows.
        """

        if not isinstance(row, dict):
            return False
        if (
            row.get("eligible") is not True
            or row.get("disqualification_reason")
            or not re.fullmatch(
                r"[0-9a-fA-F]{64}",
                str(row.get("sequence_sha256") or "").strip(),
            )
        ):
            return False
        source_type = str(row.get("source_sequence_type") or "").strip().lower()
        resolved_type = str(
            row.get("resolved_sequence_type") or ""
        ).strip().lower()
        evidence_role = str(row.get("evidence_role") or "").strip().lower()
        is_protein_reference = bool(
            source_type == "protein"
            or evidence_role == "protein_reference"
            or resolved_type
            in {
                "protein",
                "protein_reference",
                "derived_variant_protein",
            }
        )
        if selected_kind == "dna":
            return not is_protein_reference
        if selected_kind == "protein":
            return is_protein_reference
        # A final sequence_identity.v3 review must declare the selected kind.
        # Missing/unknown kinds cannot authorize an automatic source choice.
        return False

    selectable_sources = [
        row for row in data.get("candidates") or [] if is_selectable_source(row)
    ]
    eligible_source_count = len(selectable_sources)
    selected_source_is_selectable = any(
        str(row.get("candidate_id") or "").strip() == candidate_id
        and str(row.get("sequence_sha256") or "").strip().lower()
        == sequence_sha256
        for row in selectable_sources
    )
    automatic_reason = str(data.get("selection_reason") or "").strip()
    automatic_is_unambiguous = (
        not has_explicit_selection
        and not trusted_selections
        and selected_source_is_selectable
        and (
            eligible_source_count == 1
            or automatic_reason == "requested_exact_accession"
        )
    )
    if (
        not trusted_target
        or requested_target != trusted_target
        or requested_variant != trusted_effective_variant
        or not re.fullmatch(r"[0-9a-f]{64}", sequence_sha256)
        or not (selection_is_bound or automatic_is_unambiguous)
    ):
        return None

    return {
        "status": "review_ready",
        "review_type": "sequence_selection",
        "selection_mode": "explicit" if selection_is_bound else "automatic",
        "review_data_sha256": review_data_sha256,
        "candidate_id": candidate_id,
        "source_accession": accession,
        "selected_sequence_sha256": sequence_sha256,
        "requested_target": requested_target,
        "requested_variant": requested_variant,
        "identity_artifact_path": str(binding.get("artifact_path") or "").strip(),
        "identity_artifact_sha256": str(
            binding.get("artifact_sha256") or ""
        ).strip().lower(),
    }


def _trusted_sequence_review_record(state: AgentState) -> dict[str, str] | None:
    """Return only the newest resolver-authored review receipt for this Todo."""

    current_todo_id = str(state.get("current_todo") or "")
    attempts = (
        ((state.get("dbtl_memory") or {}).get("attempts") or {}).get(
            current_todo_id
        )
        or []
    )
    trusted_target, trusted_variant = _trusted_sequence_target(state)
    trusted_effective_variant = trusted_variant or trusted_target
    latest_selections = _trusted_sequence_selections(state)
    newer_candidate_review_boundary = False
    for attempt in reversed(attempts):
        if _is_sequence_candidate_review_boundary(attempt):
            newer_candidate_review_boundary = True
        record = attempt.get("sequence_review_record")
        if not isinstance(record, dict):
            continue
        # Never fall back to an older resolver receipt if the newest one is
        # malformed or belongs to a superseded selection.
        if (
            str(attempt.get("tool_name") or "") != "run_command"
            or attempt.get("status") != "pass"
            or record.get("status") != "review_ready"
            or record.get("review_type") != "sequence_selection"
            or record.get("selection_mode") not in {"automatic", "explicit"}
            or record.get("requested_target") != trusted_target
            or record.get("requested_variant") != trusted_effective_variant
            or not re.fullmatch(
                r"[0-9a-f]{64}", str(record.get("review_data_sha256") or "")
            )
            or not re.fullmatch(
                r"[0-9a-f]{64}",
                str(record.get("selected_sequence_sha256") or ""),
            )
        ):
            return None

        record_candidate_id = str(record.get("candidate_id") or "")
        record_accession = str(record.get("source_accession") or "")
        record_sequence_sha256 = str(record["selected_sequence_sha256"])
        selection_mode = str(record["selection_mode"])
        explicit_selection_matches = bool(latest_selections) and any(
            (
                (not item.get("candidate_id") or item["candidate_id"] == record_candidate_id)
                and (
                    not item.get("accession")
                    or _stable_accession(item["accession"])
                    == _stable_accession(record_accession)
                )
                and item.get("sequence_sha256") == record_sequence_sha256
            )
            for item in latest_selections
        )
        if (
            selection_mode == "explicit" and not explicit_selection_matches
        ) or (
            selection_mode == "automatic"
            and (latest_selections or newer_candidate_review_boundary)
        ):
            return None
        return {
            key: str(value)
            for key, value in record.items()
            if isinstance(value, str)
        }
    return None


def _sequence_review_reference_digest(review_input: Any) -> str | None:
    """Parse the closed opaque-reference shape used in executor messages.

    ``None`` means no reference was submitted.  An empty string means a
    reference key was present but malformed, which callers must fail closed.
    """

    if not isinstance(review_input, dict):
        return None
    data = review_input.get("data")
    if not isinstance(data, dict) or _TRUSTED_SEQUENCE_REVIEW_REF_KEY not in data:
        return None
    if set(data) != {_TRUSTED_SEQUENCE_REVIEW_REF_KEY}:
        return ""
    digest = str(data.get(_TRUSTED_SEQUENCE_REVIEW_REF_KEY) or "").strip().lower()
    return digest if re.fullmatch(r"[0-9a-f]{64}", digest) else ""


def _trusted_sequence_review_data(
    state: AgentState,
    expected_sha256: str,
) -> dict[str, Any] | None:
    """Resolve an opaque reference from the latest trusted resolver output."""

    trusted_record = _trusted_sequence_review_record(state)
    if (
        trusted_record is None
        or trusted_record.get("review_data_sha256") != expected_sha256
    ):
        return None

    current_todo_id = str(state.get("current_todo") or "")
    for step in reversed(list(state.get("steps") or [])):
        step_todo_id = str(step.get("todo_id") or "")
        if step_todo_id and step_todo_id != current_todo_id:
            continue
        for run_item in reversed(list(step.get("tool_runs") or [])):
            if str(run_item.get("name") or "") != "run_command":
                continue
            tool_input = run_item.get("input")
            if not isinstance(tool_input, dict):
                continue
            resolver_tokens = _canonical_identity_resolver_tokens(tool_input)
            if resolver_tokens is None or any(
                token in {"--help", "-h"} for token in resolver_tokens
            ):
                continue

            # The first canonical resolver run is authoritative.  Never skip a
            # newer non-ready/mismatched run to resurrect an older payload.
            resolved_review = _sequence_identity_next_review(run_item.get("output"))
            if resolved_review is None:
                return None
            _success_payload, next_review = resolved_review
            candidate_data = next_review.get("data")
            if not isinstance(candidate_data, dict):
                return None
            candidate_input = {
                "review_type": "sequence_selection",
                "data": candidate_data,
            }
            try:
                candidate_sha256 = sequence_identity_review_data_sha256(
                    candidate_input
                )
            except SequenceIdentityApprovalError:
                return None
            if candidate_sha256 != expected_sha256:
                return None
            return copy.deepcopy(candidate_data)
    return None


def _vector_review_reference_digest(review_input: Any) -> str | None:
    """Parse the closed opaque-reference shape for vector-frame reviews.

    ``None`` means that no vector-review reference was submitted. An empty
    string means the reserved key or digest was malformed and must be rejected
    rather than treated as an ordinary model-authored review. Additional model
    fields beside the digest are intentionally ignored: they cannot authorize
    or alter anything because the worker hydrates the complete canonical card
    from the digest and replaces the submitted input before validation.
    """

    if not isinstance(review_input, dict):
        return None
    data = review_input.get("data")
    if not isinstance(data, dict) or _TRUSTED_VECTOR_REVIEW_REF_KEY not in data:
        return None
    if (
        str(review_input.get("review_type") or "").strip().lower()
        != "vector_frame_review"
    ):
        return ""
    digest = str(data.get(_TRUSTED_VECTOR_REVIEW_REF_KEY) or "").strip().lower()
    return digest if re.fullmatch(r"[0-9a-f]{64}", digest) else ""


def _trusted_vector_frame_review_payload(
    state: AgentState,
    expected_sha256: str,
) -> dict[str, Any] | None:
    """Resolve the newest canonical builder review in the active Todo only."""

    current_todo_id = str(state.get("current_todo") or "").strip()
    if not current_todo_id:
        return None
    active_todo = _current_todo_payload(state)
    if not _todo_uses_strict_vector_authority(active_todo):
        return None
    for step in reversed(list(state.get("steps") or [])):
        if str(step.get("todo_id") or "").strip() != current_todo_id:
            continue
        for run_item in reversed(list(step.get("tool_runs") or [])):
            if str(run_item.get("name") or "") != "run_command":
                continue
            tool_input = run_item.get("input")
            if not isinstance(tool_input, dict):
                continue
            builder_tokens = _canonical_vector_frame_review_builder_tokens(tool_input)
            if builder_tokens is None:
                continue

            # The newest canonical builder invocation is authoritative. Never
            # skip a failed, malformed, or digest-mismatched run to resurrect
            # an older review from this Todo.
            if (
                not _vector_frame_review_builder_matches_todo(
                    builder_tokens,
                    active_todo,
                )
                or run_item.get("status") != "done"
                or run_item.get("error")
            ):
                return None
            record = _vector_frame_review_producer_record(run_item.get("output"))
            if (
                record is None
                or record.get("review_payload_sha256") != expected_sha256
            ):
                return None
            review_payload = record.get("review_payload")
            review_artifact = record.get("review_artifact")
            if not isinstance(review_payload, dict) or not isinstance(
                review_artifact, Mapping
            ):
                return None
            hydrated_payload = copy.deepcopy(review_payload)
            # The builder writes the review file before it can describe that
            # file's own byte binding, so the artifact lives beside the
            # payload in the trusted producer record.  Reattach it only after
            # resolving the opaque digest from the active Todo.  The semantic
            # review digest deliberately excludes this top-level field, while
            # the browser can still verify the exact review file path and
            # SHA-256 that produced the card it is approving.
            hydrated_payload["artifact"] = copy.deepcopy(dict(review_artifact))
            return hydrated_payload
    return None


def _invalid_trusted_vector_review_reference_payload(
    error_type: str,
) -> dict[str, Any]:
    return {
        "status": "invalid_vector_frame_review_payload",
        "tool": "request_expert_review",
        "error_type": error_type,
        "review_type": "vector_frame_review",
        "retryable": False,
        "fallback_allowed": False,
        "instruction": (
            "Do not reconstruct or edit the vector-frame review. Run the "
            "canonical review builder again after producing new substantive "
            "artifacts, then pass only its opaque trusted review reference."
        ),
    }


def _close_trusted_vector_review_reference_failure(
    state: AgentState,
    *,
    error_type: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Fail the active Todo after a closed opaque-review contract violation.

    These errors explicitly declare both retry and fallback unavailable. Merely
    returning their JSON to the executor leaves the Todo running and lets the
    model submit the same malformed reference indefinitely. Persist the DBTL
    stop reason and use the ordinary phase-state failure path so downstream
    cancellation, scheduler routing, terminal inspection, and visible run
    finalization remain consistent.
    """

    todo_id = state.get("current_todo")
    memory = ensure_dbtl_memory(state)
    mark_todo_stopped(memory, todo_id, error_type)
    patch = mark_todo_failed_and_close_phase(
        state,
        todo_id=todo_id,
        result=payload,
        validation_summary=error_type,
    )
    patch["dbtl_memory"] = memory
    return patch


def _record_dbtl_tool_attempt(state: AgentState, run_item: Dict[str, Any]) -> None:
    if _recorded_skill_outcome_transition(run_item) is None:
        transition = _match_active_skill_outcome_transition(state, run_item)
        if transition is not None:
            run_item[_SKILL_OUTCOME_TRANSITION_KEY] = transition
    memory = ensure_dbtl_memory(state)
    todo = _current_todo(state)
    upsert_task_frame(memory, todo=todo, goal=state.get("goal"))

    todo_id = str((todo or {}).get("id") or state.get("current_todo") or "__unknown__")
    operation_kind = _dbtl_operation_kind_for_tool_run(run_item, todo=todo)
    iteration_policy = get_todo_iteration_state(memory, todo_id)
    iteration = iteration_policy["next_iteration"]
    tool_name = str(run_item.get("name") or "unknown_tool")
    event_index = len(memory.setdefault("attempts", {}).get(todo_id, [])) + 1
    attempt_id = f"{todo_id}:{iteration}:{tool_name}:{event_index}"
    output = run_item.get("output")
    if _recorded_skill_outcome_transition(run_item) is not None:
        # Diagnostic text belongs to the source result; the Skill-owned outcome
        # summary is the lifecycle signal recorded by DBTL.
        summary = _summarize_tool_run(run_item)
    else:
        summary = _extract_summary(output, fallback=_summarize_tool_run(run_item))
    artifacts = _extract_artifacts(output)
    for artifact in artifacts:
        artifact.setdefault("source_tool", tool_name)

    attempt_record: DBTLAttemptRecord = {
        "attempt_id": attempt_id,
        "tool_name": tool_name,
        "operation_kind": operation_kind,
        "todo_id": todo_id,
        "phase_id": (todo or {}).get("phase_id") or state.get("active_phase"),
        "stage_skill": (todo or {}).get("stage_skill"),
        "iteration": iteration,
        "status": _dbtl_status_for_tool_run(run_item),
        "tool_input": run_item.get("input"),
        "tool_input_fingerprint": _tool_input_fingerprint(
            run_item.get("input")
        ),
        "summary": summary,
        "metrics": _extract_metrics(output),
        "artifacts": artifacts,
        "failure_modes": _failure_modes_for_tool_run(run_item),
        "next_action": None,
        "raw_audit_id": f"{attempt_id}:raw",
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    if run_item.get("human_review_consumed") is True:
        attempt_record["human_review_consumed"] = True
    structured_output = _parse_structured_value(output)
    tool_input = run_item.get("input")
    if (tool_name == "read_uploaded_input_facts" and run_item.get("status") == "done"
            and not run_item.get("error") and (todo or {}).get("todo_type") == "upload_inspection"):
        from agent_worker.uploaded_input_facts import account_json_facts_page
        account_json_facts_page(attempt_record, structured_output, memory["attempts"].get(todo_id, []),
                                max_iterations=iteration_policy["max_iterations"])
    sequence_review_record = _sequence_review_record_for_resolver_run(
        state,
        run_item,
    )
    if sequence_review_record is not None:
        attempt_record["sequence_review_record"] = sequence_review_record
    elif tool_name == "run_command" and isinstance(tool_input, dict):
        resolver_tokens = _canonical_identity_resolver_tokens(tool_input)
        if resolver_tokens is not None and not any(
            token in {"--help", "-h"} for token in resolver_tokens
        ):
            # A newer canonical resolver attempt, even a failed/incomplete one,
            # invalidates an older ready payload.  The trusted-reader stops at
            # this newest marker instead of falling back to stale evidence.
            attempt_record["sequence_review_record"] = {
                "status": "not_ready",
                "review_type": "sequence_selection",
            }
    if (
        isinstance(tool_input, dict)
        and isinstance(structured_output, dict)
        and structured_output.get("status") == "selection_recorded"
    ):
        selection_validation, _selection_error = (
            _validated_declared_skill_selection_response(
                structured_output.get("review_response"),
                tool_input,
                allowed_skills=_todo_assigned_skills(todo) or None,
            )
        )
        if selection_validation is not None and (
            structured_output.get("selected_rows")
            == selection_validation.get("selected_rows")
            and structured_output.get("interaction_contract")
            == selection_validation.get("interaction_contract")
        ):
            review_data = (
                tool_input.get("data")
                if isinstance(tool_input.get("data"), dict)
                else {}
            )
            attempt_record["skill_selection_record"] = {
                **copy.deepcopy(structured_output),
                "review_data_sha256": hashlib.sha256(
                    _json.dumps(
                        review_data,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                        default=str,
                    ).encode("utf-8")
                ).hexdigest(),
            }

    record_attempt(
        memory,
        attempt_record,
    )


_DOCUMENT_PARSE_SUCCESS_STATES = {
    "completed",
}

_ERROR_CORRECTION_SCRIPT_PATH = (
    "/home/user/skills/error-correction/scripts/assess_error_correction.py"
)
_OLIGO_ORDER_SCRIPT_PATH = (
    "/home/user/skills/oligo-order/scripts/generate_order.py"
)
_ERROR_CORRECTION_ARTIFACT_ROLES = {
    "correction_plan_json",
    "error_correction_plan",
    "error_correction_plan_json",
}
_STRICT_RUNTIME_ARTIFACT_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def _canonical_error_correction_tokens(
    command: str,
    *,
    expected_output_dir: str,
) -> list[str] | None:
    """Return argv only for the direct canonical correction invocation."""

    _ = expected_output_dir
    invocation = command.strip()
    if not invocation or _has_active_shell_control(invocation):
        return None
    try:
        tokens = shlex.split(invocation, comments=True, posix=True)
    except ValueError:
        return None

    script_index = 2 if len(tokens) > 1 and tokens[1] == "-u" else 1
    if (
        not tokens
        or tokens[0] not in _STRICT_PYTHON_INTERPRETERS
        or len(tokens) <= script_index
        or tokens[script_index] != _ERROR_CORRECTION_SCRIPT_PATH
        or any(
            token.endswith(".py") and token != _ERROR_CORRECTION_SCRIPT_PATH
            for token in tokens
        )
    ):
        return None
    return tokens


def _strict_declared_runtime_artifacts(value: Any) -> list[dict[str, Any]]:
    """Read only unambiguous path+sha256+role records from tool output.

    Canonical builders may project the same artifact in both a singular
    ``artifact`` field and ``output_artifacts``.  Those copies are one binding,
    not competing revisions.  A format-valid but different digest for the same
    path and role is therefore a hard integrity conflict and yields no trusted
    artifact.
    """

    artifacts: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    path_role_sha256: dict[tuple[str, str], str] = {}
    for payload in _iter_tool_payloads(value):
        candidates: list[Any] = []
        artifact = payload.get("artifact")
        if isinstance(artifact, Mapping):
            candidates.append(artifact)
        output_artifacts = payload.get("output_artifacts")
        if isinstance(output_artifacts, list):
            candidates.extend(output_artifacts)
        for candidate in candidates:
            if not isinstance(candidate, Mapping):
                continue
            path = str(candidate.get("path") or "").strip()
            sha256 = str(candidate.get("sha256") or "").strip().lower()
            role = str(candidate.get("role") or "").strip().lower()
            if (
                not path
                or not role
                or ".." in PurePosixPath(path).parts
                or not _STRICT_RUNTIME_ARTIFACT_SHA256_RE.fullmatch(sha256)
            ):
                continue
            binding_key = (path, role)
            prior_sha256 = path_role_sha256.get(binding_key)
            if prior_sha256 is not None and prior_sha256 != sha256:
                return []
            path_role_sha256[binding_key] = sha256
            key = (path, sha256, role)
            if key in seen:
                continue
            seen.add(key)
            record: dict[str, Any] = {
                "path": path,
                "sha256": sha256,
                "role": role,
            }
            schema_version = candidate.get("schema_version")
            if isinstance(schema_version, str) and schema_version.strip():
                record["schema_version"] = schema_version.strip()
            artifacts.append(record)
    return artifacts


def _error_correction_build_completion(
    state: AgentState,
    tool_runs: list[Dict[str, Any]],
) -> tuple[str, list[dict[str, Any]]] | None:
    """Return trusted completion evidence for the review-free correction phase."""

    todo = _current_todo(state)
    if not isinstance(todo, dict):
        return None
    context = todo.get("context") if isinstance(todo.get("context"), dict) else {}
    phase_id = str(todo.get("phase_id") or context.get("phase_id") or "").strip()
    stage_skill = str(
        todo.get("stage_skill") or context.get("stage_skill") or ""
    ).strip()
    if (
        phase_id != "error-correction"
        or stage_skill != "error-correction"
        or context.get("build_only") is not True
        or context.get("no_expert_review") is not True
        or not tool_runs
        or any(run.get("status") == "error" for run in tool_runs)
    ):
        return None

    contract = (
        context.get("error_correction_command_contract")
        if isinstance(context.get("error_correction_command_contract"), dict)
        else {}
    )
    expected_output_dir = str(contract.get("output_dir") or "").rstrip("/")
    if not expected_output_dir:
        return None
    primer_artifact = (
        context.get("primer_design_artifact")
        if isinstance(context.get("primer_design_artifact"), dict)
        else {}
    )
    expected_primer_design = str(primer_artifact.get("path") or "").strip()

    records: list[dict[str, Any]] = []
    summary = "Error-correction assessment completed."
    for run in tool_runs:
        if (
            run.get("name") != "run_command"
            or _dbtl_status_for_tool_run(run) != "pass"
        ):
            continue
        tool_input = run.get("input") if isinstance(run.get("input"), dict) else {}
        command = str(tool_input.get("command") or "").strip()
        tokens = _canonical_error_correction_tokens(
            command,
            expected_output_dir=expected_output_dir,
        )
        if tokens is None:
            continue
        primer_designs = _command_option_values(tokens, "--primer-design")
        output_dirs = _command_option_values(tokens, "--output-dir")
        if (
            len(primer_designs) != 1
            or len(output_dirs) != 1
            or output_dirs[0].rstrip("/") != expected_output_dir
            or (
                expected_primer_design
                and primer_designs[0] != expected_primer_design
            )
            or _command_option_values(tokens, "--length")
            or _command_option_values(tokens, "--oligo-count")
        ):
            continue
        success_payloads = [
            payload
            for payload in _iter_tool_payloads(run.get("output"))
            if str(payload.get("status") or "").strip().lower() == "success"
        ]
        if len(success_payloads) != 1:
            continue
        success_payload = success_payloads[0]
        input_binding = success_payload.get("input_binding")
        if not isinstance(input_binding, Mapping):
            continue
        if (
            input_binding.get("binding_status") != "verified"
            or not _STRICT_RUNTIME_ARTIFACT_SHA256_RE.fullmatch(
                str(input_binding.get("sequence_sha256") or "").strip().lower()
            )
            or not _STRICT_RUNTIME_ARTIFACT_SHA256_RE.fullmatch(
                str(input_binding.get("primer_set_sha256") or "").strip().lower()
            )
        ):
            continue
        expected_path = f"{expected_output_dir}/correction_plan.json"
        for artifact in _strict_declared_runtime_artifacts(success_payload):
            if (
                artifact["role"] not in _ERROR_CORRECTION_ARTIFACT_ROLES
                or artifact["path"] != expected_path
                or artifact.get("schema_version") != "error_correction_plan.v1"
            ):
                continue
            record = dict(artifact)
            record["source_tool"] = "run_command"
            record["tool_run_id"] = _tool_call_id(run)
            records.append(record)
        summary = _extract_summary(success_payload, summary)

    if not records:
        return None
    unique = {
        (record["path"], record["sha256"], record["role"]): record
        for record in records
    }
    return summary, list(unique.values())


def _document_parse_completion_summary(tool_runs: list[Dict[str, Any]]) -> str | None:
    """Return a deterministic todo result for successful parse-job creation."""

    if not tool_runs:
        return None
    if any(run.get("name") != "request_document_parse" for run in tool_runs):
        return None

    summaries: list[str] = []
    for run in tool_runs:
        payload = _parse_structured_value(run.get("output"))
        if not isinstance(payload, dict):
            return None
        status = str(payload.get("status") or "").strip()
        if run.get("status") == "error" or status not in _DOCUMENT_PARSE_SUCCESS_STATES:
            return None
        job_id = payload.get("parse_job_id") or payload.get("job_id")
        source = payload.get("source_key") or payload.get("source_file_name") or "PDF"
        manifest = payload.get("output_manifest") if isinstance(payload.get("output_manifest"), dict) else {}
        full_md_key = None
        for file in manifest.get("files") or []:
            if not isinstance(file, dict):
                continue
            if file.get("role") == "full_markdown":
                full_md_key = file.get("key") or file.get("storage_key")
                break
        summaries.append(
            f"MinerU PDF parse completed: source={source}, job_id={job_id}"
            + (f", full_md={full_md_key}." if full_md_key else ".")
        )

    return "\n".join(summaries)


def _should_auto_close_document_parse_todo(state: AgentState) -> bool:
    """Return True only for parse-only todos that do not need bundle reading.

    A completed MinerU job means the parse bundle exists. For user-facing PDF
    reading, summarization, or protocol extraction, the current todo must stay
    open so the executor can read `full.md`/JSON through
    `read_document_parse_file` and answer from the parsed artifact, not from the
    job-creation event.
    """

    todo = _current_todo_payload(state)
    if not isinstance(todo, dict):
        return True

    context = todo.get("context") if isinstance(todo.get("context"), dict) else {}
    tools = {
        str(item).strip()
        for item in (todo.get("tools") or [])
        if str(item).strip()
    }
    skill_names = {
        str(item).strip()
        for item in (todo.get("skills") or [])
        if str(item).strip()
    }
    context_skills = context.get("skills")
    if isinstance(context_skills, list):
        skill_names.update(
            str(item).strip() for item in context_skills if str(item).strip()
        )
    stage_skill = str(todo.get("stage_skill") or context.get("stage_skill") or "").strip()

    if (
        "read_document_parse_file" in tools
        or "pdf2md-mineru" in skill_names
        or stage_skill == "pdf2md-mineru"
        or context.get("todo_type") == "pdf_mineru_parse"
    ):
        return False

    return True


def _document_parse_failure_summary(tool_runs: list[Dict[str, Any]]) -> str | None:
    """Return a terminal failure summary for MinerU parse tool failures."""

    if not tool_runs:
        return None
    if any(run.get("name") != "request_document_parse" for run in tool_runs):
        return None

    summaries: list[str] = []
    for run in tool_runs:
        payload = _parse_structured_value(run.get("output"))
        if not isinstance(payload, dict):
            return None
        status = str(payload.get("status") or "").strip().lower()
        if status not in _FAILED_STATUS_VALUES:
            return None
        job_id = payload.get("parse_job_id") or payload.get("job_id")
        source = payload.get("source_key") or payload.get("source_file_name") or "PDF"
        error = payload.get("error") or payload.get("error_message") or "unknown error"
        retryable = payload.get("retryable")
        retry_hint = (
            "Retry later."
            if retryable
            else "Automatic retry is not currently available."
        )
        summaries.append(
            f"MinerU PDF parse failed: source={source}, job_id={job_id}, "
            f"error={error}. {retry_hint}"
        )

    return "\n".join(summaries)


def _normalize_review_input_fields(review_input: Dict[str, Any]) -> Dict[str, Any]:
    """Restore request_expert_review data/options serialized as JSON strings.

    Without parsing, the frontend renders the string one character at a time as
    a malformed card. Preserve the original value when parsing fails.
    """
    for field in ("data", "options"):
        value = review_input.get(field)
        if isinstance(value, str) and value.strip().startswith(("{", "[")):
            try:
                review_input[field] = _json.loads(value)
            except (_json.JSONDecodeError, ValueError):
                pass
    return review_input


def _enrich_review_input_with_metric_trends(
    state: AgentState,
    review_input: Dict[str, Any],
) -> Dict[str, Any]:
    """Attach DBTL metric trend data to expert-review payloads.

    Review cards are the natural place where a scientific iteration pauses for
    user/expert judgment. The LLM should not have to serialize the full trend
    itself; it is safer to derive the chart from recorded tool attempts.
    """

    if not isinstance(review_input, dict):
        return review_input

    review_type = str(review_input.get("review_type") or "").strip()
    if review_type not in _METRIC_TREND_REVIEW_TYPES:
        return review_input

    todo_id = str(review_input.get("todo_id") or state.get("current_todo") or "")
    trends = build_dbtl_metric_trends(state.get("dbtl_memory"), todo_id)
    if not trends:
        return review_input

    enriched = dict(review_input)
    data = enriched.get("data")
    data_dict = dict(data) if isinstance(data, dict) else {}
    data_dict.setdefault("iteration_metrics", trends)
    enriched["data"] = data_dict
    return enriched


def _numeric_value(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _parse_tool_output_json(output: Any) -> Dict[str, Any] | None:
    """Parse a recorded tool-run output into a dict (tool outputs are JSON strings)."""
    if isinstance(output, dict):
        return output
    if not isinstance(output, str) or not output.strip():
        return None
    try:
        payload = _json.loads(output.strip())
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def _latest_assembly_design_output(state: AgentState) -> Dict[str, Any] | None:
    """Most recent assembly/oligo DESIGN tool-run output (validate_primers,
    run_primerize, validate_assembly, run_omega, oligo-order) parsed as a dict — used
    to backfill an assembly review card when the executor passed empty review data."""
    for step in reversed(list(state.get("steps") or [])):
        for run in reversed(list(step.get("tool_runs") or [])):
            payload = _parse_tool_output_json(run.get("output"))
            if not isinstance(payload, dict):
                continue
            if any(
                k in payload
                for k in (
                    "primers", "gene_length", "total_oligos", "num_oligos",
                    "subpools", "min_gene_fidelity", "oligo_count",
                )
            ) or (isinstance(payload.get("metrics"), dict) and payload["metrics"]):
                return payload
    return None


def _assembly_metrics_from_output(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Map a design tool-run output to the metric keys the AssemblyReview card reads."""
    m: Dict[str, Any] = {}
    if isinstance(payload.get("metrics"), dict):
        m.update({k: v for k, v in payload["metrics"].items() if v is not None})
    primers = payload.get("primers")
    if isinstance(primers, list) and primers:
        m.setdefault("primer_count", len(primers))
        tms = [
            p.get("tm") for p in primers
            if isinstance(p, dict) and isinstance(p.get("tm"), (int, float))
        ]
        if tms:
            m.setdefault("min_tm", round(min(tms), 1))
            m.setdefault("max_tm", round(max(tms), 1))
            m.setdefault("tm_mean", round(sum(tms) / len(tms), 1))
        lens = [
            p.get("length") for p in primers
            if isinstance(p, dict) and isinstance(p.get("length"), (int, float))
        ]
        if lens:
            m.setdefault("min_length", min(lens))
            m.setdefault("max_length", max(lens))
    for key in (
        "gene_length", "total_oligos", "num_oligos", "oligo_count", "subpools",
        "pool_count", "min_gene_fidelity", "mean_pool_fidelity", "bottleneck_gene",
        "assembly_steps", "strategy", "num_primers", "primer_count",
    ):
        val = payload.get(key)
        if val is not None:
            m.setdefault(key, val)
    return m


def _enrich_assembly_review_input(
    state: AgentState,
    review_input: Dict[str, Any],
) -> Dict[str, Any]:
    """Backfill an assembly review card's metrics from the recorded design tool output
    when the executor submitted empty/slim review data (the '—'-everywhere card). The
    numbers are derived from the last validator/generator run rather than trusting the
    LLM to re-serialize them — same philosophy as _enrich_review_input_with_metric_trends.
    Never overrides real executor-provided metrics."""
    if not isinstance(review_input, dict):
        return review_input
    if str(review_input.get("review_type") or "").strip() not in {
        "assembly_review", "assembly_strategy_review",
    }:
        return review_input

    data = review_input.get("data")
    data_dict = dict(data) if isinstance(data, dict) else {}
    existing = data_dict.get("metrics")
    if isinstance(existing, dict) and any(
        v not in (None, "", [], {}) for v in existing.values()
    ):
        return review_input  # executor already provided real metrics

    payload = _latest_assembly_design_output(state)
    if not payload:
        return review_input
    metrics = _assembly_metrics_from_output(payload)
    if not metrics:
        return review_input

    enriched = dict(review_input)
    data_dict["metrics"] = {
        **metrics, **(existing if isinstance(existing, dict) else {})
    }
    if metrics.get("gene_length") is not None and data_dict.get("gene_length") is None:
        data_dict["gene_length"] = metrics["gene_length"]
    if isinstance(payload.get("primers"), list) and not data_dict.get("primers"):
        data_dict["primers"] = payload["primers"][:12]
    enriched["data"] = data_dict
    return enriched


def _canonical_oligo_order_tokens(tool_input: Any) -> list[str] | None:
    """Return argv only for the canonical, direct oligo-order generator."""

    if not isinstance(tool_input, dict):
        return None
    raw_command = tool_input.get("command")
    command = raw_command.strip() if isinstance(raw_command, str) else ""
    if not command or _has_active_shell_control(command):
        return None
    try:
        tokens = shlex.split(command, comments=True, posix=True)
    except ValueError:
        return None

    script_index = 2 if len(tokens) > 1 and tokens[1] == "-u" else 1
    if (
        not tokens
        or tokens[0] not in _STRICT_PYTHON_INTERPRETERS
        or len(tokens) <= script_index
        or tokens[script_index] != _OLIGO_ORDER_SCRIPT_PATH
        or any(
            token.endswith(".py") and token != _OLIGO_ORDER_SCRIPT_PATH
            for token in tokens
        )
        or len(_command_option_values(tokens, "--input")) != 1
        or len(_command_option_values(tokens, "--output")) != 1
    ):
        return None
    return tokens


def _latest_canonical_order_output(state: AgentState) -> Dict[str, Any] | None:
    """Return the newest valid order-generator result for the current Todo.

    The first canonical invocation encountered while walking backwards is
    authoritative. If that newest attempt failed or produced inconsistent
    output, do not resurrect data from an older order attempt.
    """

    current_todo_id = str(state.get("current_todo") or "")
    for step in reversed(list(state.get("steps") or [])):
        step_todo_id = str(step.get("todo_id") or "")
        if current_todo_id and step_todo_id and step_todo_id != current_todo_id:
            continue
        for run in reversed(list(step.get("tool_runs") or [])):
            tokens = _canonical_oligo_order_tokens(run.get("input"))
            if str(run.get("name") or "") != "run_command" or tokens is None:
                continue
            if _dbtl_status_for_tool_run(run) != "pass":
                return None

            payloads = [
                payload
                for payload in _iter_tool_payloads(run.get("output"))
                if str(payload.get("status") or "").strip().lower() == "success"
            ]
            if len(payloads) != 1:
                return None
            payload = payloads[0]
            summary = payload.get("summary")
            output_file = str(payload.get("output_file") or "").strip()
            if not isinstance(summary, dict) or not output_file:
                return None

            oligo_count = _numeric_value(payload.get("oligo_count"))
            summary_count = _numeric_value(summary.get("total_oligos"))
            total_bases = _numeric_value(payload.get("total_bases"))
            summary_bases = _numeric_value(summary.get("total_bases"))
            estimated_cost = _numeric_value(summary.get("estimated_cost_cny"))
            if (
                oligo_count is None
                or oligo_count <= 0
                or summary_count != oligo_count
                or total_bases is None
                or total_bases <= 0
                or summary_bases != total_bases
                or estimated_cost is None
                or estimated_cost < 0
            ):
                return None
            return copy.deepcopy(payload)
    return None


def _set_missing_value(target: dict[str, Any], key: str, value: Any) -> None:
    """Backfill one absent review field without replacing submitted data."""

    if value not in (None, "", [], {}) and target.get(key) in (None, "", [], {}):
        target[key] = copy.deepcopy(value)


def _enrich_order_review_input(
    state: AgentState,
    review_input: Dict[str, Any],
) -> Dict[str, Any]:
    """Backfill an order card from authoritative generator output.

    Executors occasionally omit cost, count, files, or continuation readiness
    when copying a successful ``generate_order.py`` result into an
    ``order_preview`` call. Those fields are deterministic tool evidence, so
    the runtime restores only missing values and never asks the model to
    reproduce them from memory.
    """

    if not isinstance(review_input, dict):
        return review_input
    if str(review_input.get("review_type") or "").strip() != "order_preview":
        return review_input

    payload = _latest_canonical_order_output(state)
    if payload is None:
        return review_input

    enriched = dict(review_input)
    data = enriched.get("data")
    data_dict = dict(data) if isinstance(data, dict) else {}
    tool_summary = payload.get("summary")
    summary = dict(tool_summary) if isinstance(tool_summary, dict) else {}

    canonical_metrics = dict(summary)
    canonical_metrics.setdefault("total_oligos", payload.get("oligo_count"))
    canonical_metrics.setdefault("oligo_count", payload.get("oligo_count"))
    canonical_metrics.setdefault("total_bases", payload.get("total_bases"))
    canonical_metrics.setdefault("amount_nmol", payload.get("amount_nmol"))
    existing_metrics = data_dict.get("metrics")
    metrics = dict(existing_metrics) if isinstance(existing_metrics, dict) else {}
    for key, value in canonical_metrics.items():
        _set_missing_value(metrics, key, value)
    data_dict["metrics"] = metrics

    existing_summary = data_dict.get("summary")
    if isinstance(existing_summary, dict):
        merged_summary = dict(existing_summary)
        for key, value in summary.items():
            _set_missing_value(merged_summary, key, value)
        data_dict["summary"] = merged_summary
    elif existing_summary in (None, "", [], {}):
        data_dict["summary"] = copy.deepcopy(summary)

    order_summary_values = {
        **summary,
        "oligo_count": payload.get("oligo_count"),
        "output_file": payload.get("output_file"),
        "order_file": payload.get("output_file"),
        "amount_nmol": payload.get("amount_nmol"),
        "primer_set_sha256": payload.get("primer_set_sha256"),
        "order_sequence_list_sha256": payload.get("order_sequence_list_sha256"),
        "target_sequence_sha256": payload.get("target_sequence_sha256"),
        "order_file_sha256": payload.get("order_file_sha256"),
    }
    existing_order_summary = data_dict.get("order_summary")
    order_summary = (
        dict(existing_order_summary)
        if isinstance(existing_order_summary, dict)
        else {}
    )
    for key, value in order_summary_values.items():
        _set_missing_value(order_summary, key, value)
    data_dict["order_summary"] = order_summary

    for key in (
        "oligo_count",
        "total_bases",
        "amount_nmol",
        "format",
        "output_artifacts",
        "report_files",
        "handoff_ready",
        "handoff_blockers",
        "readiness",
        "automation_readiness",
        "protocol_entry_validation",
        "assembly_mode",
        "error_correction",
        "warnings",
        "primer_set_sha256",
        "order_sequence_list_sha256",
        "target_sequence_sha256",
        "order_file_sha256",
    ):
        _set_missing_value(data_dict, key, payload.get(key))
    _set_missing_value(
        data_dict,
        "estimated_cost_cny",
        summary.get("estimated_cost_cny"),
    )
    _set_missing_value(data_dict, "output_file", payload.get("output_file"))
    _set_missing_value(data_dict, "order_file", payload.get("output_file"))

    report_files = payload.get("report_files")
    output_files = [str(payload.get("output_file") or "").strip()]
    if isinstance(report_files, dict):
        output_files.extend(
            str(value).strip()
            for key, value in report_files.items()
            if not key.endswith("_error")
            and not key.endswith("_status")
            and isinstance(value, str)
            and value.strip()
        )
    _set_missing_value(
        data_dict,
        "output_files",
        list(dict.fromkeys(path for path in output_files if path)),
    )

    enriched["data"] = data_dict
    return enriched


def _enrich_assembly_strategy_review_input(
    review_input: Dict[str, Any],
) -> Dict[str, Any]:
    """Preserve a skill/tool-authored strategy review without scientific guesses.

    Success estimates, difficulty grades, risk scores, evidence claims, and
    downstream-release decisions belong to the selected skill and its
    executable artifacts. Reconstructing them from target length or review
    prose made a slim model-authored card appear validated.

    Artifact path, SHA-256, schema, producer, and validator bindings are checked
    separately by ``review_evidence_preflight``. Missing scientific fields must
    therefore remain missing instead of being silently fabricated here.
    """

    return review_input


def _sequence_candidate_phase_role(todo: Any) -> str:
    if not isinstance(todo, Mapping):
        return ""
    context = todo.get("context")
    context = context if isinstance(context, Mapping) else {}
    return str(context.get("sequence_phase_role") or "").strip()


def _sequence_candidate_workflow_run_id(todo: Any) -> str:
    if not isinstance(todo, Mapping):
        return ""
    context = todo.get("context")
    context = context if isinstance(context, Mapping) else {}
    return str(
        todo.get("workflow_run_id") or context.get("workflow_run_id") or ""
    ).strip()


def _candidate_set_review_reference_digest(review_input: Any) -> str | None:
    """Parse the closed opaque-reference shape for the cohort review."""

    if not isinstance(review_input, Mapping):
        return None
    data = review_input.get("data")
    if (
        not isinstance(data, Mapping)
        or _TRUSTED_CANDIDATE_SET_REVIEW_REF_KEY not in data
    ):
        return None
    if set(data) != {_TRUSTED_CANDIDATE_SET_REVIEW_REF_KEY}:
        return ""
    if str(review_input.get("review_type") or "").strip() != "sequence_selection":
        return ""
    digest = str(
        data.get(_TRUSTED_CANDIDATE_SET_REVIEW_REF_KEY) or ""
    ).strip().lower()
    return digest if re.fullmatch(r"[0-9a-f]{64}", digest) else ""


async def _read_candidate_set_artifact_bytes(
    *,
    todo: Mapping[str, Any],
    session_id: str,
    user_id: str,
) -> dict[str, bytes] | None:
    context = todo.get("context")
    context = context if isinstance(context, Mapping) else {}
    binding = context.get("candidate_set_artifacts")
    if not isinstance(binding, Mapping):
        return None
    manager = await sandbox_manager.get_or_create_manager(session_id, user_id)
    result: dict[str, bytes] = {}
    seen_paths: set[str] = set()
    for field in ("candidates", "review_payload"):
        artifact = binding.get(field)
        if not isinstance(artifact, Mapping):
            return None
        path = str(artifact.get("path") or "").strip()
        digest = str(artifact.get("sha256") or "").strip().lower()
        if (
            not path.startswith("/home/user/bucket/")
            or path in seen_paths
            or re.fullmatch(r"sha256:[0-9a-f]{64}", digest) is None
        ):
            return None
        try:
            raw = await asyncio.to_thread(
                manager.read_file_bytes,
                path,
                10_000_000,
            )
        except (OSError, ValueError, KeyError):
            return None
        if (
            not isinstance(raw, bytes)
            or "sha256:" + hashlib.sha256(raw).hexdigest() != digest
        ):
            return None
        seen_paths.add(path)
        result[path] = raw
    return result


async def _read_sequence_panel_artifact_bytes(
    *,
    todo: Any,
    review_input: Any,
    session_id: str,
    user_id: str,
) -> dict[str, bytes] | None:
    """Revalidate the exact panel bytes before showing or consuming a card."""

    if not sequence_panel_review_matches_todo(todo, review_input):
        return None
    context = todo["context"]
    try:
        manager = await sandbox_manager.get_or_create_manager(session_id, user_id)
        artifact_bytes: dict[str, bytes] = {}
        for kind in ("candidates", "review"):
            # The full control-Todo validator above binds these absolute
            # workspace paths to the public keys on this exact card.
            path = context[f"sequence_panel_{kind}_output_path"]
            artifact_bytes[path] = await asyncio.to_thread(
                manager.read_file_bytes,
                path,
                10_000_000,
            )
    except (OSError, ValueError, KeyError, SandboxUnavailableError):
        return None
    if sequence_panel_artifact_byte_evidence(todo, review_input, artifact_bytes) is None:
        return None
    return artifact_bytes


def _sequence_panel_artifact_failure(state: AgentState) -> dict[str, Any]:
    return mark_todo_failed_and_close_phase(
        state,
        todo_id=state.get("current_todo"),
        result={
            "status": "error",
            "error_type": "sequence_panel_artifact_evidence_invalid",
        },
        validation_summary="sequence_panel_artifact_evidence_invalid",
    )


_PUBLIC_SEQUENCE_CANDIDATE_FIELDS = {
    "candidate_row_id",
    "candidate_id",
    "resolver_candidate_id",
    "requested_target",
    "accession",
    "source_accession",
    "id",
    "name",
    "title",
    "protein_name",
    "source_database",
    "database",
    "organism",
    "species",
    "length",
    "sequence_length",
    "source_sequence_type",
    "resolved_sequence_type",
    "evidence_role",
    "sequence_sha256",
    "eligible",
    "disqualification_reason",
}


def _public_candidate_set_review_input(
    private_review: Mapping[str, Any],
    *,
    lang: str,
) -> dict[str, Any] | None:
    """Project an explicit browser card without storage/debug internals."""

    data = private_review.get("data")
    if not isinstance(data, Mapping):
        return None
    rows = data.get("candidates")
    if not isinstance(rows, list) or not rows:
        return None
    public_rows: list[dict[str, Any]] = []
    for raw_row in rows:
        if not isinstance(raw_row, Mapping):
            return None
        public_rows.append(
            {
                key: copy.deepcopy(value)
                for key, value in raw_row.items()
                if key in _PUBLIC_SEQUENCE_CANDIDATE_FIELDS
            }
        )
    public_data: dict[str, Any] = {
        key: copy.deepcopy(data[key])
        for key in (
            "decision",
            "review_type",
            "resolution_mode",
            "requested_targets",
            "selection_mode",
            "selection_subject",
            "eligible_count",
            "review_contract_required",
            "review_contract_id",
            "review_contract",
            "interaction_contract",
            "selection_control",
        )
        if key in data
    }
    public_data["candidates"] = public_rows
    projected = {
        key: copy.deepcopy(private_review[key])
        for key in (
            "review_type",
            "summary",
            "reasoning",
            "review_contract_required",
            "review_contract_id",
            "review_contract",
            "options",
        )
        if key in private_review
    }
    projected["data"] = public_data
    projected["requires_input"] = False
    projected["requires_review"] = True
    projected["force_review"] = True
    projected = _normalize_review_options(projected, lang)
    serialized = _json.dumps(projected, ensure_ascii=False)
    if (
        "/home/user/" in serialized
        or "private_debug_path" in serialized
        or "traceback" in serialized.lower()
    ):
        return None
    return projected


async def _trusted_candidate_set_review_runtime(
    state: AgentState,
    *,
    expected_sha256: str,
    session_id: str,
    user_id: str,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, bytes]] | None:
    todo = _current_todo_payload(state)
    if (
        not isinstance(todo, Mapping)
        or _sequence_candidate_phase_role(todo) != "candidate_set_control"
        or re.fullmatch(r"[0-9a-f]{64}", expected_sha256 or "") is None
    ):
        return None
    context = todo.get("context")
    context = context if isinstance(context, Mapping) else {}
    if (
        str(context.get("candidate_set_review_reference_sha256") or "")
        .strip()
        .lower()
        != expected_sha256
    ):
        return None
    private_raw = context.get("candidate_set_private_review")
    if not isinstance(private_raw, Mapping):
        return None
    private_review = copy.deepcopy(dict(private_raw))
    materialized, materialize_error = _materialize_declared_selection_interaction(
        private_review,
        allowed_skills=_todo_assigned_skills(todo) or None,
    )
    if materialized is None or materialize_error:
        return None
    target_error = _sequence_candidate_review_target_error(state, materialized)
    if target_error is not None:
        return None
    artifact_bytes = await _read_candidate_set_artifact_bytes(
        todo=todo,
        session_id=session_id,
        user_id=user_id,
    )
    if artifact_bytes is None:
        return None
    public_review = _public_candidate_set_review_input(
        materialized,
        lang=normalize_language(state.get("response_language")),
    )
    if public_review is None:
        return None
    return materialized, public_review, artifact_bytes


def _candidate_set_review_evidence_bypass(
    todo: Any,
    review_input: Any,
) -> dict[str, Any] | None:
    if (
        not isinstance(todo, Mapping)
        or _sequence_candidate_phase_role(todo) != "candidate_set_control"
        or not isinstance(review_input, Mapping)
    ):
        return None
    validated, error = _validated_declared_skill_selection_card(
        review_input,
        allowed_skills=_todo_assigned_skills(todo) or None,
    )
    if validated is None or error:
        return None
    return {
        "ok": True,
        "applicable": False,
        "missing_evidence": [],
        "snapshot": {
            "evidence_scope_todo_ids": [str(todo.get("id") or "")],
            "successful_tools": [],
            "artifact_signals": [],
            "verifiable_artifacts": [],
            "review_artifact_refs": [],
            "unbound_review_artifact_refs": [],
            "validator_pass": True,
            "latest_validator_status": "control_selection",
            "expected_outputs": [],
        },
    }


def _close_sequence_candidate_control(
    state: AgentState,
    *,
    receipt: Mapping[str, Any],
) -> dict[str, Any]:
    current_todo = _current_todo_payload(state)
    if not isinstance(current_todo, Mapping):
        raise RuntimeError("missing_sequence_candidate_control_todo")
    existing = valid_persisted_sequence_candidate_set_receipt(current_todo)
    if existing is not None and existing != dict(receipt):
        raise RuntimeError("conflicting_sequence_candidate_set_receipt")
    authoritative = existing or copy.deepcopy(dict(receipt))
    selected_count = len(
        authoritative.get("selected_target_identity_set") or []
    )
    patch = mark_todo_done_and_close_phase(
        state,
        todo_id=state.get("current_todo"),
        result=f"Recorded {selected_count} public sequence candidate(s).",
        validation_status="pass",
        validation_summary="byte-bound sequence candidate set recorded",
        selection_receipt=authoritative,
    )
    for todo in patch.get("todos") or []:
        if str(todo.get("id") or "") != str(state.get("current_todo") or ""):
            continue
        context = (
            dict(todo.get("context"))
            if isinstance(todo.get("context"), Mapping)
            else {}
        )
        context["sequence_candidate_set_receipt"] = copy.deepcopy(authoritative)
        context["selection_receipt"] = copy.deepcopy(authoritative)
        todo["context"] = context
        break
    return patch


async def _consume_initial_sequence_candidate_discovery(
    state: AgentState,
    *,
    run_item: Mapping[str, Any],
    session_id: str,
    user_id: str,
) -> tuple[bool, dict[str, Any]]:
    todo = _current_todo_payload(state)
    if (
        not isinstance(todo, Mapping)
        or _sequence_candidate_phase_role(todo) != "initial_discovery"
        or str(run_item.get("name") or "") != "run_command"
        or _canonical_identity_resolver_tokens(run_item.get("input")) is None
    ):
        return False, {}
    producer_result = _find_status_payload(run_item.get("output"))
    review = (
        producer_result.get("review")
        if isinstance(producer_result, Mapping)
        else None
    )
    if (
        not isinstance(producer_result, Mapping)
        or producer_result.get("status") != "requires_review"
        or not isinstance(review, Mapping)
        or review.get("resolution_mode") != "discovery_candidates"
    ):
        return False, {}
    try:
        binding = sequence_candidate_set_artifact_binding(
            producer_result,
            workflow_run_id=_sequence_candidate_workflow_run_id(todo),
            workflow_instance_id=str(
                todo.get("workflow_instance_id")
                or (
                    todo.get("context")
                    if isinstance(todo.get("context"), Mapping)
                    else {}
                ).get("workflow_instance_id")
                or ""
            ).strip(),
        )
        if binding is None:
            raise ValueError("invalid_sequence_candidate_discovery_binding")
        manager = await sandbox_manager.get_or_create_manager(session_id, user_id)
        source_bytes: dict[str, bytes] = {}
        for artifact in (binding["candidates"], binding["review_payload"]):
            path = str(artifact["path"])
            source_bytes[path] = await asyncio.to_thread(
                manager.read_file_bytes,
                path,
                10_000_000,
            )
        record = validated_sequence_candidate_discovery(
            todo=todo,
            producer_result=producer_result,
            artifact_bytes=source_bytes,
        )
        if record is None:
            raise ValueError("invalid_sequence_candidate_discovery_artifacts")
        closed = mark_todo_done_and_close_phase(
            state,
            todo_id=state.get("current_todo"),
            result=(
                "Validated public sequence candidate discovery for "
                + str(record.get("requested_target") or "target")
            ),
            validation_status="pass",
            validation_summary="runtime artifact bytes validated",
        )
        for closed_todo in closed.get("todos") or []:
            if str(closed_todo.get("id") or "") != str(
                state.get("current_todo") or ""
            ):
                continue
            context = (
                dict(closed_todo.get("context"))
                if isinstance(closed_todo.get("context"), Mapping)
                else {}
            )
            context["sequence_candidate_discovery"] = copy.deepcopy(record)
            closed_todo["context"] = context
            break
        effective_state: AgentState = {**dict(state), **closed}
        run_id = _sequence_candidate_workflow_run_id(todo)
        discoveries = [
            candidate
            for candidate in closed.get("todos") or []
            if _sequence_candidate_workflow_run_id(candidate) == run_id
            and _sequence_candidate_phase_role(candidate) == "initial_discovery"
        ]
        records: list[dict[str, Any]] = []
        for discovery in discoveries:
            context = (
                discovery.get("context")
                if isinstance(discovery.get("context"), Mapping)
                else {}
            )
            discovery_record = context.get("sequence_candidate_discovery")
            if (
                str(discovery.get("status") or "") != "done"
                or not isinstance(discovery_record, Mapping)
            ):
                return True, closed
            records.append(copy.deepcopy(dict(discovery_record)))
        cohort_digest = hashlib.sha256(
            _json.dumps(
                {
                    "workflow_run_id": run_id,
                    "source_todo_ids": [record["source_todo_id"] for record in records],
                    "record_sha256s": [record["record_sha256"] for record in records],
                },
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        aggregate = build_sequence_candidate_cohort_artifacts(
            discovery_records=records,
            workflow_run_id=run_id,
            workflow_instance_id=f"gene-assembly:{run_id}:candidate-set",
            candidates_path=(
                "/home/user/bucket/phase01_candidate_set_"
                f"{cohort_digest[:16]}_candidates.json"
            ),
            review_path=(
                "/home/user/bucket/phase01_candidate_set_"
                f"{cohort_digest[:16]}_review.json"
            ),
        )
        if aggregate is None:
            raise ValueError("invalid_sequence_candidate_cohort")
        for path, content in aggregate["artifact_bytes"].items():
            await asyncio.to_thread(
                manager.write_file_bytes,
                path,
                content,
                10_000_000,
            )
            persisted = await asyncio.to_thread(
                manager.read_file_bytes,
                path,
                10_000_000,
            )
            if persisted != content:
                raise OSError("sequence_candidate_cohort_write_mismatch")
        control_patch = materialize_sequence_candidate_control_todo(
            effective_state,
            aggregate=aggregate,
        )
        return True, control_patch
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        logger.warning(
            "[tools_node] Phase 01 candidate discovery failed closed "
            f"todo={state.get('current_todo')} code={exc}"
        )
        return True, mark_todo_failed_and_close_phase(
            state,
            todo_id=state.get("current_todo"),
            result={
                "status": "error",
                "error_type": "sequence_candidate_discovery_evidence_invalid",
            },
            validation_summary="sequence_candidate_discovery_evidence_invalid",
        )


async def tools_node(state: AgentState, config: RunnableConfig) -> dict:
    """Execute tool calls still pending in the final step.

    This node owns tool side effects, result trimming, and the special interrupt
    behavior for expert review.
    """
    await raise_if_run_cancelled(config)
    _run_language.set(normalize_language(state.get("response_language")))
    steps: List[Step] = state["steps"]
    if not steps:
        return {}

    last_step = steps[-1]
    current_todo_payload = _current_todo_payload(state)
    from agent_worker.document_request_guard import document_guard_required, exposed_legacy_outputs, require_protected_reader
    pending = [r for r in last_step.get("tool_runs") or [] if r.get("status")=="running"]
    for run in pending:
        name,args=run.get("name"),run.get("input") or {}
        if await document_guard_required(state,config,tool_name=name,tool_input=args):
            if exposed_legacy_outputs(state):
                raise RuntimeError("Unsafe legacy document comparison observations cannot be replayed")
            require_protected_reader(state,config,name,args)

    # A tool-produced requires_input/requires_review gate is checkpointed on
    # the previous graph step.  Resume this interrupt before inspecting or
    # executing any tool runs, so replay cannot repeat their side effects.
    pending_tool_review = last_step.get("_pending_tool_review")
    pending_vector_review_reference = _vector_review_reference_digest(
        pending_tool_review
    )
    if pending_vector_review_reference is not None:
        hydrated_vector_review = (
            _trusted_vector_frame_review_payload(
                state,
                pending_vector_review_reference,
            )
            if pending_vector_review_reference
            else None
        )
        if hydrated_vector_review is None:
            last_step.pop("_pending_tool_review", None)
            error_type = (
                "invalid_trusted_vector_review_reference"
                if not pending_vector_review_reference
                else "unresolvable_trusted_vector_review_reference"
            )
            payload = _invalid_trusted_vector_review_reference_payload(error_type)
            failure_patch = _close_trusted_vector_review_reference_failure(
                state,
                error_type=error_type,
                payload=payload,
            )
            last_step["status"] = "error"
            last_step["result_summary"] = error_type
            logger.warning(
                "[tools_node] closed Todo for unresolvable checkpointed vector "
                f"review reference before interrupt (todo={state.get('current_todo')}, "
                f"code={error_type})"
            )
            return {
                "messages": [
                    HumanMessage(content=_json.dumps(payload, ensure_ascii=False))
                ],
                "steps": steps,
                **failure_patch,
            }
        # A legacy/checkpointed generic tool-level interrupt bypasses the
        # vector contract, optimization, runtime-evidence, and Todo-closure
        # gates owned by the explicit request_expert_review branch. Remove the
        # marker and return the same opaque reference to the executor instead
        # of directly interrupting with the hydrated card.
        last_step.pop("_pending_tool_review", None)
        last_step["status"] = "done"
        last_step["result_summary"] = (
            "Canonical vector review is ready for the gated expert-review "
            "boundary."
        )
        logger.info(
            "[tools_node] converted checkpointed opaque vector review into "
            f"an explicit gated review handoff (todo={state.get('current_todo')})"
        )
        return {
            "messages": [
                HumanMessage(
                    content=_json.dumps(
                        {
                            "status": "success",
                            "summary": hydrated_vector_review.get("summary"),
                            "next_review": {
                                "tool": "request_expert_review",
                                "review_type": "vector_frame_review",
                                "data": {
                                    _TRUSTED_VECTOR_REVIEW_REF_KEY: (
                                        pending_vector_review_reference
                                    )
                                },
                                "instruction": (
                                    "Call request_expert_review with this exact "
                                    "opaque data object. Do not reconstruct the "
                                    "review. The explicit review path will "
                                    "restore it and enforce all approval gates."
                                ),
                            },
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                )
            ],
            "steps": steps,
            "dbtl_memory": state.get("dbtl_memory"),
        }
    if isinstance(pending_tool_review, dict) and pending_tool_review.get(
        "_internal_repair_required"
    ) is True:
        last_step.pop("_pending_tool_review", None)
        last_step["status"] = "done"
        payload = _skill_interaction_internal_repair_payload(
            pending_tool_review
        )
        last_step["result_summary"] = str(payload["error_type"])
        return {
            "messages": [
                HumanMessage(content=_json.dumps(payload, ensure_ascii=False))
            ],
            "steps": steps,
            "dbtl_memory": state.get("dbtl_memory"),
        }
    canonical_pending_vector_input = _canonicalize_legacy_vector_input_review(
        pending_tool_review,
        current_todo_payload,
        state=state,
    )
    if canonical_pending_vector_input is not None:
        pending_tool_review = canonical_pending_vector_input
        last_step["_pending_tool_review"] = canonical_pending_vector_input
        logger.info(
            "[tools_node] upgraded checkpointed legacy vector input to the "
            "canonical typed boundary before consuming its resume value"
        )
    if isinstance(pending_tool_review, dict) and pending_tool_review.get(
        "_internal_repair_required"
    ) is True:
        last_step.pop("_pending_tool_review", None)
        last_step["status"] = "done"
        payload = _skill_interaction_internal_repair_payload(
            pending_tool_review
        )
        last_step["result_summary"] = str(payload["error_type"])
        return {
            "messages": [
                HumanMessage(content=_json.dumps(payload, ensure_ascii=False))
            ],
            "steps": steps,
            "dbtl_memory": state.get("dbtl_memory"),
        }
    agent_owned_vector_recovery = (
        _agent_owned_autonomous_vector_recovery_payload(
            pending_tool_review,
            current_todo_payload,
        )
    )
    if agent_owned_vector_recovery is not None:
        # ``interrupt()`` is reserved for facts or tradeoffs the user owns.
        # This marker describes missing intermediate artifacts in the assigned
        # no-upload skill chain, so clear the checkpoint and return control to
        # the executor without consuming a user response.
        last_step.pop("_pending_tool_review", None)
        last_step["status"] = "done"
        last_step["result_summary"] = (
            "Returned an agent-owned autonomous vector recovery to the executor."
        )
        logger.info(
            "[tools_node] cleared agent-owned autonomous vector review marker "
            f"without interrupt (todo={state.get('current_todo')})"
        )
        return {
            "messages": [
                HumanMessage(
                    content=_json.dumps(
                        agent_owned_vector_recovery,
                        ensure_ascii=False,
                    )
                )
            ],
            "steps": steps,
            "dbtl_memory": state.get("dbtl_memory"),
        }
    if (
        isinstance(pending_tool_review, dict)
        and _sequence_candidate_phase_role(current_todo_payload)
        == "candidate_set_control"
    ):
        from langgraph.types import interrupt

        pending_context = (
            current_todo_payload.get("context")
            if isinstance(current_todo_payload, Mapping)
            and isinstance(current_todo_payload.get("context"), Mapping)
            else {}
        )
        expected_reference = str(
            pending_context.get("candidate_set_review_reference_sha256") or ""
        ).strip().lower()
        pending_config = config.get("configurable", {})
        pending_session_id = pending_config.get("session_id") or pending_config.get(
            "thread_id", "default"
        )
        pending_user_id = pending_config.get("user_id", "")
        candidate_runtime = await _trusted_candidate_set_review_runtime(
            state,
            expected_sha256=expected_reference,
            session_id=str(pending_session_id),
            user_id=str(pending_user_id),
        )
        if candidate_runtime is None:
            last_step.pop("_pending_tool_review", None)
            last_step["status"] = "error"
            last_step["result_summary"] = (
                "Checkpointed candidate-set review failed byte validation."
            )
            failure_patch = mark_todo_failed_and_close_phase(
                state,
                todo_id=state.get("current_todo"),
                result={
                    "status": "error",
                    "error_type": "invalid_sequence_candidate_set_reference",
                },
                validation_summary="invalid_sequence_candidate_set_reference",
            )
            return {
                "messages": [
                    HumanMessage(
                        content=_json.dumps(
                            {
                                "status": "invalid_sequence_candidate_set_reference",
                                "retryable": False,
                            },
                            ensure_ascii=False,
                        )
                    )
                ],
                "steps": steps,
                "dbtl_memory": state.get("dbtl_memory"),
                **failure_patch,
            }
        private_review, public_review, artifact_bytes = candidate_runtime
        review_response = interrupt(public_review)
        last_step.pop("_pending_tool_review", None)
        validated_selection, response_error = (
            _validated_declared_skill_selection_response(
                review_response,
                private_review,
                allowed_skills=(
                    _todo_assigned_skills(current_todo_payload) or None
                ),
            )
        )
        executor_visible_response = (
            _skill_selection_recorded_payload(
                review_response,
                validated_selection,
            )
            if validated_selection is not None
            else _invalid_skill_selection_payload(
                review_response,
                private_review,
                response_error,
            )
        )
        review_tool_call_id = "tool-level-candidate-set-selection"
        _record_dbtl_tool_attempt(
            state,
            {
                "id": review_tool_call_id,
                "name": "tool_level_skill_selection_review",
                "input": private_review,
                "output": _json.dumps(
                    executor_visible_response,
                    ensure_ascii=False,
                ),
                "status": "done",
                "error": None,
                "human_review_consumed": True,
            },
        )
        candidate_receipt = (
            build_sequence_candidate_set_receipt(
                todo=current_todo_payload,
                review_input=private_review,
                review_response=review_response,
                validated_selection=validated_selection,
                review_tool_call_id=review_tool_call_id,
                artifact_bytes=artifact_bytes,
            )
            if validated_selection is not None
            else None
        )
        candidate_patch: dict[str, Any] = {}
        if candidate_receipt is not None:
            candidate_patch = _close_sequence_candidate_control(
                state,
                receipt=candidate_receipt,
            )
            last_step["result_summary"] = (
                "Recorded the byte-bound public sequence candidate set."
            )
        else:
            last_step["status"] = "done"
            last_step["result_summary"] = (
                "Candidate-set selection was rejected by the typed receipt gate."
            )
        return {
            "messages": [
                _blocking_tool_review_message(
                    public_review,
                    executor_visible_response,
                )
            ],
            "steps": steps,
            "dbtl_memory": state.get("dbtl_memory"),
            **candidate_patch,
        }
    pending_selection_contract_error = _skill_selection_review_contract_error(
        pending_tool_review,
        allowed_skills=_todo_assigned_skills(current_todo_payload) or None,
    )
    pending_target_error = _sequence_candidate_review_target_error(
        state,
        pending_tool_review,
    )
    if pending_target_error is not None:
        pending_selection_contract_error = (
            pending_target_error.code,
            str(pending_target_error),
        )
    if isinstance(pending_tool_review, dict) and pending_selection_contract_error:
        # Never expose a stale or reconstructed selectable table that cannot
        # mint a receipt under its exact Skill-owned contract.
        last_step.pop("_pending_tool_review", None)
        last_step["status"] = "done"
        payload = _malformed_skill_selection_review_payload(
            pending_selection_contract_error
        )
        last_step["result_summary"] = payload["error"]
        logger.warning(
            "[tools_node] discarded malformed checkpointed Skill selection "
            f"review before interrupt (todo={state.get('current_todo')}, "
            f"code={payload['error_code']})"
        )
        return {
            "messages": [
                HumanMessage(content=_json.dumps(payload, ensure_ascii=False))
            ],
            "steps": steps,
            "dbtl_memory": state.get("dbtl_memory"),
        }
    invalid_pending_vector_input = _invalid_vector_input_review_contract_payload(
        pending_tool_review,
        current_todo_payload,
    )
    if invalid_pending_vector_input is not None:
        last_step.pop("_pending_tool_review", None)
        last_step["status"] = "done"
        last_step["result_summary"] = str(
            invalid_pending_vector_input.get("error_type") or "invalid vector input"
        )
        logger.warning(
            "[tools_node] discarded malformed checkpointed vector-input review "
            f"before interrupt (todo={state.get('current_todo')})"
        )
        return {
            "messages": [
                HumanMessage(
                    content=_json.dumps(
                        invalid_pending_vector_input,
                        ensure_ascii=False,
                    )
                )
            ],
            "steps": steps,
            "dbtl_memory": state.get("dbtl_memory"),
        }
    if isinstance(pending_tool_review, dict):
        from langgraph.types import interrupt

        pending_panel_bytes = None
        if sequence_panel_control_todo_is_valid(current_todo_payload):
            pending_config = config.get("configurable", {})
            pending_panel_bytes = await _read_sequence_panel_artifact_bytes(
                todo=current_todo_payload,
                review_input=pending_tool_review,
                session_id=str(pending_config.get("session_id") or pending_config.get("thread_id", "default")),
                user_id=str(pending_config.get("user_id", "")),
            )
            if pending_panel_bytes is None:
                last_step.pop("_pending_tool_review", None)
                last_step["status"] = "error"
                last_step["result_summary"] = "sequence_panel_artifact_evidence_invalid"
                return {
                    "steps": steps,
                    **_sequence_panel_artifact_failure(state),
                }

        logger.info(
            "[tools_node] resuming checkpointed tool-level review "
            f"(todo={state.get('current_todo')}, "
            f"review_type={pending_tool_review.get('review_type')})"
        )
        pending_vector_input_boundary = _is_canonical_vector_input_boundary(
            pending_tool_review,
            current_todo_payload,
        )
        if pending_vector_input_boundary:
            review_response = _interrupt_vector_input_until_valid(
                interrupt,
                pending_tool_review,
                owner_skills=(
                    _todo_assigned_skills(current_todo_payload) or None
                ),
            )
        else:
            review_response = interrupt(pending_tool_review)
        last_step.pop("_pending_tool_review", None)
        executor_visible_response = (
            _vector_input_executor_visible_response(
                review_response,
                pending_tool_review,
            )
            if pending_vector_input_boundary
            else review_response
        )
        vector_upload_route_patch = (
            _persist_verified_vector_upload_route(
                state,
                review_response,
                pending_tool_review,
            )
            if pending_vector_input_boundary
            else {}
        )
        if pending_vector_input_boundary:
            from agent_worker.explicit_vector_progression import record_private_vector_response
            record_private_vector_response(last_step, current_todo_payload, pending_tool_review, review_response)
        pending_selection_card, _pending_selection_error = (
            _validated_declared_skill_selection_card(
                pending_tool_review,
                allowed_skills=(
                    _todo_assigned_skills(current_todo_payload) or None
                ),
            )
        )
        if pending_selection_card is not None:
            validated_selection, response_error = (
                _validated_declared_skill_selection_response(
                    review_response,
                    pending_tool_review,
                    allowed_skills=(
                        _todo_assigned_skills(current_todo_payload) or None
                    ),
                )
            )
            executor_visible_response = (
                _skill_selection_recorded_payload(
                    review_response,
                    validated_selection,
                )
                if validated_selection is not None
                else _invalid_skill_selection_payload(
                    review_response,
                    pending_tool_review,
                    response_error,
                )
            )
            _record_dbtl_tool_attempt(
                state,
                {
                    "id": "tool-level-skill-selection",
                    "name": "tool_level_skill_selection_review",
                    "input": pending_tool_review,
                    "output": _json.dumps(
                        executor_visible_response,
                        ensure_ascii=False,
                    ),
                    "status": "done",
                    "error": None,
                    "human_review_consumed": True,
                },
            )
        all_step_runs = last_step.get("tool_runs") or []
        last_step["status"] = (
            "error"
            if any(run.get("status") == "error" for run in all_step_runs)
            else "done"
        )
        panel_receipt = build_sequence_panel_selection_receipt(
            todo=current_todo_payload,
            review_input=pending_tool_review,
            review_response=review_response,
            validated_selection=(
                validated_selection
                if pending_selection_card is not None
                else None
            ),
            review_tool_call_id="tool-level-skill-selection",
            artifact_bytes=pending_panel_bytes,
        )
        panel_patch: dict[str, Any] = {}
        if panel_receipt is not None:
            selected_count = len(panel_receipt["selected_candidates"])
            last_step["result_summary"] = (
                f"Recorded {selected_count} sequence panel target(s)."
            )
            panel_patch = mark_todo_done_and_close_phase(
                state,
                todo_id=state.get("current_todo"),
                result=last_step["result_summary"],
                validation_status="pass",
                validation_summary="contract-bound sequence panel selection recorded",
                selection_receipt=panel_receipt,
            )
            logger.info(
                "[tools_node] resumed exact sequence-panel selection → "
                f"closed control Todo {state.get('current_todo')}"
            )
        return {
            "messages": [
                _blocking_tool_review_message(
                    pending_tool_review,
                    executor_visible_response,
                )
            ],
            "steps": steps,
            "dbtl_memory": state.get("dbtl_memory"),
            **vector_upload_route_patch,
            **panel_patch,
        }

    all_runs = last_step.get("tool_runs") or []

    pending_runs = [r for r in all_runs if r["status"] == "running"]
    if not pending_runs:
        return {}

    # The DBTL budget is an execution boundary, not merely prompt guidance.
    # Once exhausted, one final expert-review call may still present the best
    # validated artifact. Any further generation, inspection, or validation
    # call would otherwise create an unbounded executor loop.
    current_todo_id = str(state.get("current_todo") or "")
    iteration_policy = get_todo_iteration_state(
        state.get("dbtl_memory"),
        current_todo_id,
    )
    if (
        current_todo_id
        and int(iteration_policy.get("remaining_iterations") or 0) <= 0
        and any(
            str(run_item.get("name") or "") != "request_expert_review"
            for run_item in pending_runs
        )
    ):
        exhausted_memory = ensure_dbtl_memory(state)
        mark_todo_stopped(
            exhausted_memory,
            current_todo_id,
            "iteration_budget_exhausted",
        )
        failure = {
            "status": "error",
            "error_type": "iteration_budget_exhausted",
            "retryable": False,
            "todo_id": current_todo_id,
            "attempt_count": iteration_policy.get("attempt_count"),
            "max_iterations": iteration_policy.get("max_iterations"),
            "message": (
                "The iteration budget for this stage is exhausted. No further "
                "generation or validation tools will be executed."
            ),
        }
        failure_output = _json.dumps(failure, ensure_ascii=False)
        failure_messages: list[ToolMessage] = []
        for run_item in pending_runs:
            run_item["output"] = failure_output
            run_item["status"] = "error"
            run_item["error"] = "iteration_budget_exhausted"
            _record_dbtl_tool_attempt(state, run_item)
            failure_messages.append(
                ToolMessage(
                    content=failure_output,
                    tool_call_id=_tool_call_id(run_item),
                    status="error",
                )
            )
        last_step["status"] = "error"
        last_step["result_summary"] = failure["message"]
        phase_patch = mark_todo_failed_and_close_phase(
            state,
            todo_id=current_todo_id,
            result=failure,
            validation_summary="iteration_budget_exhausted",
        )
        logger.error(
            "[tools_node] stopped exhausted DBTL tool loop "
            f"(todo={current_todo_id}, attempts={iteration_policy.get('attempt_count')})"
        )
        return {
            "messages": failure_messages,
            "steps": steps,
            "dbtl_memory": exhausted_memory,
            **phase_patch,
        }

    configurable = config.get("configurable", {})
    session_id = configurable.get("session_id") or configurable.get(
        "thread_id", "default"
    )
    user_id = configurable.get("user_id", "")
    run_id = configurable.get("run_id", "")
    # Re-apply the shared Todo allowlist at the execution boundary.  A run may
    # resume from a checkpoint created by an older deployment, bypassing the
    # todo_agent generation-time check.  Reject the entire pending batch before
    # dependency, biosafety, sandbox, or tool side effects if any call is no
    # longer allowed for the active Todo.
    if current_todo_payload is not None:
        allowed_tools = allowed_tool_names_for_todo(current_todo_payload)
        disallowed_tools = sorted(
            {
                str(run_item.get("name") or "")
                for run_item in pending_runs
                if allowed_tools is not None
                and str(run_item.get("name") or "") not in allowed_tools
            }
        )
        if disallowed_tools:
            reason = (
                "Tool call blocked by the active Todo policy before execution: "
                + ", ".join(disallowed_tools)
            )
            failure_messages = []
            for run_item in pending_runs:
                failure_messages.append(_skip_tool_run(run_item, reason))
                run_item["error"] = "tool_not_allowed_for_todo"
                _record_dbtl_tool_attempt(state, run_item)
            last_step["status"] = "error"
            last_step["result_summary"] = "\n".join(
                _summarize_tool_run(run_item) for run_item in all_runs
            )
            logger.warning(
                "[tools_node] blocked checkpointed disallowed tool batch "
                f"before execution (todo={state.get('current_todo')}, "
                f"tools={disallowed_tools})"
            )
            return {
                "messages": failure_messages,
                "steps": steps,
                "dbtl_memory": state.get("dbtl_memory"),
            }

    # Dependency declarations are a batch contract. Validate the complete
    # same-step topology before biosafety interrupts or ordinary tool calls so
    # a malformed later reference cannot leave earlier side effects behind.
    dependency_topology_error = _tool_dependency_topology_error(all_runs)
    if dependency_topology_error:
        failure_messages = []
        for run_item in pending_runs:
            failure_messages.append(
                _skip_tool_run(run_item, dependency_topology_error)
            )
            _record_dbtl_tool_attempt(state, run_item)
        last_step["status"] = "error"
        last_step["result_summary"] = "\n".join(
            _summarize_tool_run(run_item) for run_item in all_runs
        )
        logger.error(
            "[tools_node] invalid dependency topology rejected before "
            f"execution: {dependency_topology_error}"
        )
        return {
            "messages": failure_messages,
            "steps": steps,
            "dbtl_memory": state.get("dbtl_memory"),
        }
    tool_run_indexes = {id(run_item): index for index, run_item in enumerate(all_runs)}

    # One graph step has one final human decision boundary.  More than one
    # request_expert_review is ambiguous (the old code completed only the first
    # while silently leaving the others running), and a review followed by a
    # normal tool cannot preserve the assistant ToolCall -> ToolMessage order
    # across the checkpoint.  Fail the whole pending batch before any ordinary
    # tool can produce a side effect.
    review_run_indexes = [
        index
        for index, run in enumerate(all_runs)
        if run.get("name") == "request_expert_review"
    ]
    invalid_review_batch = len(review_run_indexes) > 1 or (
        len(review_run_indexes) == 1
        and review_run_indexes[0] != len(all_runs) - 1
    )
    if invalid_review_batch:
        reason = (
            "A tool step must contain at most one request_expert_review call, "
            "and that review call must be the final ToolCall."
        )
        failure_messages = []
        for run_item in pending_runs:
            failure_messages.append(_skip_tool_run(run_item, reason))
            _record_dbtl_tool_attempt(state, run_item)
        last_step["status"] = "error"
        last_step["result_summary"] = "\n".join(
            _summarize_tool_run(run_item) for run_item in all_runs
        )
        logger.error(
            "[tools_node] invalid expert-review ordering rejected before execution "
            f"(todo={state.get('current_todo')})"
        )
        return {
            "messages": failure_messages,
            "steps": steps,
            "dbtl_memory": state.get("dbtl_memory"),
        }

    logger.info(
        f"Conducting {len(pending_runs)} ordered tool runs... "
        f"(session_id={session_id}, user_id={user_id})"
    )

    current_context = (
        current_todo_payload.get("context")
        if isinstance(current_todo_payload, dict)
        and isinstance(current_todo_payload.get("context"), dict)
        else {}
    )
    biosafety_runtime_state: dict[str, Any] | None = (
        state.get("biosafety") or current_context.get("biosafety")
    )
    # C4: run_one_tool populates the node-level patch produced by circuit-breaker
    # escalation, and tools_node merges it into graph state on return.
    breaker_patch: Dict[str, Any] = {}

    def _biosafety_patch() -> dict:
        # The tools node consumes the router's semantic verdict but never
        # derives or upgrades risk from tool-input strings.
        return {}

    async def run_one_tool(run_item: Dict[str, Any]) -> Any:
        tool_name = run_item["name"]
        tool_input = run_item.get("input") or {}

        # Checkpointed runs can bypass ``todo_agent`` (for example after a
        # resume on a newer deployment).  Canonicalize a narrowly recognized
        # Skill-relative script path at the execution boundary, before the
        # circuit-breaker fingerprint, policy guards, persistence, or sandbox
        # invocation see it.  This prevents a model-authored
        # ``skills/<skill>/scripts/...`` path from being recorded or executed
        # as a relative command while preserving fail-closed handling for any
        # non-contract path.
        if tool_name == "run_command" and isinstance(tool_input, Mapping):
            normalized_input = _normalize_canonical_relative_entrypoint(
                tool_input,
                state,
            )
            if normalized_input is not None:
                run_item["input"] = normalized_input
                tool_input = normalized_input

        # C4 circuit breaker: stop a (todo, tool) pair after consecutive failures
        # reach the threshold. The first trigger returns retryable=false; that block
        # attempt is recorded as an error, so another LLM attempt exceeds the
        # threshold and escalates the Todo to failed.
        if tool_name not in _CIRCUIT_BREAKER_EXEMPT_TOOLS:
            todo_for_breaker = _current_todo(state)
            breaker_todo_id = str(
                (todo_for_breaker or {}).get("id") or state.get("current_todo") or ""
            )
            if breaker_todo_id:
                failures, last_err = _circuit_breaker_tail(
                    state,
                    breaker_todo_id,
                    tool_name,
                    tool_input,
                )
                breaker_action = _circuit_breaker_action(failures)
                if breaker_action != "none":
                    if breaker_action == "escalate":
                        escalation = {
                            "status": "error",
                            "tool": tool_name,
                            "circuit_breaker": True,
                            "retryable": False,
                            "error": (
                                f"Circuit breaker escalation: {tool_name} failed {failures} consecutive "
                                f"times and was invoked again after a stop directive. This todo is marked "
                                f"failed and its phase closed; control returns to the Planner."
                            ),
                            "last_error": last_err,
                        }
                        run_item["output"] = _json.dumps(escalation, ensure_ascii=False)
                        run_item["status"] = "error"
                        logger.error(
                            f"[tools] circuit breaker escalation: todo={breaker_todo_id} "
                            f"tool={tool_name} failures={failures} → todo marked failed"
                        )
                        breaker_patch.update(
                            mark_todo_failed_and_close_phase(
                                state,
                                todo_id=breaker_todo_id,
                                result=escalation["error"],
                                validation_summary="tool_circuit_breaker",
                            )
                        )
                        return run_item["output"]
                    first_block = {
                        "status": "error",
                        "tool": tool_name,
                        "circuit_breaker": True,
                        "retryable": False,
                        "error": (
                            f"Circuit breaker: {tool_name} has failed {failures} consecutive times "
                            f"in this todo; identical retries have no value, execution stopped."
                        ),
                        "last_error": last_err,
                        "hint": (
                            "Do NOT retry the same tool with the same arguments; switch tools/sources, "
                            "fix the input differently, or call request_expert_review."
                        ),
                    }
                    logger.warning(
                        f"[tools] circuit breaker tripped: todo={breaker_todo_id} "
                        f"tool={tool_name} consecutive_failures={failures}"
                    )
                    return _json.dumps(first_block, ensure_ascii=False)

        try:
            await raise_if_run_cancelled(config)
            vector_action_violation = _vector_control_action_command_violation(
                tool_name=tool_name,
                tool_input=tool_input,
                todo=current_todo_payload,
            )
            if vector_action_violation is not None:
                logger.warning(
                    "Blocked vector control action used as a scientific value "
                    f"before tool execution (current_todo={state.get('current_todo')})"
                )
                return vector_action_violation
            vector_resolver_authority_violation = (
                _vector_sequence_resolver_authority_violation(
                    tool_name=tool_name,
                    tool_input=tool_input,
                    todo=current_todo_payload,
                )
            )
            if vector_resolver_authority_violation is not None:
                logger.warning(
                    "Blocked an explicit-vector resolver command that was not "
                    "bound to the verified upload topology authority "
                    f"(current_todo={state.get('current_todo')})"
                )
                return vector_resolver_authority_violation
            state_biosafety = biosafety_runtime_state
            biosafety_block = biosafety_tool_call_block_reason(
                tool_name=tool_name,
                tool_input=tool_input,
                state_biosafety=state_biosafety,
                current_todo=current_todo_payload,
            )
            if biosafety_block is not None:
                logger.warning(
                    f"Blocked tool {tool_name} by biosafety policy "
                    f"(current_todo={state.get('current_todo')})"
                )
                return biosafety_structured_block_output(
                    biosafety_block,
                    tool_name=tool_name,
                )
            resolver_selection_error = _resolver_selection_violation(
                tool_name=tool_name,
                tool_input=tool_input,
                state=state,
            )
            if resolver_selection_error is not None:
                logger.warning(
                    "Blocked identity resolver selection without a trusted "
                    f"sequence review (current_todo={state.get('current_todo')})"
                )
                return resolver_selection_error
            script_first_error = _script_first_violation(
                tool_name=tool_name,
                tool_input=tool_input,
                state=state,
            )
            if script_first_error is not None:
                logger.warning(
                    f"Blocked tool {tool_name} for script-first todo "
                    f"(current_todo={state.get('current_todo')})"
                )
                return script_first_error
            fallback_resolver_sha_error = (
                await _phase01_fallback_resolver_sha_violation(
                    tool_name=tool_name,
                    tool_input=tool_input,
                    state=state,
                    session_id=session_id,
                    user_id=user_id,
                )
            )
            if fallback_resolver_sha_error is not None:
                logger.warning(
                    "Blocked Phase 01 fallback resolver input after byte-SHA "
                    f"revalidation (current_todo={state.get('current_todo')})"
                )
                return fallback_resolver_sha_error
            strict_input_sha_error = await _strict_stage_run_command_sha_violation(
                tool_name=tool_name,
                tool_input=tool_input,
                state=state,
                session_id=session_id,
                user_id=user_id,
            )
            if strict_input_sha_error is not None:
                logger.warning(
                    f"Blocked tool {tool_name} for strict stage input hash mismatch "
                    f"(current_todo={state.get('current_todo')})"
                )
                return strict_input_sha_error
            if tool_name in stateful_tool_names:
                evidence_context = (
                    {"execution_state": state}
                    if tool_name in {"inspect_uploaded_inputs", "read_uploaded_input_facts"}
                    else {}
                )
                observation = await _invoke_stateful_tool(
                    tool_name, tool_input, session_id, user_id, run_id, **evidence_context
                )
            else:
                tool = stateless_tools_by_name.get(tool_name)
                if tool is None:
                    raise RuntimeError(f"Stateless tool '{tool_name}' not found.")
                observation = await asyncio.to_thread(tool.invoke, tool_input)
            if tool_name == "run_code" and isinstance(current_todo_payload, Mapping):
                fallback_contract = load_agent_code_fallback_contract()
                if (
                    isinstance(fallback_contract, Mapping)
                    and agent_code_fallback_is_active(
                        current_todo_payload,
                        fallback_contract,
                    )
                ):
                    todo_id = str(
                        current_todo_payload.get("id")
                        or state.get("current_todo")
                        or ""
                    )
                    expected_attempt = fallback_attempt_count(
                        state.get("steps") or [],
                        todo_id=todo_id,
                    )
                    expected_path = fallback_output_path(
                        current_todo_payload,
                        attempt=expected_attempt,
                        contract=fallback_contract,
                    )
                    try:
                        fallback_manager = await sandbox_manager.get_or_create_manager(
                            session_id,
                            user_id,
                        )
                        artifact_bytes = await asyncio.to_thread(
                            fallback_manager.read_file_bytes,
                            expected_path,
                            10_000_000,
                        )
                        validated_fallback = validate_fallback_artifact(
                            todo=current_todo_payload,
                            receipt_value=observation,
                            artifact_bytes=artifact_bytes,
                            contract=fallback_contract,
                            expected_attempt=expected_attempt,
                        )
                    except (SequenceSearchFallbackEvidenceError, OSError, ValueError) as exc:
                        validation_error = _fallback_validation_error_code(exc)
                        artifact_requirements = fallback_artifact_requirements(
                            current_todo_payload,
                            attempt=expected_attempt,
                            contract=fallback_contract,
                        )
                        logger.warning(
                            "Phase 01 Agent-code fallback artifact failed "
                            f"runtime validation todo={todo_id} "
                            f"attempt={expected_attempt} code={validation_error}"
                        )
                        return _json.dumps(
                            {
                                "status": "error",
                                "error_type": "phase01_agent_code_fallback_evidence_invalid",
                                "validation_error": validation_error,
                                "decision_owner": "system",
                                "retryable": False,
                                "fallback_allowed": False,
                                **artifact_requirements,
                            },
                            ensure_ascii=False,
                        )
                    observation = {
                        **(
                            dict(observation)
                            if isinstance(observation, Mapping)
                            else {"stdout": str(observation)}
                        ),
                        "phase01_agent_code_fallback": validated_fallback,
                    }
            return observation
        except Exception as e:
            if isinstance(e, RunCancelled):
                raise
            if isinstance(e, SandboxUnavailableError):
                logger.error(f"Sandbox unavailable for tool {tool_name}: {e.reason}")
                return _json.dumps({
                    "status": "sandbox_unavailable",
                    "error": e.reason,
                    "tool": tool_name,
                    "recoverable": e.recoverable,
                    "hint": (
                        "The sandbox is temporarily unavailable; retry later."
                        if e.recoverable
                        else "The sandbox is unavailable. Ask an administrator to check the Docker service and image."
                    ),
                }, ensure_ascii=False)
            logger.error(f"Error running tool {tool_name}: {e}")
            payload: Dict[str, Any] = {
                "status": "error",
                "error": str(e),
                "tool": tool_name,
                "hint": "Check the arguments and retry.",
            }
            # C3 fallback: attach schema and an example to argument-signature errors
            # so the LLM receives actionable correction guidance.
            if isinstance(e, TypeError):
                schema_summary = _stateful_schema_summary(tool_name)
                if schema_summary:
                    payload["expected_schema"] = schema_summary
                    payload["example"] = _STATEFUL_TOOL_EXAMPLES.get(tool_name, {})
                    payload["retryable"] = True
                    payload["hint"] = (
                        "The arguments do not match the tool signature. Fix them "
                        "according to expected_schema/example, then retry."
                    )
            return _json.dumps(payload, ensure_ascii=False)

    # Expert review is special: ordinary tools finish before the graph pauses at
    # the review boundary. LangGraph replays a node from its start after resume,
    # so split mixed batches into two checkpointed graph steps: first execute only
    # ordinary tools while review remains running; then route back to tools so only
    # review interrupts. Resume replays the second step without repeating side effects.
    review_runs = [r for r in pending_runs if r["name"] == "request_expert_review"]
    normal_runs = [r for r in pending_runs if r["name"] != "request_expert_review"]

    if review_runs:
        from langgraph.types import interrupt

        normal_outcome_guidance_keys: set[tuple[str, str]] = set()
        normal_deferred_review_types: set[str] = set()
        normal_outcome_transitions: list[dict[str, Any]] = []
        if normal_runs:
            normal_messages = []
            normal_guidance_messages = []
            normal_failures = []
            dependency_failures: dict[str, tuple[str, str]] = {}
            for run_item in normal_runs:
                dependency_failures.update(
                    _prior_dependency_failures(
                        all_runs,
                        before_index=tool_run_indexes[id(run_item)],
                    )
                )
                dependency_failure = _failed_dependency_reason(
                    run_item, dependency_failures
                )
                if dependency_failure:
                    normal_messages.append(
                        _skip_tool_run(run_item, dependency_failure)
                    )
                    _record_dbtl_tool_attempt(state, run_item)
                    normal_failures.append((run_item, dependency_failure))
                    _record_dependency_failure(
                        dependency_failures, run_item, dependency_failure
                    )
                    continue
                observation = await run_one_tool(run_item)
                message, failure_reason = _finalize_tool_run(
                    run_item,
                    observation,
                    state=state,
                )
                _record_dbtl_tool_attempt(state, run_item)
                normal_messages.append(message)
                outcome_transition = _recorded_skill_outcome_transition(run_item)
                outcome_guidance = _skill_outcome_guidance_message(run_item)
                if outcome_transition is not None:
                    transition_key = (
                        str(outcome_transition.get("owner_skill") or ""),
                        str(outcome_transition.get("id") or ""),
                    )
                    if transition_key not in normal_outcome_guidance_keys:
                        normal_outcome_guidance_keys.add(transition_key)
                        normal_outcome_transitions.append(outcome_transition)
                        if outcome_guidance is not None:
                            normal_guidance_messages.append(outcome_guidance)
                    normal_deferred_review_types.update(
                        str(item).strip()
                        for item in (
                            _skill_outcome_effect(run_item, "defer_review_types")
                            or []
                        )
                        if str(item).strip()
                    )
                if failure_reason:
                    normal_failures.append((run_item, failure_reason))
                    _record_dependency_failure(
                        dependency_failures, run_item, failure_reason
                    )
        else:
            normal_messages = []
            normal_guidance_messages = []
            normal_failures = []

        normal_vector_route_patch = _freeze_autonomous_vector_authority_route(
            state
        )
        if normal_vector_route_patch:
            state["todos"] = normal_vector_route_patch["todos"]
            current_todo_payload = _current_todo(state)
            logger.info(
                "[tools_node] froze canonical autonomous vector authority "
                "route before the expert-review checkpoint "
                f"(todo={state.get('current_todo')})"
            )

        skill_recovery_review_deferred = (
            bool(normal_runs)
            and not normal_failures
            and bool(normal_deferred_review_types)
            and any(
                str((review_item.get("input") or {}).get("review_type") or "").strip()
                in normal_deferred_review_types
                for review_item in review_runs
            )
        )
        if skill_recovery_review_deferred:
            # A review declared by the outcome contract cannot open until its
            # Skill-owned recovery instruction produces replacement evidence.
            # Close this assistant batch before returning internal steering to
            # the executor, preserving contiguous ToolMessage history.
            transition_records = [
                {
                    "transition_id": item.get("id"),
                    "owner_skill": item.get("owner_skill"),
                    "recovery_skills": list(item.get("recovery_skills") or []),
                    "contract_ref": copy.deepcopy(item.get("contract_ref")),
                }
                for item in normal_outcome_transitions
            ]
            review_messages = []
            for review_item in review_runs:
                review_output = _json.dumps(
                    {
                        "status": "skill_recovery_required",
                        "tool": review_item["name"],
                        "review_type": (
                            (review_item.get("input") or {}).get("review_type")
                        ),
                        "outcome_transitions": transition_records,
                        "summary": (
                            "Review deferred until Skill-declared recovery "
                            "produces the required evidence."
                        ),
                        "retryable": True,
                        "fallback_allowed": True,
                        "instruction": (
                            "Follow the exact Skill outcome instruction(s), "
                            "preserve existing evidence, and submit a new "
                            "review only after the producing Skill emits an "
                            "updated review payload."
                        ),
                    },
                    ensure_ascii=False,
                )
                review_item["output"] = review_output
                review_item["status"] = "done"
                review_item["error"] = None
                _record_dbtl_tool_attempt(state, review_item)
                review_messages.append(
                    ToolMessage(
                        content=review_output,
                        tool_call_id=_tool_call_id(review_item),
                        status="success",
                    )
                )

            last_step["status"] = "done"
            last_step["result_summary"] = "\n".join(
                _summarize_tool_run(run_item) for run_item in all_runs
            )
            logger.info(
                "[tools_node] deferred review until Skill-declared outcome "
                f"recovery completes (todo={state.get('current_todo')})"
            )
            return {
                "messages": (
                    normal_messages + review_messages + normal_guidance_messages
                ),
                "steps": steps,
                "dbtl_memory": state.get("dbtl_memory"),
                **normal_vector_route_patch,
                **breaker_patch,
                **_biosafety_patch(),
            }

        if normal_failures:
            skip_reason = (
                "Skipped expert review because prerequisite tool failed: "
                f"{normal_failures[0][0]['name']} - {normal_failures[0][1]}"
            )
            review_messages = []
            for review_item in review_runs:
                review_output = _json.dumps(
                    {
                        "status": "error",
                        "tool": review_item["name"],
                        "error": skip_reason,
                    },
                    ensure_ascii=False,
                )
                review_item["output"] = review_output
                review_item["status"] = "error"
                review_item["error"] = skip_reason
                _record_dbtl_tool_attempt(state, review_item)
                review_messages.append(
                    ToolMessage(
                        content=review_output,
                        tool_call_id=_tool_call_id(review_item),
                        status="error",
                    )
                )

            last_step["status"] = "error"
            last_step["result_summary"] = "\n".join(
                _summarize_tool_run(run_item) for run_item in all_runs
            )
            return {
                "messages": (
                    normal_messages + review_messages + normal_guidance_messages
                ),
                "steps": steps,
                "dbtl_memory": state.get("dbtl_memory"),
                **normal_vector_route_patch,
                **breaker_patch,
                **_biosafety_patch(),
            }

        if normal_runs:
            # Deliberately return before preparing/calling interrupt.  The
            # completed normal runs are now part of a durable graph checkpoint,
            # while every expert-review run remains pending.  On the next tools
            # invocation ``pending_runs`` therefore contains review calls only.
            last_step["status"] = "running"
            last_step["result_summary"] = "\n".join(
                _summarize_tool_run(run_item) for run_item in normal_runs
            )
            logger.info(
                "[tools_node] checkpointed normal tool runs before expert review "
                f"(normal={len(normal_runs)}, review={len(review_runs)}, "
                f"todo={state.get('current_todo')})"
            )
            if normal_guidance_messages:
                # The review ToolCall from this same assistant batch is still
                # unresolved.  A HumanMessage here would split the contiguous
                # ToolMessage block required by OpenAI-compatible histories.
                # The exact skip ToolMessage already carries the ENA handoff;
                # do not insert separate steering ahead of the pending review.
                logger.info(
                    "[tools_node] source-switch guidance retained in ToolMessage "
                    "until pending expert review is terminal"
                )
            return {
                "messages": normal_messages,
                "steps": steps,
                "dbtl_memory": state.get("dbtl_memory"),
                **normal_vector_route_patch,
                **breaker_patch,
                **_biosafety_patch(),
            }

        review_item = review_runs[0]
        review_input = review_item.get("input") or {}
        review_input = _normalize_review_input_fields(review_input)
        trusted_candidate_set_private: dict[str, Any] | None = None
        trusted_candidate_set_public: dict[str, Any] | None = None
        trusted_candidate_set_bytes: dict[str, bytes] | None = None
        candidate_set_review_reference = (
            _candidate_set_review_reference_digest(review_input)
        )
        if candidate_set_review_reference is not None:
            candidate_runtime = (
                await _trusted_candidate_set_review_runtime(
                    state,
                    expected_sha256=candidate_set_review_reference,
                    session_id=str(session_id),
                    user_id=str(user_id),
                )
                if candidate_set_review_reference
                else None
            )
            if candidate_runtime is None:
                review_output = _json.dumps(
                    {
                        "status": "invalid_sequence_candidate_set_reference",
                        "tool": "request_expert_review",
                        "error_type": "invalid_sequence_candidate_set_reference",
                        "review_type": "sequence_selection",
                        "retryable": False,
                        "fallback_allowed": False,
                    },
                    ensure_ascii=False,
                )
                review_item["output"] = review_output
                review_item["status"] = "done"
                review_item["error"] = None
                _record_dbtl_tool_attempt(state, review_item)
                failure_patch = mark_todo_failed_and_close_phase(
                    state,
                    todo_id=state.get("current_todo"),
                    result={
                        "status": "error",
                        "error_type": "invalid_sequence_candidate_set_reference",
                    },
                    validation_summary="invalid_sequence_candidate_set_reference",
                )
                last_step["status"] = "error"
                last_step["result_summary"] = (
                    "Expert review blocked: invalid sequence candidate set reference"
                )
                return {
                    "messages": normal_messages
                    + [
                        ToolMessage(
                            content=review_output,
                            tool_call_id=_tool_call_id(review_item),
                            status="success",
                        )
                    ],
                    "steps": steps,
                    "dbtl_memory": state.get("dbtl_memory"),
                    **failure_patch,
                    **breaker_patch,
                    **_biosafety_patch(),
                }
            (
                trusted_candidate_set_private,
                trusted_candidate_set_public,
                trusted_candidate_set_bytes,
            ) = candidate_runtime
            review_input = copy.deepcopy(trusted_candidate_set_private)
            review_item["input"] = review_input
        trusted_vector_review_payload: dict[str, Any] | None = None
        vector_review_reference = _vector_review_reference_digest(review_input)
        if vector_review_reference is not None:
            trusted_vector_review_payload = (
                _trusted_vector_frame_review_payload(
                    state,
                    vector_review_reference,
                )
                if vector_review_reference
                else None
            )
            if trusted_vector_review_payload is None:
                error_type = (
                    "invalid_trusted_vector_review_reference"
                    if not vector_review_reference
                    else "unresolvable_trusted_vector_review_reference"
                )
                invalid_reference = (
                    _invalid_trusted_vector_review_reference_payload(error_type)
                )
                review_output = _json.dumps(
                    invalid_reference,
                    ensure_ascii=False,
                )
                review_item["output"] = review_output
                review_item["status"] = "done"
                review_item["error"] = None
                _record_dbtl_tool_attempt(state, review_item)
                failure_patch = _close_trusted_vector_review_reference_failure(
                    state,
                    error_type=error_type,
                    payload=invalid_reference,
                )
                last_step["status"] = "error"
                last_step["result_summary"] = (
                    "Expert review blocked: invalid trusted vector review "
                    "reference"
                )
                logger.warning(
                    "[tools_node] closed Todo for unresolvable vector review reference "
                    f"before interrupt (todo={state.get('current_todo')}, "
                    f"code={error_type})"
                )
                return {
                    "messages": normal_messages
                    + [
                        ToolMessage(
                            content=review_output,
                            tool_call_id=_tool_call_id(review_item),
                            status="success",
                        )
                    ],
                    "steps": steps,
                    **breaker_patch,
                    **_biosafety_patch(),
                    **failure_patch,
                }
            review_input = copy.deepcopy(trusted_vector_review_payload)
            review_item["input"] = review_input
        current_review_todo = _current_todo(state)
        canonical_vector_input = _canonicalize_legacy_vector_input_review(
            review_input,
            current_review_todo,
            state=state,
        )
        if canonical_vector_input is None:
            canonical_vector_input = _repeated_malformed_vector_review_escape(
                state,
                review_input,
                current_review_todo,
            )
        if canonical_vector_input is not None:
            review_input = canonical_vector_input
            review_item["input"] = review_input
            logger.warning(
                "[tools_node] replaced model-authored vector input/repeated "
                "malformed review with deterministic typed boundary"
            )

        input_review_guard = _input_required_review_guard_payload(review_input)
        if input_review_guard is not None:
            review_budget_exhausted = _iteration_budget_exhausted(state)
            if review_budget_exhausted:
                input_review_guard["retryable"] = False
            review_output = _json.dumps(input_review_guard, ensure_ascii=False)
            review_item["output"] = review_output
            review_item["status"] = "done"
            review_item["error"] = None
            _record_dbtl_tool_attempt(state, review_item)
            exhausted_patch = _close_exhausted_review_failure(
                state,
                result=review_output,
                validation_summary=(
                    "iteration_budget_exhausted_after_invalid_input_review"
                ),
            )
            last_step["status"] = "error" if exhausted_patch else "done"
            last_step["result_summary"] = (
                "Expert review blocked: "
                + str(input_review_guard.get("error_type") or "invalid input contract")
            )
            logger.warning(
                "[tools_node] blocked non-user-actionable input review before "
                f"interrupt (todo={state.get('current_todo')}, "
                f"code={input_review_guard.get('error_type')}, "
                f"owner={input_review_guard.get('decision_owner')}, "
                f"source_outcome={input_review_guard.get('source_outcome')})"
            )
            return {
                "messages": normal_messages
                + [
                    ToolMessage(
                        content=review_output,
                        tool_call_id=_tool_call_id(review_item),
                        status="success",
                    )
                ],
                "steps": steps,
                "dbtl_memory": state.get("dbtl_memory"),
                **breaker_patch,
                **_biosafety_patch(),
                **exhausted_patch,
            }

        # Bind a final V3 approval card to the complete canonical resolver
        # payload before any UI sanitization or runtime enrichment can alter
        # its data.  Structural validation alone is insufficient: an executor
        # could otherwise retain the six artifact-binding fields while
        # removing candidates or provenance evidence shown to the reviewer.
        trusted_v3_review_data: dict[str, Any] | None = None
        trusted_review_record = _trusted_sequence_review_record(state)
        review_reference_sha256 = _sequence_review_reference_digest(review_input)
        candidate_target_error = _sequence_candidate_review_target_error(
            state,
            review_input,
        )
        review_type = str(review_input.get("review_type") or "").strip().lower()
        current_todo_declares_sequence_selection = _todo_declares_sequence_selection(
            _current_todo_payload(state) or {}
        )
        claims_v3_review = (
            trusted_review_record is not None
            or review_reference_sha256 is not None
            or (
                sequence_identity_review_has_v3_marker(review_input)
                and (
                    review_type == "sequence_selection"
                    or current_todo_declares_sequence_selection
                )
            )
        )
        if claims_v3_review or candidate_target_error is not None:
            try:
                if candidate_target_error is not None:
                    raise candidate_target_error
                if review_type != "sequence_selection":
                    raise SequenceIdentityApprovalError(
                        "wrong_review_type",
                        "a trusted sequence identity result requires "
                        "review_type=sequence_selection",
                    )
                if review_reference_sha256 is not None:
                    if not review_reference_sha256:
                        raise SequenceIdentityApprovalError(
                            "invalid_trusted_sequence_review_reference",
                            "trusted sequence review reference is malformed",
                        )
                    hydrated_data = _trusted_sequence_review_data(
                        state,
                        review_reference_sha256,
                    )
                    if hydrated_data is None:
                        raise SequenceIdentityApprovalError(
                            "unresolvable_trusted_sequence_review_reference",
                            "trusted sequence review reference does not match the latest resolver output",
                        )
                    # The opaque digest authenticates the resolver-owned card,
                    # not any model-authored envelope fields submitted beside
                    # it.  Rebuild the envelope from the canonical payload so
                    # stale or invented summary/options/contract declarations
                    # cannot conflict with the exact delegated interaction.
                    # _normalize_review_options() materializes the producer's
                    # visible copy and actions from hydrated_data below.
                    review_input = {
                        "review_type": "sequence_selection",
                        "data": hydrated_data,
                    }
                sequence_identity_artifact_path(
                    review_input,
                    str(state.get("workspace") or "/home/user/bucket"),
                )
                submitted_review_sha256 = (
                    sequence_identity_review_data_sha256(review_input)
                )
                if trusted_review_record is None:
                    raise SequenceIdentityApprovalError(
                        "missing_trusted_sequence_review",
                        "no current canonical resolver review receipt exists for this Todo",
                    )
                if (
                    trusted_review_record.get("review_data_sha256")
                    != submitted_review_sha256
                ):
                    raise SequenceIdentityApprovalError(
                        "sequence_review_payload_mismatch",
                        "request_expert_review.data differs from the latest "
                        "canonical resolver next_review.data",
                    )
                trusted_v3_review_data = copy.deepcopy(review_input["data"])
            except Exception as exc:
                error_code = (
                    exc.code
                    if isinstance(exc, SequenceIdentityApprovalError)
                    else "invalid_identity_review_binding"
                )
                binding_failure = record_review_evidence_block(
                    ensure_dbtl_memory(state),
                    state.get("current_todo"),
                    [f"sequence_identity_review_binding:{error_code}"],
                )
                review_deadlock = int(binding_failure.get("count") or 0) >= 2
                review_budget_exhausted = _iteration_budget_exhausted(state)
                if review_deadlock:
                    review_instruction = (
                        "The same sequence-review binding error was rejected "
                        "twice without a new substantive resolver result. This "
                        "phase is closed as failed; do not retry or reconstruct "
                        "the review."
                    )
                elif error_code in {
                    "sequence_candidate_target_mismatch",
                    "sequence_candidate_variant_mismatch",
                }:
                    review_instruction = (
                        "Rebuild the candidate review from the active Todo and "
                        "include its exact requested_target and requested_variant."
                    )
                else:
                    review_instruction = (
                        "Do not reconstruct, rename, delete, or nest identity "
                        "review fields. Pass the latest canonical resolver "
                        "next_review.data object unchanged as "
                        "request_expert_review.data, including sequence_identity, "
                        "candidates, recommended_candidate, provenance fields, "
                        "and artifacts."
                    )
                review_output = _json.dumps(
                    {
                        "status": "invalid_sequence_identity_review_binding",
                        "tool": "request_expert_review",
                        "error_type": "invalid_sequence_identity_review_binding",
                        "error_code": error_code,
                        "error": str(exc),
                        "review_type": "sequence_selection",
                        "retryable": not (
                            review_budget_exhausted or review_deadlock
                        ),
                        "fallback_allowed": False,
                        "instruction": review_instruction,
                    },
                    ensure_ascii=False,
                )
                review_item["output"] = review_output
                review_item["status"] = "done"
                review_item["error"] = None
                _record_dbtl_tool_attempt(state, review_item)
                if review_deadlock:
                    deadlock_memory = ensure_dbtl_memory(state)
                    mark_todo_stopped(
                        deadlock_memory,
                        state.get("current_todo"),
                        "sequence_identity_review_binding_deadlock",
                    )
                    exhausted_patch = mark_todo_failed_and_close_phase(
                        state,
                        todo_id=state.get("current_todo"),
                        result=review_output,
                        validation_summary=(
                            "sequence_identity_review_binding_deadlock"
                        ),
                    )
                    exhausted_patch["dbtl_memory"] = deadlock_memory
                else:
                    exhausted_patch = _close_exhausted_review_failure(
                        state,
                        result=review_output,
                        validation_summary=(
                            "iteration_budget_exhausted_after_invalid_identity_review"
                        ),
                    )
                last_step["status"] = "error" if exhausted_patch else "done"
                last_step["result_summary"] = (
                    "Expert review blocked: invalid sequence identity binding"
                )
                logger.warning(
                    "[tools_node] blocked untrusted V3 sequence identity review "
                    f"before interrupt (todo={state.get('current_todo')}, "
                    f"code={error_code})"
                )
                return {
                    "messages": normal_messages
                    + [
                        ToolMessage(
                            content=review_output,
                            tool_call_id=_tool_call_id(review_item),
                            status="success",
                        )
                    ],
                    "steps": steps,
                    "dbtl_memory": state.get("dbtl_memory"),
                    **breaker_patch,
                    **_biosafety_patch(),
                    **exhausted_patch,
                }

        selection_contract_error = _skill_selection_review_contract_error(
            review_input,
            allowed_skills=(
                _todo_assigned_skills(_current_todo_payload(state)) or None
            ),
        )
        selection_target_error = _sequence_candidate_review_target_error(
            state,
            review_input,
        )
        if selection_target_error is not None:
            selection_contract_error = (
                selection_target_error.code,
                str(selection_target_error),
            )
        if selection_contract_error:
            malformed_payload = _malformed_skill_selection_review_payload(
                selection_contract_error
            )
            if _iteration_budget_exhausted(state):
                malformed_payload["retryable"] = False
            review_output = _json.dumps(malformed_payload, ensure_ascii=False)
            review_item["output"] = review_output
            review_item["status"] = "done"
            review_item["error"] = None
            _record_dbtl_tool_attempt(state, review_item)
            exhausted_patch = _close_exhausted_review_failure(
                state,
                result=review_output,
                validation_summary=(
                    "iteration_budget_exhausted_after_malformed_skill_selection"
                ),
            )
            last_step["status"] = "error" if exhausted_patch else "done"
            last_step["result_summary"] = (
                "Expert review blocked: malformed Skill selection card"
            )
            logger.warning(
                "[tools_node] blocked malformed Skill selection "
                f"review before interrupt (todo={state.get('current_todo')}, "
                f"code={malformed_payload['error_code']})"
            )
            return {
                "messages": normal_messages
                + [
                    ToolMessage(
                        content=review_output,
                        tool_call_id=_tool_call_id(review_item),
                        status="success",
                    )
                ],
                "steps": steps,
                "dbtl_memory": state.get("dbtl_memory"),
                **breaker_patch,
                **_biosafety_patch(),
                **exhausted_patch,
            }

        if trusted_candidate_set_private is None:
            review_input = _enrich_review_input_with_metric_trends(state, review_input)
            review_input = _enrich_assembly_strategy_review_input(review_input)
            review_input = _enrich_assembly_review_input(state, review_input)
            review_input = _enrich_order_review_input(state, review_input)
            review_input = _sanitize_user_facing_review_payload(
                review_input,
                lang=normalize_language(state.get("response_language")),
                preserve_bound_vector_machine_outputs=(
                    str(review_input.get("review_type") or "").strip().lower()
                    == "vector_frame_review"
                ),
            )
            review_input = _normalize_review_options(
                review_input, normalize_language(state.get("response_language"))
            )
        else:
            # Receipt minting consumes the complete private card and exact
            # artifact binding. The browser receives the separately projected
            # public card at the interrupt call below.
            review_input = copy.deepcopy(trusted_candidate_set_private)
        if trusted_vector_review_payload is not None:
            # The builder-authored whole card is hash-bound by its dedicated
            # review artifact. Restore it after generic display normalization
            # so translated prose or option normalization cannot create a
            # false semantic-digest mismatch.
            review_input = copy.deepcopy(trusted_vector_review_payload)
        review_type = str(review_input.get("review_type") or "").strip().lower()
        if trusted_v3_review_data is not None:
            # The evidence card itself is the resolver-authored approval
            # object.  Keep it byte-semantically intact; runtime evidence is
            # checked separately below and must not be injected into data.
            review_input["data"] = trusted_v3_review_data
        review_item["input"] = review_input

        if review_input.get("_internal_repair_required") is True:
            repair_payload = _skill_interaction_internal_repair_payload(
                review_input
            )
            review_output = _json.dumps(repair_payload, ensure_ascii=False)
            review_item["output"] = review_output
            review_item["status"] = "done"
            review_item["error"] = None
            _record_dbtl_tool_attempt(state, review_item)
            last_step["status"] = "done"
            last_step["result_summary"] = str(repair_payload["error_type"])
            logger.warning(
                "[tools_node] returned an invalid producer review interaction "
                "to the executor without interrupting the user"
            )
            return {
                "messages": normal_messages
                + [
                    ToolMessage(
                        content=review_output,
                        tool_call_id=_tool_call_id(review_item),
                        status="success",
                    )
                ],
                "steps": steps,
                "dbtl_memory": state.get("dbtl_memory"),
                **breaker_patch,
                **_biosafety_patch(),
            }

        actionable_input_guard = (
            _input_required_review_actionability_guard_payload(review_input)
        )
        if actionable_input_guard is not None:
            review_budget_exhausted = _iteration_budget_exhausted(state)
            if review_budget_exhausted:
                actionable_input_guard["retryable"] = False
            review_output = _json.dumps(
                actionable_input_guard,
                ensure_ascii=False,
            )
            review_item["output"] = review_output
            review_item["status"] = "done"
            review_item["error"] = None
            _record_dbtl_tool_attempt(state, review_item)
            exhausted_patch = _close_exhausted_review_failure(
                state,
                result=review_output,
                validation_summary=(
                    "iteration_budget_exhausted_after_non_actionable_input_review"
                ),
            )
            last_step["status"] = "error" if exhausted_patch else "done"
            last_step["result_summary"] = (
                "Expert review blocked: "
                + str(
                    actionable_input_guard.get("error_type")
                    or "non-actionable input contract"
                )
            )
            logger.warning(
                "[tools_node] blocked user-owned input review with no "
                "collectible control after normalization "
                f"(todo={state.get('current_todo')}, "
                f"fields={actionable_input_guard.get('missing_fields')})"
            )
            return {
                "messages": normal_messages
                + [
                    ToolMessage(
                        content=review_output,
                        tool_call_id=_tool_call_id(review_item),
                        status="success",
                    )
                ],
                "steps": steps,
                "dbtl_memory": state.get("dbtl_memory"),
                **breaker_patch,
                **_biosafety_patch(),
                **exhausted_patch,
            }

        # P2-3: if biosafety authorization is revoked during execution, terminate
        # the DBTL loop immediately. Do not defer another iteration or trigger expert
        # review, preventing further generation or validation after risk escalation.
        current_review_todo_id = str(state.get("current_todo") or "")
        active_biosafety = biosafety_runtime_state or state.get("biosafety")
        biosafety_revoked = (
            biosafety_is_blocked(active_biosafety)
            or biosafety_requires_confirmation(active_biosafety)
        )
        if biosafety_revoked and current_review_todo_id:
            logger.warning(
                "[tools_node] biosafety_revoked stops DBTL review path "
                f"(todo={current_review_todo_id}, "
                f"risk_level={(active_biosafety or {}).get('risk_level')}, "
                f"blocked_action={(active_biosafety or {}).get('blocked_action')})"
            )
            ensured_memory = ensure_dbtl_memory(state)
            mark_todo_stopped(ensured_memory, current_review_todo_id, "biosafety_revoked")
            block_output = biosafety_structured_block_output(
                active_biosafety,
                tool_name=review_item.get("name"),
                message=(
                    "Expert review was halted because biosafety state was revoked "
                    "during this todo. DBTL iteration is stopped."
                ),
            )
            review_item["output"] = block_output
            review_item["status"] = "error"
            review_item["error"] = "biosafety_revoked"
            _record_dbtl_tool_attempt(state, review_item)
            review_message = ToolMessage(
                content=block_output,
                tool_call_id=_tool_call_id(review_item),
                status="error",
            )
            phase_patch = mark_todo_failed_and_close_phase(
                state,
                todo_id=current_review_todo_id,
                result=block_output,
                validation_summary="biosafety_revoked",
            )
            last_step["status"] = "error"
            last_step["result_summary"] = "\n".join(
                _summarize_tool_run(run_item) for run_item in all_runs
            )
            return {
                "messages": normal_messages + [review_message],
                "steps": steps,
                "dbtl_memory": ensured_memory,
                **phase_patch,
                **breaker_patch,
                **_biosafety_patch(),
            }

        current_review_todo = _current_todo(state)
        vector_input_boundary = _is_canonical_vector_input_boundary(
            review_input,
            current_review_todo,
        )
        invalid_vector_input = _invalid_vector_input_review_contract_payload(
            review_input,
            current_review_todo,
        )
        if invalid_vector_input is not None:
            review_output = _json.dumps(invalid_vector_input, ensure_ascii=False)
            review_item["output"] = review_output
            review_item["status"] = "done"
            review_item["error"] = None
            _record_dbtl_tool_attempt(state, review_item)
            last_step["status"] = "done"
            last_step["result_summary"] = (
                "Expert review blocked: invalid vector-input contract"
            )
            return {
                "messages": normal_messages
                + [
                    ToolMessage(
                        content=review_output,
                        tool_call_id=_tool_call_id(review_item),
                        status="success",
                    )
                ],
                "steps": steps,
                "dbtl_memory": state.get("dbtl_memory"),
                **breaker_patch,
                **_biosafety_patch(),
            }
        if review_type == "vector_frame_review":
            if not _vector_frame_review_claims_design_approval(review_input):
                vector_contract_error = (
                    "vector_frame_review_missing_design_or_input_contract"
                )
            else:
                _, vector_contract_error = _approved_vector_frame_target(
                    review_input,
                    current_review_todo,
                )
                if vector_contract_error is None:
                    vector_contract_error = (
                        _vector_frame_review_contract_error(
                            review_input,
                            current_review_todo,
                        )
                    )
                if vector_contract_error is None:
                    vector_contract_error = (
                        _autonomous_vector_approved_optimization_error(
                            state,
                            review_input,
                            current_review_todo,
                        )
                    )
            if vector_contract_error:
                review_budget_exhausted = _iteration_budget_exhausted(state)
                review_output = _json.dumps(
                    {
                        "status": "invalid_vector_frame_review_payload",
                        "tool": "request_expert_review",
                        "error_type": vector_contract_error,
                        "review_type": "vector_frame_review",
                        "retryable": not review_budget_exhausted,
                        "fallback_allowed": False,
                        "instruction": (
                            (
                                "For missing user-owned vector facts, resubmit "
                                "data.missing_fields as a non-empty list of exact "
                                "field codes; the runtime will create a "
                                "vector_input_required card. Otherwise run the "
                                "builders first and submit the completed "
                                "frame_validation and vector_design payloads."
                            )
                            if vector_contract_error
                            == "vector_frame_review_missing_design_or_input_contract"
                            else (
                                "Return to the latest codon-optimization Todo for "
                                "this workflow and target. Complete its exact "
                                "optimization_review, then rerun frame validation "
                                "and vector design with the approved optimized "
                                "FASTA path, file SHA-256, and sequence SHA-256. "
                                "Do not reuse an older or cross-workflow file."
                                if "optimization" in vector_contract_error
                                else (
                                    "Resubmit one hash-bound vector-frame review with "
                                    "data.reviewed_target_vector copied from the exact "
                                    "vector design. Preserve exactly one authority object "
                                    "(`vector_recommendation` for autonomous resolution or "
                                    "`vector_source_decision` for a verified upload), plus "
                                    "source_vector_evidence, vector_junction_proposal, "
                                    "frame_validation, vector_design, and artifact_bindings "
                                    "chain. Ensure every vector identity and hash agrees; "
                                    "do not ask the user to retype technical values."
                                )
                            )
                        ),
                    },
                    ensure_ascii=False,
                )
                review_item["output"] = review_output
                review_item["status"] = "done"
                review_item["error"] = None
                _record_dbtl_tool_attempt(state, review_item)
                exhausted_patch = _close_exhausted_review_failure(
                    state,
                    result=review_output,
                    validation_summary=(
                        "iteration_budget_exhausted_after_invalid_vector_review"
                    ),
                )
                last_step["status"] = "error" if exhausted_patch else "done"
                last_step["result_summary"] = (
                    "Expert review blocked: invalid vector-frame binding"
                )
                logger.warning(
                    "[tools_node] blocked malformed vector-frame review before "
                    f"interrupt (todo={current_review_todo_id}, "
                    f"code={vector_contract_error})"
                )
                return {
                    "messages": normal_messages
                    + [
                        ToolMessage(
                            content=review_output,
                            tool_call_id=_tool_call_id(review_item),
                            status="success",
                        )
                    ],
                    "steps": steps,
                    "dbtl_memory": state.get("dbtl_memory"),
                    **breaker_patch,
                    **_biosafety_patch(),
                    **exhausted_patch,
                }
        panel_control_review = (
            sequence_panel_review_evidence_bypass(
                current_review_todo,
                review_input,
            )
            if sequence_panel_control_todo_is_valid(current_review_todo)
            else None
        )
        panel_artifact_bytes = None
        if sequence_panel_control_todo_is_valid(current_review_todo):
            panel_artifact_bytes = await _read_sequence_panel_artifact_bytes(
                todo=current_review_todo,
                review_input=review_input,
                session_id=str(session_id),
                user_id=str(user_id),
            )
            if panel_artifact_bytes is None:
                error_code = "sequence_panel_artifact_evidence_invalid"
                review_item.update({
                    "output": _json.dumps({"status": "error", "error_type": error_code}),
                    "status": "error",
                    "error": error_code,
                })
                _record_dbtl_tool_attempt(state, review_item)
                last_step["status"] = "error"
                last_step["result_summary"] = error_code
                return {
                    "messages": normal_messages + [ToolMessage(
                        content=review_item["output"],
                        tool_call_id=_tool_call_id(review_item),
                        status="error",
                    )],
                    "steps": steps,
                    "dbtl_memory": state.get("dbtl_memory"),
                    **_sequence_panel_artifact_failure(state),
                    **breaker_patch,
                    **_biosafety_patch(),
                }
        candidate_set_control_review = _candidate_set_review_evidence_bypass(
            current_review_todo,
            review_input,
        )
        if candidate_set_control_review is not None:
            evidence = candidate_set_control_review
        elif panel_control_review is not None:
            # The panel is a control-only selection over already-produced
            # identity evidence.  It intentionally has no scientific validator
            # gate of its own; the exact interaction contract and source
            # artifact binding were checked above.
            evidence = panel_control_review
        elif vector_input_boundary:
            # This card collects the evidence needed to build the vector/frame
            # artifacts, so requiring those artifacts before opening it would be
            # circular.  It is deliberately non-approvable and receives no
            # runtime-evidence attachment.  The later final vector_frame_review
            # still takes the ordinary evidence-gated branch below.
            evidence = {
                "ok": True,
                "applicable": False,
                "missing_evidence": [],
                "snapshot": {
                    "evidence_scope_todo_ids": [
                        str((current_review_todo or {}).get("id") or "")
                    ],
                    "successful_tools": [],
                    "artifact_signals": [],
                    "verifiable_artifacts": [],
                    "review_artifact_refs": [],
                    "unbound_review_artifact_refs": [],
                    "validator_pass": False,
                    "latest_validator_status": "requires_input",
                    "expected_outputs": [],
                },
            }
        else:
            evidence = review_evidence_preflight(
                state,
                current_review_todo,
                review_input,
            )
            autonomous_binding_error = (
                _autonomous_vector_runtime_binding_error(
                    review_input,
                    current_review_todo,
                    evidence,
                    state=state,
                )
            )
            if autonomous_binding_error is not None:
                evidence = dict(evidence)
                evidence["ok"] = False
                evidence["missing_evidence"] = list(
                    dict.fromkeys(
                        [
                            *(evidence.get("missing_evidence") or []),
                            autonomous_binding_error,
                        ]
                    )
                )
        if not evidence["ok"]:
            # Do not even open/consume an approval interrupt when the Todo has
            # no runtime proof.  The structured observation loops back to the
            # executor, while the Todo remains running and therefore cannot be
            # closed by a resumed "approved" value.
            missing = list(evidence.get("missing_evidence") or [])
            review_budget_exhausted = _iteration_budget_exhausted(state)
            evidence_block = record_review_evidence_block(
                ensure_dbtl_memory(state),
                current_review_todo_id,
                missing,
            )
            review_deadlock = int(evidence_block.get("count") or 0) >= 2
            validator_directive = _declared_validator_directive(
                current_review_todo, missing
            )
            review_payload = {
                "status": "review_blocked_missing_evidence",
                "tool": "request_expert_review",
                "todo_id": current_review_todo_id,
                "missing_evidence": missing,
                "runtime_evidence": evidence.get("snapshot") or {},
                "instruction": (
                    "The same evidence-bound review was rejected twice without "
                    "an intervening substantive tool attempt. The current phase "
                    "has been closed as failed; do not request approval for a "
                    "missing artifact. Repair the producing stage in a new plan."
                    if review_deadlock
                    else (validator_directive or evidence.get("instruction"))
                ),
                "retryable": not (review_budget_exhausted or review_deadlock),
                "fallback_allowed": False,
                "no_progress_block_count": evidence_block.get("count"),
                "latest_substantive_attempt": evidence_block.get(
                    "latest_substantive_attempt"
                ),
            }
            if review_deadlock:
                review_payload.update(
                    {
                        "error_type": "review_evidence_deadlock",
                        "terminal": True,
                    }
                )
            review_output = _json.dumps(review_payload, ensure_ascii=False)
            review_item["output"] = review_output
            review_item["status"] = "done"
            review_item["error"] = None
            _record_dbtl_tool_attempt(state, review_item)
            if review_deadlock:
                deadlock_memory = ensure_dbtl_memory(state)
                mark_todo_stopped(
                    deadlock_memory,
                    current_review_todo_id,
                    "review_evidence_deadlock",
                )
                exhausted_patch = mark_todo_failed_and_close_phase(
                    state,
                    todo_id=current_review_todo_id,
                    result=review_output,
                    validation_summary="review_evidence_deadlock",
                )
                exhausted_patch["dbtl_memory"] = deadlock_memory
            else:
                exhausted_patch = _close_exhausted_review_failure(
                    state,
                    result=review_output,
                    validation_summary=(
                        "iteration_budget_exhausted_after_missing_review_evidence"
                    ),
                )
            review_message = ToolMessage(
                content=review_output,
                tool_call_id=_tool_call_id(review_item),
                status="success",
            )
            last_step["status"] = "error" if exhausted_patch else "done"
            last_step["result_summary"] = (
                "Expert review blocked: missing runtime evidence "
                + ", ".join(missing)
            )
            logger.warning(
                "[tools_node] blocked expert review without runtime evidence "
                f"(todo={current_review_todo_id}, missing={missing})"
            )
            return {
                "messages": normal_messages + [review_message],
                "steps": steps,
                "dbtl_memory": state.get("dbtl_memory"),
                **breaker_patch,
                **_biosafety_patch(),
                **exhausted_patch,
            }

        if (
            trusted_v3_review_data is None
            and trusted_vector_review_payload is None
            and trusted_candidate_set_private is None
        ):
            review_input = attach_review_runtime_evidence(review_input, evidence)
        else:
            # Canonical resolver data and canonical vector review cards are
            # already hash-bound, with runtime proof checked separately. Do
            # not mutate the exact approval object shown to the expert.
            review_input = copy.deepcopy(review_input)
        review_item["input"] = review_input

        deferral_policy = (
            None
            if trusted_candidate_set_private is not None
            else _dbtl_review_deferral_state(state, review_input)
        )
        if deferral_policy:
            logger.info(
                "[tools_node] expert_review deferred by DBTL gate "
                f"(todo={deferral_policy.get('todo_id')}, "
                f"latest={deferral_policy.get('latest_status')}, "
                f"remaining={deferral_policy.get('remaining_iterations')})"
            )
            review_message = _defer_expert_review_run(review_item, deferral_policy)
            _record_dbtl_tool_attempt(state, review_item)
            all_messages = normal_messages + [review_message]
            last_step["status"] = "done"
            last_step["result_summary"] = "\n".join(
                _summarize_tool_run(run_item) for run_item in all_runs
            )
            return {
                "messages": all_messages,
                "steps": steps,
                "dbtl_memory": state.get("dbtl_memory"),
                **breaker_patch,
                **_biosafety_patch(),
            }

        # A hash-bound sequence identity is a new approval object.  It must
        # receive a real response for these exact reviewed bytes; the generic
        # same-(todo, review_type) reuse optimization cannot approve a revised
        # identity artifact.
        identity_approval_declared = sequence_identity_review_is_declared(review_input)
        review_type = str(review_input.get("review_type") or "").strip().lower()
        declared_selection_card, _declared_selection_error = (
            _validated_declared_skill_selection_card(
                review_input,
                allowed_skills=(
                    _todo_assigned_skills(current_review_todo) or None
                ),
            )
        )
        receipt_auto_approval = (
            _selected_identity_receipt_auto_approval(state, review_input)
            if identity_approval_declared and trusted_v3_review_data is not None
            else None
        )
        _reused_decision = (
            None
            # ``sequence_selection`` is a two-step protocol: first select a
            # candidate, then approve the exact hash-bound V3 identity built
            # from that selection.  Reusing the first response would skip the
            # resolver/materialization step and could approve different bytes.
            if identity_approval_declared
            or declared_selection_card is not None
            else _reuse_approved_review_decision(state, review_input)
        )
        if receipt_auto_approval is not None:
            # The candidate-set receipt is the one user decision for this
            # exact child.  Preserve the mode on the tool attempt so audit
            # history never mislabels this as a second human approval.
            expert_response = "approved"
            review_item["approval_mode"] = receipt_auto_approval["mode"]
            review_item["source_receipt_sha256"] = receipt_auto_approval[
                "source_receipt_sha256"
            ]
        elif _reused_decision is not None:
            expert_response = _reused_decision
        else:
            if vector_input_boundary:
                expert_response = _interrupt_vector_input_until_valid(
                    interrupt,
                    review_input,
                    owner_skills=(
                        _todo_assigned_skills(current_review_todo) or None
                    ),
                )
            else:
                interrupt_payload = (
                    copy.deepcopy(trusted_candidate_set_public)
                    if trusted_candidate_set_public is not None
                    else review_input
                )
                if trusted_vector_review_payload is not None:
                    # The marker is added only after the opaque digest has
                    # hydrated and passed every vector/runtime binding check.
                    # Generic model-authored cards have this reserved key
                    # removed by _sanitize_user_facing_review_payload.
                    interrupt_payload = copy.deepcopy(review_input)
                    interrupt_payload[TRUSTED_REVIEW_ARTIFACT_MARKER] = True
                expert_response = interrupt(interrupt_payload)
            review_item["human_review_consumed"] = True

        validated_skill_selection, skill_selection_response_error = (
            _validated_declared_skill_selection_response(
                expert_response,
                review_input,
                allowed_skills=(
                    _todo_assigned_skills(current_review_todo) or None
                ),
            )
            if declared_selection_card is not None
            else (None, None)
        )

        executor_review_response = (
            _vector_input_executor_visible_response(
                expert_response,
                review_input,
            )
            if vector_input_boundary
            else expert_response
        )
        vector_upload_route_patch = (
            _persist_verified_vector_upload_route(
                state,
                expert_response,
                review_input,
            )
            if vector_input_boundary
            else {}
        )
        review_output = (
            _json.dumps(executor_review_response, ensure_ascii=False)
            if isinstance(executor_review_response, dict)
            else str(executor_review_response)
        )
        # Approval can finish the Todo immediately; no additional model reasoning
        # is needed to interpret the review result.
        is_approved = _review_response_is_approved(
            expert_response,
            review_output,
            review_card=review_input,
        )
        if vector_input_boundary:
            # Input collection can never close the scientific phase, even if a
            # stale client submits an approval-like token.
            is_approved = False
        if declared_selection_card is not None:
            # A selectable-table boundary records reviewed producer facts; it
            # never acts as approval for the enclosing scientific phase.
            is_approved = False
        approved_vector_target: str | None = None
        if is_approved and review_type == "vector_frame_review":
            vector_target_error = None
            if not _vector_frame_review_artifacts_ready(
                evidence,
                todo=current_review_todo,
            ):
                vector_target_error = "vector_frame_runtime_artifacts_missing"
            else:
                approved_vector_target, vector_target_error = (
                    _approved_vector_frame_target(review_input, current_review_todo)
                )
            if vector_target_error:
                is_approved = False
                review_output = _json.dumps(
                    {
                        "status": "invalid_vector_frame_approval",
                        "tool": "request_expert_review",
                        "error_type": vector_target_error,
                        "review_type": "vector_frame_review",
                        "retryable": True,
                        "fallback_allowed": False,
                        "instruction": (
                            "Approve the one exact vector identified on the "
                            "hash-bound vector-frame review card. The approval "
                            "must not supply or replace the vector name."
                        ),
                    },
                    ensure_ascii=False,
                )
        confirmed_host_response = (
            validated_skill_selection.get("payload")
            if declared_selection_card is not None
            and validated_skill_selection is not None
            else expert_response
            if declared_selection_card is None
            else None
        )
        confirmed_host = confirmed_host_from_review_response(
            review_input,
            confirmed_host_response,
        )
        host_response_text = str(expert_response or "").strip().lower()
        host_response_is_feedback = host_response_text.startswith("feedback:")
        if (
            review_type == "host_confirmation"
            and not confirmed_host
            and not _review_response_is_cancel(
                expert_response,
                review_card=review_input,
            )
            and not host_response_is_feedback
        ):
            # A host gate is a semantic selection, not a generic approval.  A
            # forged/legacy approval or unsupported old option (for example
            # CHO/Sf9) must never close the phase without a concrete installed
            # optimizer-table id.
            is_approved = False
            review_output = _json.dumps(
                {
                    "status": "invalid_host_confirmation",
                    "tool": "request_expert_review",
                    "error_type": "explicit_host_selection_required",
                    "review_type": "host_confirmation",
                    "retryable": True,
                    "fallback_allowed": False,
                    "instruction": (
                        "Select one supported host/codon table from this exact "
                        "host_confirmation card; generic approval is not a host."
                    ),
                },
                ensure_ascii=False,
            )
        sequence_identity_todo = _todo_declares_sequence_selection(
            current_review_todo or {}
        )
        approval_closes_todo = is_approved and not vector_input_boundary and (
            declared_selection_card is None or identity_approval_declared
        ) and (
            not sequence_identity_todo or identity_approval_declared
        )

        if is_approved and identity_approval_declared:
            try:
                materialized = await _materialize_sequence_identity_review_approval(
                    review_input=review_input,
                    expert_response=expert_response,
                    approval_provenance=(
                        receipt_auto_approval["approval_provenance"]
                        if receipt_auto_approval is not None
                        else None
                    ),
                    session_id=str(session_id),
                    user_id=str(user_id),
                    workspace_root=str(state.get("workspace") or "/home/user/bucket"),
                )
                if materialized is None:  # pragma: no cover - declared path invariant
                    raise SequenceIdentityApprovalError(
                        "missing_identity_materialization",
                        "declared V3 identity produced no approval artifacts",
                    )
            except RunCancelled:
                raise
            except Exception as exc:
                error_code = (
                    exc.code
                    if isinstance(exc, SequenceIdentityApprovalError)
                    else "sequence_identity_approval_internal_error"
                )
                failure = {
                    "status": "error",
                    "tool": "request_expert_review",
                    "error_type": "sequence_identity_approval_materialization_failed",
                    "error_code": error_code,
                    "error": str(exc),
                    "review_type": "sequence_selection",
                    "review_response": expert_response,
                    "retryable": False,
                    "instruction": (
                        "The human approval was recorded, but the hash-bound identity "
                        "transition failed. Do not mark this todo done or use the pending "
                        "identity downstream. Rebuild a fresh pending identity/review payload."
                    ),
                }
                review_output = _json.dumps(failure, ensure_ascii=False)
                review_item["output"] = review_output
                review_item["status"] = "error"
                review_item["error"] = str(exc)
                _record_dbtl_tool_attempt(state, review_item)
                review_message = ToolMessage(
                    content=review_output,
                    tool_call_id=_tool_call_id(review_item),
                    status="error",
                )
                last_step["status"] = "error"
                last_step["result_summary"] = (
                    "Sequence identity approval materialization failed: " + str(exc)
                )
                logger.error(
                    "[tools_node] sequence identity approval materialization failed "
                    f"(todo={state.get('current_todo')}, code={error_code}): {exc}"
                )
                return {
                    "messages": normal_messages + [review_message],
                    "steps": steps,
                    "dbtl_memory": state.get("dbtl_memory"),
                    **breaker_patch,
                    **_biosafety_patch(),
                }

            review_output = _json.dumps(
                {
                    "status": "success",
                    "decision": "approved",
                    "review_type": "sequence_selection",
                    "review_response": expert_response,
                    "sequence_identity_approval": {
                        "approved_identity": materialized.approved_path,
                        "approved_identity_sha256": materialized.approved_sha256,
                        "approval_receipt": materialized.receipt_path,
                        "receipt_schema_version": materialized.receipt["schema_version"],
                    },
                    **(
                        {"approval_mode": receipt_auto_approval["mode"]}
                        if receipt_auto_approval is not None
                        else {}
                    ),
                },
                ensure_ascii=False,
            )
        elif validated_skill_selection is not None:
            review_output = _json.dumps(
                _skill_selection_recorded_payload(
                    expert_response,
                    validated_skill_selection,
                ),
                ensure_ascii=False,
            )
        elif declared_selection_card is not None:
            review_output = _json.dumps(
                _invalid_skill_selection_payload(
                    expert_response,
                    review_input,
                    skill_selection_response_error,
                ),
                ensure_ascii=False,
            )
        elif is_approved and sequence_identity_todo:
            # A Todo whose contract requires sequence identity can only close
            # after the exact V3 artifact is materialized above.  Generic
            # approval cards remain useful for collecting missing input, but
            # their response must never advance the workflow phase.
            review_output = _json.dumps(
                {
                    "status": "invalid_sequence_identity_stage_approval",
                    "tool": "request_expert_review",
                    "error_type": "missing_final_sequence_identity_approval",
                    "review_type": review_type,
                    "retryable": True,
                    "fallback_allowed": False,
                    "instruction": (
                        "This Todo requires a canonical sequence_identity.v3 "
                        "selection review. Resolve or collect the exact sequence, "
                        "then submit the latest trusted final identity review."
                    ),
                },
                ensure_ascii=False,
            )

        review_item["output"] = review_output
        review_item["status"] = "done"
        review_item["error"] = None
        _record_dbtl_tool_attempt(state, review_item)

        review_messages = [
            ToolMessage(content=review_output, tool_call_id=_tool_call_id(review_item))
        ]

        all_messages = normal_messages + review_messages

        last_step["status"] = "done"
        last_step["result_summary"] = "\n".join(
            _summarize_tool_run(run_item) for run_item in all_runs
        )

        if trusted_candidate_set_private is not None:
            candidate_receipt = (
                build_sequence_candidate_set_receipt(
                    todo=current_review_todo,
                    review_input=trusted_candidate_set_private,
                    review_response=expert_response,
                    validated_selection=validated_skill_selection,
                    review_tool_call_id=_tool_call_id(review_item),
                    artifact_bytes=trusted_candidate_set_bytes,
                )
                if validated_skill_selection is not None
                and trusted_candidate_set_bytes is not None
                else None
            )
            if candidate_receipt is None:
                last_step["result_summary"] = (
                    "Candidate-set selection was rejected by the byte-bound receipt gate."
                )
                return {
                    "messages": all_messages,
                    "steps": steps,
                    "dbtl_memory": state.get("dbtl_memory"),
                    **breaker_patch,
                    **_biosafety_patch(),
                }
            phase_patch = _close_sequence_candidate_control(
                state,
                receipt=candidate_receipt,
            )
            logger.info(
                "[tools_node] byte-bound sequence candidate set recorded → "
                f"closed control Todo {state.get('current_todo')}"
            )
            return {
                "messages": all_messages,
                "steps": steps,
                "dbtl_memory": state.get("dbtl_memory"),
                **phase_patch,
                **breaker_patch,
                **_biosafety_patch(),
            }

        panel_receipt = build_sequence_panel_selection_receipt(
            todo=current_review_todo,
            review_input=review_input,
            review_response=expert_response,
            validated_selection=validated_skill_selection,
            review_tool_call_id=_tool_call_id(review_item),
            artifact_bytes=panel_artifact_bytes,
        )
        if panel_receipt is not None:
            current_todo_id = state.get("current_todo")
            selected_count = len(panel_receipt["selected_candidates"])
            phase_patch = mark_todo_done_and_close_phase(
                state,
                todo_id=current_todo_id,
                result=f"Recorded {selected_count} sequence panel target(s).",
                validation_status="pass",
                validation_summary="contract-bound sequence panel selection recorded",
                selection_receipt=panel_receipt,
            )
            logger.info(
                "[tools_node] exact sequence-panel selection recorded → "
                f"closed control Todo {current_todo_id}"
            )
            return {
                "messages": all_messages,
                "steps": steps,
                "dbtl_memory": state.get("dbtl_memory"),
                **phase_patch,
                **breaker_patch,
                **_biosafety_patch(),
            }

        if confirmed_host:
            phase_patch = close_confirmed_host_phase(
                {**state, "steps": steps}
            )
            if phase_patch is None:  # pragma: no cover - guarded by exact review/todo binding
                raise RuntimeError(
                    "validated host selection did not bind to the active host todo"
                )
            logger.info(
                "[tools_node] explicit host selected → closed host phase "
                f"and propagated {confirmed_host} (todo={state.get('current_todo')})"
            )
            return {
                "messages": all_messages,
                "steps": steps,
                "dbtl_memory": state.get("dbtl_memory"),
                **phase_patch,
                **breaker_patch,
                **_biosafety_patch(),
            }

        # E-P3(a): an explicit "Cancel this stage" selection is a real cancellation,
        # not free-form feedback for the executor. Use the same finalization path as
        # biosafety_revoked: stop the Todo, close the phase, and cancel downstream Todos.
        if not is_approved and _review_response_is_cancel(
            expert_response,
            review_card=review_input,
        ):
            current_todo_id = state.get("current_todo")
            ensured_memory = ensure_dbtl_memory(state)
            mark_todo_stopped(
                ensured_memory, current_todo_id, "user_cancelled_review"
            )
            cancel_summary = (
                "The user cancelled this stage during review; the stage has been closed."
            )
            phase_patch = mark_todo_failed_and_close_phase(
                state,
                todo_id=current_todo_id,
                result=cancel_summary,
                validation_summary="user_cancelled_review",
            )
            logger.info(
                "[tools_node] expert_review CANCELLED by user → stopped stage "
                f"(todo={current_todo_id})"
            )
            return {
                "messages": all_messages,
                "steps": steps,
                "dbtl_memory": ensured_memory,
                **phase_patch,
                **breaker_patch,
                **_biosafety_patch(),
            }

        if approval_closes_todo:
            current_todo_id = state.get("current_todo")
            review_summary = review_input.get("summary", "") if isinstance(review_input, dict) else ""
            validation_status, validation_summary = _approved_review_validation_outcome(
                state,
                review_input,
            )
            if validation_status in {"fail", "error"}:
                # A human can accept a disclosed soft warning, but cannot turn
                # a failed scientific/runtime invariant into a successful
                # artifact.  Preserve the approval response for audit and close
                # the phase as failed so downstream dependencies cannot run.
                failure_summary = (
                    "Expert approval cannot override the latest hard validator "
                    f"outcome ({validation_status})."
                )
                phase_patch = mark_todo_failed_and_close_phase(
                    state,
                    todo_id=current_todo_id,
                    result=failure_summary,
                    validation_summary=validation_summary or failure_summary,
                )
                last_step["status"] = "error"
                last_step["result_summary"] = failure_summary
                logger.warning(
                    "[tools_node] expert approval rejected for hard validator "
                    f"outcome={validation_status} todo={current_todo_id}"
                )
                return {
                    "messages": all_messages,
                    "steps": steps,
                    "dbtl_memory": state.get("dbtl_memory"),
                    **phase_patch,
                    **breaker_patch,
                    **_biosafety_patch(),
                }

            # Stage 1/2 automation approvals must become independently
            # queryable, hash-bound review Runs before the ordinary browser
            # Todo is allowed to close.  Sync the builder outputs first so the
            # persistence boundary can re-read and verify the current R2 bytes;
            # the language model cannot author this receipt or its provenance.
            stage_review_materialization = None
            if review_type in {"sop_review", "device_sop_review"}:
                try:
                    from agent_worker.code_design_review_receipt import (
                        materialize_approved_stage_review,
                    )
                    from agent_worker.nodes.todo_agent import _auto_sync_workspace_files

                    workspace = str(state.get("workspace") or "")
                    if not workspace:
                        raise RuntimeError(
                            "stage review receipt requires an active workspace"
                        )
                    _cfg = config.get("configurable", {})
                    _sid = str(
                        _cfg.get("session_id") or _cfg.get("thread_id") or ""
                    )
                    _uid = str(_cfg.get("user_id") or "")
                    _rid = str(_cfg.get("run_id") or "")
                    await _auto_sync_workspace_files(workspace, _sid, _uid)
                    stage_review_materialization = (
                        await materialize_approved_stage_review(
                            review_type=review_type,
                            review_input=review_input,
                            parent_run_id=_rid,
                            session_id=_sid,
                            user_id=_uid,
                        )
                    )
                    if stage_review_materialization is None:
                        raise RuntimeError(
                            "approved stage review produced no persisted receipt"
                        )
                except RunCancelled:
                    raise
                except Exception as exc:
                    error_code = str(getattr(exc, "code", "") or "")
                    if not error_code:
                        error_code = "stage_review_receipt_persistence_failed"
                    failure = {
                        "status": "error",
                        "tool": "request_expert_review",
                        "error_type": "stage_review_receipt_persistence_failed",
                        "error_code": error_code,
                        "error": str(exc),
                        "review_type": review_type,
                        "retryable": False,
                        "fallback_allowed": False,
                        "instruction": (
                            "The approval was not applied because its immutable, "
                            "hash-bound review receipt could not be persisted. "
                            "Do not continue to a downstream automation stage."
                        ),
                    }
                    failure_output = _json.dumps(failure, ensure_ascii=False)
                    review_item["output"] = failure_output
                    review_item["status"] = "error"
                    review_item["error"] = str(exc)
                    last_step["status"] = "error"
                    last_step["result_summary"] = (
                        "Stage review receipt persistence failed: " + str(exc)
                    )
                    phase_patch = mark_todo_failed_and_close_phase(
                        state,
                        todo_id=current_todo_id,
                        result=failure,
                        validation_summary=error_code,
                    )
                    logger.error(
                        "[tools_node] fail-closed stage review receipt "
                        f"persistence error (todo={current_todo_id}, "
                        f"review_type={review_type}, code={error_code}): {exc}"
                    )
                    return {
                        "messages": normal_messages
                        + [
                            ToolMessage(
                                content=failure_output,
                                tool_call_id=_tool_call_id(review_item),
                                status="error",
                            )
                        ],
                        "steps": steps,
                        "dbtl_memory": state.get("dbtl_memory"),
                        **phase_patch,
                        **breaker_patch,
                        **_biosafety_patch(),
                    }
            phase_patch = mark_todo_done_and_close_phase(
                state,
                todo_id=current_todo_id,
                result=review_summary or "Expert approved",
                validation_status=validation_status,
                validation_summary=validation_summary,
            )

            if approved_vector_target:
                _persist_approved_vector_frame_target(
                    phase_patch,
                    todo_id=current_todo_id,
                    target_vector=approved_vector_target,
                    review_tool_call_id=_tool_call_id(review_item),
                )

            # Persist only artifact identities observed in successful runtime
            # output/review evidence.  This gives the next planner round an
            # exact path/hash/producer-instance lineage without inventing files
            # from the Todo's declarative expected_outputs list.
            verified_artifacts = list(
                (evidence.get("snapshot") or {}).get("verifiable_artifacts")
                or []
            )
            if verified_artifacts:
                for closed_todo in phase_patch.get("todos", []) or []:
                    if str(closed_todo.get("id") or "") != str(current_todo_id or ""):
                        continue
                    closed_context = (
                        dict(closed_todo.get("context"))
                        if isinstance(closed_todo.get("context"), dict)
                        else {}
                    )
                    workflow_instance_id = str(
                        closed_todo.get("workflow_instance_id")
                        or closed_context.get("workflow_instance_id")
                        or ""
                    ).strip()
                    lineage = []
                    for artifact in verified_artifacts:
                        if not isinstance(artifact, dict):
                            continue
                        record = dict(artifact)
                        if workflow_instance_id:
                            record["producer_workflow_instance_id"] = (
                                workflow_instance_id
                            )
                            record["workflow_instance_id"] = workflow_instance_id
                        record["review_type"] = review_type
                        record["review_tool_call_id"] = _tool_call_id(review_item)
                        lineage.append(record)
                    if lineage:
                        closed_context["produced_artifacts"] = lineage
                        closed_context["artifact_lineage"] = lineage
                        closed_todo["context"] = closed_context
                    break

            # E-P3(b): when approval accepts remaining soft warnings, record that
            # informed acceptance in the DBTL trace and on the Todo.
            accepted_warnings = _extract_soft_warnings(review_input)
            if accepted_warnings:
                ensured_memory = ensure_dbtl_memory(state)
                record_accepted_warnings(
                    ensured_memory, current_todo_id, accepted_warnings
                )
                for _todo in phase_patch.get("todos", []) or []:
                    if str(_todo.get("id")) == str(current_todo_id):
                        _todo["accepted_warnings"] = accepted_warnings
                        break
                logger.info(
                    "[tools_node] expert_review approved with "
                    f"{len(accepted_warnings)} soft warning(s) recorded as "
                    f"accepted (todo={current_todo_id})"
                )

            post_order_clarification = (
                _post_stage1_automation_profile_confirmation(review_input)
            )
            # AlphaTool migration: the flow ends at output_protocol.json. An approved
            # automation_build_review is terminal; no device-run stage follows.
            logger.info(f"[tools_node] expert_review approved → marked todo {current_todo_id} done, skipping LLM")

            # When approval bypasses the executor, this node performs the workspace
            # synchronization that would otherwise occur downstream.
            workspace = state.get("workspace", "")
            if workspace:
                try:
                    from agent_worker.nodes.todo_agent import _auto_sync_workspace_files
                    _cfg = config.get("configurable", {})
                    _sid = _cfg.get("session_id", "") or _cfg.get("thread_id", "")
                    _uid = _cfg.get("user_id", "")
                    logger.info(f"[tools_node] auto-sync workspace after approved: {workspace}")
                    await _auto_sync_workspace_files(workspace, _sid, _uid)
                except Exception as sync_err:
                    logger.warning(f"[tools_node] auto-sync failed: {sync_err}")

            result = {
                "messages": all_messages,
                "steps": steps,
                "dbtl_memory": state.get("dbtl_memory"),
                **phase_patch,
                **breaker_patch,
                **_biosafety_patch(),
            }
            if post_order_clarification:
                result["clarification"] = post_order_clarification
            return result

        current_review_todo = _current_todo(state)
        if vector_input_boundary:
            return {
                "messages": all_messages,
                "steps": steps,
                "dbtl_memory": state.get("dbtl_memory"),
                **vector_upload_route_patch,
                **breaker_patch,
                **_biosafety_patch(),
            }
        if _is_v9_review_todo(current_review_todo):
            phase_patch = _build_repair_todos_after_rejected_review(
                state,
                review_todo=current_review_todo or {},
                review_input=review_input,
                review_response=expert_response,
                review_output=review_output,
            )
            logger.info(
                "[tools_node] expert_review rejected → returned structured "
                "findings to the Planner and blocked same/future phases after "
                f"{state.get('current_todo')}"
            )
            return {
                "messages": all_messages,
                "steps": steps,
                "dbtl_memory": state.get("dbtl_memory"),
                **phase_patch,
                **breaker_patch,
                **_biosafety_patch(),
            }

        return {
            "messages": all_messages,
            "steps": steps,
            "dbtl_memory": state.get("dbtl_memory"),
            **breaker_patch,
            **_biosafety_patch(),
        }
    new_messages = []
    guidance_messages = []
    outcome_guidance_keys: set[tuple[str, str]] = set()
    summary_parts = []
    dependency_failures: dict[str, tuple[str, str]] = {}
    blocking_review_input = None
    agent_repair_guided = False
    vector_authority_route_patch: dict[str, Any] = {}
    sequence_candidate_patch: dict[str, Any] = {}

    for run_item in pending_runs:
        dependency_failures.update(
            _prior_dependency_failures(
                all_runs,
                before_index=tool_run_indexes[id(run_item)],
            )
        )
        dependency_failure = _failed_dependency_reason(run_item, dependency_failures)
        if dependency_failure:
            message = _skip_tool_run(run_item, dependency_failure)
            failure_reason = dependency_failure
        else:
            observation = await run_one_tool(run_item)
            message, failure_reason = _finalize_tool_run(
                run_item,
                observation,
                state=state,
            )
        _record_dbtl_tool_attempt(state, run_item)
        discovery_consumed, discovery_patch = (
            await _consume_initial_sequence_candidate_discovery(
                state,
                run_item=run_item,
                session_id=str(session_id),
                user_id=str(user_id),
            )
        )
        if discovery_consumed:
            sequence_candidate_patch = discovery_patch
            state["todos"] = discovery_patch.get("todos") or state.get("todos")
            current_todo_payload = _current_todo(state)
        route_patch = _freeze_autonomous_vector_authority_route(state)
        if route_patch:
            # Keep subsequent runs in the same ordered batch on the same
            # frozen authority route, and return the Todo patch so LangGraph
            # persists it for the resolver/builder/review checkpoints.
            vector_authority_route_patch = route_patch
            state["todos"] = route_patch["todos"]
            current_todo_payload = _current_todo(state)
            logger.info(
                "[tools_node] froze canonical autonomous vector authority "
                f"route (todo={state.get('current_todo')})"
            )
        new_messages.append(message)
        summary_parts.append(_summarize_tool_run(run_item))

        semantic_status = _dbtl_status_for_tool_run(run_item)
        if (
            semantic_status == "agent_recovery"
            and _vector_catalog_miss_requires_user_input(state, run_item)
        ):
            # No exact vector identity exists for a public resolver query. Do
            # not let the planner burn retries and then report a route
            # ambiguity; expose the producing Skill's exact-source card.
            semantic_status = "requires_input"
            boundary_patch = _persist_vector_source_user_boundary(state)
            if boundary_patch:
                vector_authority_route_patch = boundary_patch
                state["todos"] = boundary_patch["todos"]
                current_todo_payload = _current_todo(state)
            logger.info(
                "[tools_node] vector catalog miss has no exact vector identity; "
                "opening the user-owned vector source boundary "
                f"(todo={state.get('current_todo')})"
            )
        if discovery_consumed:
            # The resolver's ``requires_review`` outcome is an internal
            # discovery handoff. It has already been byte-validated and folded
            # into the cohort; never checkpoint or expose its per-target card.
            continue
        if sequence_panel_control_todo_is_valid(current_todo_payload):
            # The phase-free panel has a deterministic producer -> explicit
            # review route. Do not checkpoint a second generic tool-level
            # card; it would bypass that route and duplicate the boundary.
            continue
        if semantic_status == "agent_recovery" and blocking_review_input is None:
            status_payload = _find_status_payload(run_item.get("output")) or {}
            guidance_messages.append(
                _agent_vector_discovery_message(
                    state,
                    run_item,
                    status_payload,
                )
            )
            agent_repair_guided = True
            logger.info(
                "[tools_node] catalog miss routed to Agent-owned vector discovery "
                f"(todo={state.get('current_todo')})"
            )
            continue
        if (
            semantic_status in {"requires_input", "requires_review"}
            and blocking_review_input is None
        ):
            status_payload = _find_status_payload(run_item.get("output")) or {}
            if (
                semantic_status == "requires_input"
                and _requires_input_can_be_agent_recovered(
                    state=state,
                    run_item=run_item,
                    status_payload=status_payload,
                )
            ):
                logger.info(
                    "[tools_node] tool requires_input is agent-recoverable; "
                    f"looping back to executor (todo={state.get('current_todo')}, "
                    f"tool={run_item.get('name')})"
                )
                guidance_messages.append(
                    _agent_recovery_message(state, run_item, status_payload)
                )
                agent_repair_guided = True
            else:
                proposed_review_input = _blocking_tool_review_input(
                    state,
                    run_item,
                    semantic_status,
                )
                if proposed_review_input.get("_internal_repair_required") is True:
                    payload = {
                        "status": "invalid_skill_interaction_contract",
                        "decision_owner": "agent",
                        "retryable": True,
                        "fallback_allowed": False,
                        "error_type": (
                            (proposed_review_input.get("data") or {}).get(
                                "interaction_contract_error"
                            )
                            if isinstance(
                                proposed_review_input.get("data"), Mapping
                            )
                            else "missing_skill_interaction_declaration"
                        ),
                        "instruction": (
                            "Rerun the assigned skill producer so it emits a "
                            "valid interaction contract ID and exact path/SHA-256 "
                            "binding. Do not interrupt the user or invent "
                            "replacement controls or review copy."
                        ),
                    }
                    guidance_messages.append(
                        HumanMessage(content=_json.dumps(payload, ensure_ascii=False))
                    )
                    logger.warning(
                        "[tools_node] returned malformed skill interaction to "
                        "the executor without interrupting the user"
                    )
                    agent_repair_guided = True
                    continue
                producer_record = None
                if (
                    str(run_item.get("name") or "") == "run_command"
                    and isinstance(run_item.get("input"), dict)
                    and _canonical_vector_frame_review_builder_tokens(
                        run_item.get("input")
                    )
                    is not None
                ):
                    producer_record = _vector_frame_review_producer_record(
                        run_item.get("output")
                    )
                if producer_record is not None:
                    # This trusted producer has an explicit compact
                    # ``next_review`` ToolMessage. Return control to the
                    # executor so it calls request_expert_review and enters the
                    # ordinary runtime-evidence gate; the generic tool-level
                    # interrupt would bypass that gate and cannot close the
                    # vector Todo correctly.
                    logger.info(
                        "[tools_node] canonical vector review builder is ready; "
                        "returning opaque next_review to the executor"
                    )
                    continue
                selection_contract_error = _skill_selection_review_contract_error(
                    proposed_review_input,
                    allowed_skills=(
                        _todo_assigned_skills(current_todo_payload) or None
                    ),
                )
                selection_target_error = _sequence_candidate_review_target_error(
                    state,
                    proposed_review_input,
                )
                if selection_target_error is not None:
                    selection_contract_error = (
                        selection_target_error.code,
                        str(selection_target_error),
                    )
                if selection_contract_error:
                    payload = _malformed_skill_selection_review_payload(
                        selection_contract_error
                    )
                    guidance_messages.append(
                        HumanMessage(
                            content=_json.dumps(payload, ensure_ascii=False)
                        )
                    )
                    logger.warning(
                        "[tools_node] rejected malformed tool-authored Skill "
                        "review before checkpoint/interrupt "
                        f"(todo={state.get('current_todo')}, "
                        f"code={payload['error_code']})"
                    )
                else:
                    blocking_review_input = proposed_review_input

        outcome_transition = _recorded_skill_outcome_transition(run_item)
        outcome_guidance = _skill_outcome_guidance_message(run_item)
        if outcome_transition is not None and outcome_guidance is not None:
            transition_key = (
                str(outcome_transition.get("owner_skill") or ""),
                str(outcome_transition.get("id") or ""),
            )
            if transition_key not in outcome_guidance_keys:
                outcome_guidance_keys.add(transition_key)
                guidance_messages.append(outcome_guidance)

        if failure_reason:
            logger.warning(
                f"Tool {run_item['name']} failed semantically: {failure_reason}"
            )
            non_retryable_message = _non_retryable_tool_message(
                run_item,
                state=state,
                todo=current_todo_payload,
            )
            if non_retryable_message is not None:
                guidance_messages.append(non_retryable_message)
            _record_dependency_failure(
                dependency_failures, run_item, failure_reason
            )

    # OpenAI-compatible history requires every ToolMessage answering one
    # assistant tool-call batch to stay contiguous.  Runtime steering is
    # therefore appended only after all tool results in the batch.
    new_messages.extend(guidance_messages)

    last_step["status"] = (
        "running"
        if agent_repair_guided
        else "error"
        if any(r.get("status") == "error" for r in pending_runs)
        else "done"
    )
    last_step["result_summary"] = "\n".join(summary_parts)

    if sequence_candidate_patch:
        return {
            "messages": new_messages,
            "steps": steps,
            "dbtl_memory": state.get("dbtl_memory"),
            **sequence_candidate_patch,
            **breaker_patch,
            **_biosafety_patch(),
        }

    document_parse_summary = _document_parse_completion_summary(pending_runs)
    if (
        document_parse_summary
        and state.get("current_todo")
        and _should_auto_close_document_parse_todo(state)
    ):
        phase_patch = mark_todo_done_and_close_phase(
            state,
            todo_id=state.get("current_todo"),
            result=document_parse_summary,
            validation_status="unknown",
            validation_summary="MinerU parse bundle completed",
        )
        logger.info(
            "[tools_node] request_document_parse succeeded → marked todo "
            f"{state.get('current_todo')} done without sandbox follow-up"
        )
        return {
            "messages": new_messages,
            "steps": steps,
            "dbtl_memory": state.get("dbtl_memory"),
            **vector_authority_route_patch,
            **phase_patch,
            **breaker_patch,
            **_biosafety_patch(),
        }

    document_parse_failure = _document_parse_failure_summary(pending_runs)
    if document_parse_failure and state.get("current_todo"):
        phase_patch = mark_todo_failed_and_close_phase(
            state,
            todo_id=state.get("current_todo"),
            result=document_parse_failure,
            validation_summary="MinerU parse failed",
        )
        logger.info(
            "[tools_node] request_document_parse failed → marked todo "
            f"{state.get('current_todo')} failed without expert-review interrupt"
        )
        return {
            "messages": new_messages,
            "steps": steps,
            "dbtl_memory": state.get("dbtl_memory"),
            **vector_authority_route_patch,
            **phase_patch,
            **breaker_patch,
            **_biosafety_patch(),
        }

    # Stateful execution may write files incrementally, so sync after each tool
    # call rather than waiting for the todo to finish.
    _sync_tools = {"run_code", "run_command"}
    if any(r["name"] in _sync_tools for r in pending_runs):
        workspace = state.get("workspace", "")
        if workspace:
            try:
                from agent_worker.nodes.todo_agent import _auto_sync_workspace_files
                _cfg = config.get("configurable", {})
                _sid = _cfg.get("session_id", "") or _cfg.get("thread_id", "")
                _uid = _cfg.get("user_id", "")
                logger.info(f"[tools_node] per-call sync: workspace={workspace}")
                await _auto_sync_workspace_files(workspace, _sid, _uid)
            except Exception as sync_err:
                logger.warning(f"[tools_node] per-call sync failed: {sync_err}")

    correction_completion = _error_correction_build_completion(state, pending_runs)
    if correction_completion is not None and not blocking_review_input:
        completion_summary, produced_artifacts = correction_completion
        current_todo_id = state.get("current_todo")
        phase_patch = mark_todo_done_and_close_phase(
            state,
            todo_id=current_todo_id,
            result=completion_summary,
            validation_status="pass",
            validation_summary="runtime-bound error-correction plan produced",
        )
        for closed_todo in phase_patch.get("todos", []) or []:
            if str(closed_todo.get("id") or "") != str(current_todo_id or ""):
                continue
            closed_context = (
                dict(closed_todo.get("context"))
                if isinstance(closed_todo.get("context"), dict)
                else {}
            )
            workflow_instance_id = str(
                closed_todo.get("workflow_instance_id")
                or closed_context.get("workflow_instance_id")
                or ""
            ).strip()
            lineage = []
            for artifact in produced_artifacts:
                record = dict(artifact)
                if workflow_instance_id:
                    record["producer_workflow_instance_id"] = workflow_instance_id
                    record["workflow_instance_id"] = workflow_instance_id
                lineage.append(record)
            closed_context["produced_artifacts"] = lineage
            closed_context["artifact_lineage"] = lineage
            closed_todo["context"] = closed_context
            break
        last_step["result_summary"] = completion_summary
        logger.info(
            "[tools_node] deterministic error-correction artifact bound "
            f"→ marked todo {current_todo_id} done without expert review"
        )
        return {
            "messages": new_messages,
            "steps": steps,
            "dbtl_memory": state.get("dbtl_memory"),
            **vector_authority_route_patch,
            **phase_patch,
            **breaker_patch,
            **_biosafety_patch(),
        }

    if blocking_review_input:
        # The tool outputs are already terminal and may represent external
        # side effects.  Persist them first, then self-loop into the marker
        # branch at the top of tools_node where interrupt is the first action.
        last_step["_pending_tool_review"] = blocking_review_input
        last_step["status"] = "running"
        logger.info(
            "[tools_node] checkpointed tool-level review before interrupt "
            f"(todo={state.get('current_todo')}, "
            f"review_type={blocking_review_input.get('review_type')})"
        )

    return {
        "messages": new_messages,
        "steps": steps,
        "dbtl_memory": state.get("dbtl_memory"),
        **vector_authority_route_patch,
        **breaker_patch,
        **_biosafety_patch(),
    }


async def _deliver_to_alphatool_device(
    tool_input: Dict[str, Any],
    session_id: str,
    user_id: str,
) -> str:
    """Keep old checkpoints safe while physical device delivery is disabled.

    Do not read artifacts or honor model/user supplied endpoints here. The
    offline export build owns artifact validation; this compatibility tool is a
    side-effect-free terminal response.
    """
    from agent_worker.device_delivery import deliver_to_alphatool

    del tool_input, user_id
    result = await deliver_to_alphatool(session_id=session_id)
    return _json.dumps(result, ensure_ascii=False)


# C4 consecutive-tool-failure circuit breaker. Run 097 retried oligo-order 22
# times because the DBTL budget existed only in prompt guidance. A (todo, tool)
# pair now trips at the failure threshold: first return retryable=false, then mark
# the Todo failed and return it to the planner if the LLM calls again.
def _int_env_or(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "").strip() or default)
    except (TypeError, ValueError):
        logger.warning(f"[tools] invalid env {name}; using default {default}")
        return default


TOOL_CIRCUIT_BREAKER_THRESHOLD = _int_env_or("TOOL_CIRCUIT_BREAKER_THRESHOLD", 5)
_CIRCUIT_BREAKER_EXEMPT_TOOLS = {"request_expert_review"}
_MISSING_TOOL_INPUT = object()


def _tool_input_fingerprint(tool_input: Any) -> str:
    """Return a stable fingerprint for the effective JSON tool arguments."""

    effective_input = {} if tool_input is None else tool_input
    canonical = _json.dumps(
        effective_input,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return f"sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"


def _circuit_breaker_tail(
    state: AgentState,
    todo_id: str,
    tool_name: str,
    tool_input: Any = _MISSING_TOOL_INPUT,
) -> "tuple[int, str]":
    """Count consecutive tool failures and return the latest error summary.

    Uses DBTL attempts recorded after each tool execution. Break the chain on a
    success or non-failure, a cascading skip,
    a changed canonical tool_input fingerprint, or a different failure signature.
    Skill-declared recoveries are recorded as warnings before this counter runs,
    so this generic breaker never needs provider names or error-text exceptions.

    Omitting ``tool_input`` preserves legacy checkpoint and unit-test signature
    counting. Runtime callers must provide current input. Recompute fingerprints
    for old attempts that saved input; attempts with no input evidence do not
    contaminate a new parameter-bound chain.
    """
    memory = state.get("dbtl_memory") or {}
    attempts = (memory.get("attempts") or {}).get(str(todo_id)) or []
    failures = 0
    last_err = ""
    chain_signature: str | None = None
    current_input_fingerprint = (
        None
        if tool_input is _MISSING_TOOL_INPUT
        else _tool_input_fingerprint(tool_input)
    )
    for attempt in reversed(attempts):
        if str(attempt.get("tool_name") or "") != tool_name:
            break
        if current_input_fingerprint is not None:
            attempt_input_fingerprint = str(
                attempt.get("tool_input_fingerprint") or ""
            ).strip()
            if not attempt_input_fingerprint:
                if "tool_input" not in attempt:
                    break
                attempt_input_fingerprint = _tool_input_fingerprint(
                    attempt.get("tool_input")
                )
            if attempt_input_fingerprint != current_input_fingerprint:
                break
        summary = str(attempt.get("summary") or "")
        if summary.startswith("Skipped"):
            break
        if attempt.get("status") in ("fail", "error"):
            if (
                summary.startswith(("\u7194\u65ad：", "\u7194\u65ad\u5347\u7ea7："))
                or summary.startswith(("Circuit breaker:", "Circuit breaker escalation:"))
            ):
                # Count the breaker's block/escalate attempt without changing the
                # failure-signature chain; otherwise escalation could never trigger.
                failures += 1
                if not last_err:
                    last_err = summary[:300]
                continue
            signature = summary[:200]
            if chain_signature is None:
                chain_signature = signature
            elif signature != chain_signature:
                break
            failures += 1
            if not last_err:
                last_err = summary[:300]
        else:
            break
    return failures, last_err


def _circuit_breaker_action(failures: int) -> str:
    """Choose none, initial block, or Todo-failure escalation.

    The block attempt is recorded as an error, incrementing the count so another
    LLM attempt necessarily exceeds the threshold and escalates.
    """
    if failures > TOOL_CIRCUIT_BREAKER_THRESHOLD:
        return "escalate"
    if failures >= TOOL_CIRCUIT_BREAKER_THRESHOLD:
        return "block"
    return "none"


# C3 tool-argument validation layer. The executor uses structured output rather
# than native tool calling, so LangChain args_schema originally generated JSON
# schema without validating execution. Malformed LLM arguments then raised an
# unhelpful TypeError and caused repeated retries. Dispatch now validates and
# coerces types with args_schema, returning an actionable error on failure.

# Canonical examples for frequent tools; other examples derive from required fields.
_STATEFUL_TOOL_EXAMPLES: Dict[str, Dict[str, Any]] = {
    "run_command": {
        "command": (
            "python scripts/search_ena.py --query CONFIRMED_TARGET "
            "--output confirmed_target_results.json"
        )
    },
    "run_code": {"code": "import json\nprint('hello')", "language": "python"},
    "read_skill_file": {"skill_name": "uniprot-search", "file_name": "SKILL.md"},
    "inspect_workspace_file": {"path": "confirmed_target_candidates.json"},
    "download_file_from_server_to_sandbox": {
        "server_path": "confirmed_target_candidates.json"
    },
    "upload_file_from_sandbox_to_server": {
        "sandbox_path": "/home/user/bucket/confirmed_target_candidates.json"
    },
}


def _stateful_args_schema(tool_name: str):
    tool = stateful_tools_by_name.get(tool_name)
    return getattr(tool, "args_schema", None) if tool is not None else None


def _stateful_schema_summary(tool_name: str) -> Dict[str, str]:
    """Render args_schema as a compact field/type/requirement summary."""
    schema = _stateful_args_schema(tool_name)
    if schema is None:
        return {}
    summary: Dict[str, str] = {}
    try:
        fields = schema.model_fields
    except AttributeError:
        return {}
    for name, field in fields.items():
        ann = str(field.annotation).replace("typing.", "")
        if field.is_required():
            summary[name] = f"{ann} (required)"
        else:
            summary[name] = f"{ann} (optional; default {field.default!r})"
    return summary


def _coerce_numeric_fields(schema, tool_input: Dict[str, Any]) -> Dict[str, Any]:
    """Losslessly coerce numeric arguments that the LLM supplied as strings."""
    try:
        fields = schema.model_fields
    except AttributeError:
        return tool_input
    coerced = dict(tool_input)
    for name, field in fields.items():
        value = coerced.get(name)
        if not isinstance(value, str):
            continue
        ann = field.annotation
        candidates = getattr(ann, "__args__", None) or (ann,)
        stripped = value.strip()
        if int in candidates and re.fullmatch(r"[+-]?\d+", stripped):
            coerced[name] = int(stripped)
        elif float in candidates:
            try:
                coerced[name] = float(stripped)
            except ValueError:
                pass
    return coerced


def _validate_stateful_tool_input(
    tool_name: str, tool_input: Any
) -> "tuple[Dict[str, Any] | None, str | None]":
    """Validate before dispatch and return corrected input or structured error JSON.

    Tools without a schema pass through unchanged. Validation errors include
    expected_schema, an example, and retryable=true so the LLM can correct the
    call instead of retrying blindly.
    """
    schema = _stateful_args_schema(tool_name)
    if schema is None:
        return (tool_input if isinstance(tool_input, dict) else {}, None)
    candidate = tool_input if isinstance(tool_input, dict) else {}
    candidate = _coerce_numeric_fields(schema, candidate)
    try:
        schema.model_validate(candidate)
        # LangChain-generated schemas allow extra keys by default. Retain only
        # known fields after validation so malformed JSON-fragment keys cannot
        # reach handler(**tool_input) and raise TypeError.
        known = set(schema.model_fields.keys())
        unknown = [k for k in candidate if k not in known]
        if unknown:
            logger.warning(
                f"[tools] {tool_name}: dropped unknown tool_input keys: "
                f"{[str(k)[:40] for k in unknown[:5]]}"
            )
        return {k: v for k, v in candidate.items() if k in known}, None
    except ValidationError as exc:
        problems = []
        for err in exc.errors()[:5]:
            loc = ".".join(str(part) for part in err.get("loc", ()))
            problems.append(f"{loc or '(root)'}: {err.get('msg', 'invalid')}")
        example = _STATEFUL_TOOL_EXAMPLES.get(tool_name)
        if example is None:
            try:
                example = {
                    name: ("<string>" if "str" in str(field.annotation) else None)
                    for name, field in schema.model_fields.items()
                    if field.is_required()
                }
            except Exception:
                example = {}
        payload = {
            "status": "error",
            "tool": tool_name,
            "error_contract": "stateful_tool_input_validation.v1",
            "error": f"Invalid tool arguments: {'; '.join(problems)[:400]}",
            "expected_schema": _stateful_schema_summary(tool_name),
            "example": example,
            "retryable": True,
            "hint": (
                "For example: {\"command\": \"cat > /home/user/bucket/inspect.py <<'PYEOF'\\n...script...\\nPYEOF\\npython3 /home/user/bucket/inspect.py\"}. "
                "Do not repeat the same malformed call — fix arguments per expected_schema. "
                "Common root cause: multi-line code embedded in JSON loses fields when quotes/braces "
                "are mis-escaped. Rule: keep run_code payloads short; for multi-line scripts write a "
                "file first via run_command (heredoc) then execute it."
            ),
        }
        return None, _json.dumps(payload, ensure_ascii=False)


async def _invoke_stateful_tool(
    tool_name: str,
    tool_input: Dict[str, Any],
    session_id: str,
    user_id: str = "",
    run_id: str = "",
    *,
    execution_state: Mapping[str, Any] | None = None,
) -> Any:
    """Invoke a stateful tool through the session-level sandbox manager."""
    from agent_worker.document_comparison_preparation import bound_comparison_sources
    from agent_worker.document_request_guard import document_guard_required, exposed_legacy_outputs, require_protected_reader
    config={"configurable":{"user_id":user_id,"session_id":session_id,"run_id":run_id}}
    try:
        if await document_guard_required(execution_state,config,tool_name=tool_name,tool_input=tool_input):
            if exposed_legacy_outputs(execution_state):
                raise ValueError("unsafe_legacy_record_comparison")
            require_protected_reader(execution_state,config,tool_name,tool_input)
        comparison = bound_comparison_sources(execution_state, user_id, session_id, run_id)
    except (ValueError,RuntimeError):
        return _json.dumps({"status":"failed","error_code":"document_comparison_binding_mismatch","retryable":False,"fallback_allowed":False})
    if comparison is not None and (
        tool_name not in {"inspect_uploaded_inputs","read_uploaded_input_facts","read_skill_file"}
        or (tool_name == "read_skill_file" and tool_input.get("skill_name") != "uploaded-input-inspection")
    ):
        return _json.dumps({"status":"failed","error_code":"document_comparison_tool_outside_scope","retryable":False,"fallback_allowed":False})
    if tool_name == "inspect_uploaded_inputs":
        from agent_worker.readonly_json_inspection import InspectionBindingError, approved_json_sources, bind_inspection_input
        try:
            sources = list(comparison) if comparison is not None else approved_json_sources(execution_state, requested_paths=tool_input.get("paths"))
            if sources:
                tool_input = bind_inspection_input(tool_input, sources)
        except InspectionBindingError as exc:
            if comparison is not None:
                return _json.dumps({"status":"failed","error_code":"document_comparison_binding_mismatch","retryable":False,"fallback_allowed":False})
            return _json.dumps({"status": "failed", "error_code": "json_inspection_binding_mismatch",
                                "error": str(exc), "retryable": True, "fallback_allowed": False})
    # C3: reject malformed input before it enters the sandbox or raises TypeError.
    validated_input, input_error = _validate_stateful_tool_input(tool_name, tool_input)
    if input_error is not None:
        if comparison is not None:
            return _json.dumps({"status":"failed","error_code":"invalid_document_comparison_input","retryable":False,"fallback_allowed":False})
        logger.warning(
            f"[tools] stateful tool {tool_name} rejected malformed input: "
            f"{_json.dumps(tool_input, ensure_ascii=False, default=str)[:300]}"
        )
        return input_error
    tool_input = validated_input

    if tool_name == "inspect_workspace_file":
        return await _inspect_workspace_file(tool_input, session_id, user_id)
    if tool_name == "inspect_uploaded_inputs":
        return await _inspect_uploaded_inputs(tool_input, session_id, user_id, run_id=run_id, execution_state=execution_state)
    if tool_name == "read_uploaded_input_facts":
        from agent_worker.uploaded_input_facts_io import read_uploaded_facts
        return await read_uploaded_facts(tool_input, user_id=user_id, session_id=session_id, run_id=run_id, state=execution_state)
    if tool_name == "request_document_parse":
        return await _request_document_parse(tool_input, session_id, user_id)
    if tool_name == "read_document_parse_file":
        return await _read_document_parse_file(tool_input, session_id, user_id)
    if tool_name == "deliver_to_alphatool_device":
        return await _deliver_to_alphatool_device(tool_input, session_id, user_id)

    if tool_name == "read_skill_file":
        return skill_manager.read_skill_file_content(
            tool_input.get("skill_name"),
            tool_input.get("file_name", "SKILL.md"),
        )

    manager = await sandbox_manager.get_or_create_manager(session_id, user_id)

    if not manager.is_running():
        logger.info(f"Sandbox lazy initializing for session {session_id}...")
        sandbox_id = await asyncio.to_thread(manager.ensure_sandbox)
        if sandbox_id:
            await sandbox_manager.persist_sandbox_id(session_id, sandbox_id)

    handler = getattr(manager, tool_name, None)
    if handler is None:
        raise RuntimeError(
            f"Stateful tool '{tool_name}' is not implemented on e2b_manager."
        )

    if asyncio.iscoroutinefunction(handler):
        result = await handler(**tool_input)
    else:
        # Long-running commands may emit no events for minutes and make the UI
        # appear stalled. While sandbox tools execute in a background thread,
        # emit periodic heartbeats so the frontend retains a visible liveness signal.
        if run_id and tool_name in {"run_command", "run_code"}:
            result = await _run_with_heartbeat(
                lambda: asyncio.to_thread(handler, **tool_input),
                run_id=run_id,
                tool_name=tool_name,
            )
        else:
            result = await asyncio.to_thread(handler, **tool_input)

    if tool_name == "upload_file_from_sandbox_to_server":
        await _register_uploaded_workspace_artifact(
            result,
            tool_input=tool_input,
            session_id=session_id,
            user_id=user_id,
        )

    # Successful invocations refresh the idle-reaper timestamp.
    await sandbox_manager.update_last_active(session_id)
    return result


async def _run_with_heartbeat(work_factory, *, run_id: str, tool_name: str) -> Any:
    """Run an awaitable while emitting periodic heartbeats for UI liveness.

    ``work_factory`` is a zero-arg callable returning the awaitable to run (a
    long, blocking sandbox call wrapped in ``asyncio.to_thread``). While it is
    in flight we emit a heartbeat every ``SANDBOX_COMMAND_HEARTBEAT_SECONDS``
    so the frontend keeps showing progress instead of a frozen screen. The
    heartbeat loop is best-effort and never affects the tool result.
    """
    try:
        from infra.config import settings

        interval = max(1, int(settings.SANDBOX_COMMAND_HEARTBEAT_SECONDS))
    except Exception:
        interval = 20

    from agent_worker.event_producer import EventProducer

    producer = EventProducer(run_id)
    # Keep post-resume ordering monotonic so heartbeats never trip the
    # reconnect dedup filter; best-effort.
    try:
        await producer.seed_seq_from_stream()
    except Exception:
        pass

    work_task = asyncio.ensure_future(work_factory())

    async def _heartbeat_loop() -> None:
        while True:
            await asyncio.sleep(interval)
            try:
                await producer.emit(
                    "heartbeat",
                    {"tool": {"name": tool_name}, "note": "long_running_tool"},
                )
            except Exception as hb_err:  # pragma: no cover - liveness only
                logger.debug(f"heartbeat emit failed for run {run_id}: {hb_err}")

    hb_task = asyncio.ensure_future(_heartbeat_loop())
    try:
        return await work_task
    finally:
        hb_task.cancel()
        try:
            await hb_task
        except (asyncio.CancelledError, Exception):
            pass


def _session_relative_key(path: str, *, user_id: str, session_id: str) -> str:
    key = str(path or "").strip()
    for prefix in ("/home/user/bucket/", "/home/gem/bucket/"):
        if key.startswith(prefix):
            key = key[len(prefix):]
            break
    key = key.lstrip("/")
    full_prefix = f"{user_id}/{session_id}/"
    if key.startswith(full_prefix):
        key = key[len(full_prefix):]
    return key


def _session_storage_key(path: str, *, user_id: str, session_id: str) -> str:
    relative_key = _session_relative_key(path, user_id=user_id, session_id=session_id)
    return f"{user_id}/{session_id}/{relative_key}"


_GENERATED_INVENTORY_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _verified_upload_relative_key(
    path: Any,
    *,
    user_id: str,
    session_id: str,
) -> str | None:
    """Return one safe, current-session ``uploads/...`` relative key.

    Absolute sandbox mount paths are supported because that is the stateful
    tool's documented input form. Other absolute paths, foreign session
    prefixes, traversal segments, NULs, and backslash-shaped paths fail closed
    before any database or object-store access.
    """

    raw = str(path or "").strip()
    if not raw or "\x00" in raw or "\\" in raw:
        return None
    if raw.startswith("/") and not raw.startswith(
        ("/home/user/bucket/", "/home/gem/bucket/")
    ):
        return None
    relative = _session_relative_key(raw, user_id=user_id, session_id=session_id)
    parts = PurePosixPath(relative).parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        return None
    normalized = normalize_workspace_relative_path(relative)
    if (
        not normalized
        or normalized != relative
        or not normalized.startswith("uploads/")
        or PurePosixPath(normalized).name in {"", "uploads"}
    ):
        return None
    return normalized


def _safe_input_inventory_relative_key(path: Any) -> str | None:
    """Validate the narrow generated namespace used by InputInventory JSON.

    ``input_inventory.json`` remains the compatibility default. Custom paths
    are permitted only below ``generated/``. This prevents a model-controlled
    ``inventory_path`` from overwriting immutable uploads or unrelated workflow
    outputs before artifact persistence can reject the metadata mutation.
    """

    raw = str(path or "").strip() or "input_inventory.json"
    if (
        len(raw) > 512
        or "\x00" in raw
        or "\\" in raw
        or raw.startswith("/")
    ):
        return None
    parts = PurePosixPath(raw).parts
    if not parts or any(
        part in {"", ".", ".."}
        or _GENERATED_INVENTORY_SEGMENT_RE.fullmatch(part) is None
        for part in parts
    ):
        return None
    normalized = normalize_workspace_relative_path(raw)
    if not normalized or normalized != raw or not normalized.endswith(".json"):
        return None
    if normalized == "input_inventory.json":
        return normalized
    if normalized.startswith("generated/") and len(parts) >= 2:
        return normalized
    return None


def _object_store_error_is_missing(exc: Exception) -> bool:
    """Recognize a missing object without exposing provider exception text."""

    if isinstance(exc, FileNotFoundError):
        return True
    response = getattr(exc, "response", None)
    response = response if isinstance(response, Mapping) else {}
    error = response.get("Error")
    error = error if isinstance(error, Mapping) else {}
    metadata = response.get("ResponseMetadata")
    metadata = metadata if isinstance(metadata, Mapping) else {}
    code = str(error.get("Code") or metadata.get("HTTPStatusCode") or "").strip()
    return code.lower() in {"404", "nosuchkey", "notfound", "no_such_key"}


async def _register_uploaded_workspace_artifact(
    result: Any,
    *,
    tool_input: Dict[str, Any],
    session_id: str,
    user_id: str,
) -> None:
    """Register explicit sandbox uploads immediately after object storage write."""

    marker = "File uploaded to storage:"
    text = str(result or "")
    if marker not in text:
        return
    storage_key = text.split(marker, 1)[1].strip().splitlines()[0].strip()
    if not storage_key:
        return
    try:
        from infra.artifact_repo import (
            R2ObjectMeta,
            attach_object_sha256,
            upsert_session_artifact,
        )
        from infra.config import settings
        from infra.database import async_session
        from infra.r2_client import get_r2_client

        storage_client = get_r2_client()
        meta: dict[str, Any] = {}
        try:
            meta = await asyncio.to_thread(
                storage_client.head_object,
                Bucket=settings.R2_GLOBAL_BUCKET,
                Key=storage_key,
            )
        except Exception as meta_exc:
            logger.debug(f"Could not read uploaded artifact metadata: {meta_exc}")

        session_uuid = uuid.UUID(str(session_id))
        file_name = PurePosixPath(
            _session_relative_key(storage_key, user_id=user_id, session_id=session_id)
        ).name
        if not file_name:
            file_name = PurePosixPath(str(tool_input.get("sandbox_path") or "")).name
        object_meta = R2ObjectMeta(
            key=storage_key,
            size_bytes=int(meta.get("ContentLength") or 0),
            etag=str(meta.get("ETag") or "").strip('"') or None,
            content_type=(
                meta.get("ContentType") or mimetypes.guess_type(file_name)[0]
            ),
        )
        # ETag is commonly an MD5 (and is a multipart composite for larger
        # uploads), so it must never be exposed as an artifact SHA-256.
        hashed_meta = await asyncio.to_thread(
            attach_object_sha256,
            [object_meta],
            client=storage_client,
        )
        checksum = hashed_meta[0].sha256
        if not checksum:
            raise RuntimeError("uploaded workspace artifact has no SHA-256")
        async with async_session() as db:
            await upsert_session_artifact(
                db,
                session_id=session_uuid,
                storage_key=storage_key,
                file_name=file_name,
                content_type=(
                    meta.get("ContentType")
                    or mimetypes.guess_type(file_name)[0]
                ),
                size_bytes=meta.get("ContentLength"),
                checksum=checksum,
                source_tool="upload_file_from_sandbox_to_server",
            )
            await db.commit()
    except Exception as exc:
        logger.warning(f"Failed to register uploaded workspace artifact: {exc}")


async def _inspect_workspace_file(
    tool_input: Dict[str, Any],
    session_id: str,
    user_id: str,
) -> str:
    """Read a bounded evidence summary for a current-session workspace file."""

    path = normalize_workspace_relative_path(tool_input.get("path"))
    if not path:
        return _json.dumps(
            {"status": "error", "error": "path is required"},
            ensure_ascii=False,
        )

    try:
        max_bytes = int(tool_input.get("max_bytes") or 1_000_000)
    except (TypeError, ValueError):
        max_bytes = 1_000_000

    evidence = await asyncio.to_thread(
        inspect_workspace_file_evidence,
        user_id,
        session_id,
        path,
        max_bytes=max_bytes,
    )
    return _json.dumps(evidence, ensure_ascii=False, indent=2)


async def _inspect_uploaded_inputs(
    tool_input: Dict[str, Any],
    session_id: str,
    user_id: str,
    *,
    run_id: str = "",
    execution_state: Mapping[str, Any] | None = None,
) -> str:
    """Parse uploaded files into InputInventory without exposing storage URLs."""

    from agent_worker.input_inventory_parser import MAX_JSON_INPUT_BYTES, UploadedInputBytes, parse_uploaded_inputs
    from agent_worker.document_comparison_preparation import bound_comparison_sources
    from agent_worker.document_inventory_projection import context_assignments, project_document_inventory
    from contracts.input_inventory import UploadedFileKind
    from agent_worker.uploaded_input_semantics import (
        UploadedInputSemanticError,
        load_uploaded_input_semantic_contract,
        materialize_semantic_inventory,
        semantic_contract_ref,
    )
    from agent_worker.workspace_artifacts import (
        load_current_user_upload_provenance,
        verify_persisted_user_upload_bytes,
    )
    from infra.artifact_repo import upsert_session_artifact
    from infra.config import settings
    from infra.database import async_session
    from infra.r2_client import get_r2_client
    from uuid import UUID

    try:
        comparison = bound_comparison_sources(execution_state, user_id, session_id, run_id)
    except (ValueError,RuntimeError):
        return _json.dumps({"status":"failed","error_code":"document_comparison_binding_mismatch","retryable":False,"fallback_allowed":False})

    if not session_id or not user_id:
        return _json.dumps(
            {
                "status": "failed",
                "error": "current user/session is required",
                "retryable": False,
                "fallback_allowed": False,
            },
            ensure_ascii=False,
        )

    inventory_relative_key = _safe_input_inventory_relative_key(
        tool_input.get("inventory_path")
    )
    if inventory_relative_key is None:
        return _json.dumps(
            {
                "status": "failed",
                "error": "inventory_path must be input_inventory.json or a safe generated/*.json path",
                "error_code": "unsafe_inventory_path",
                "retryable": False,
                "fallback_allowed": False,
            },
            ensure_ascii=False,
        )

    raw_paths = tool_input.get("paths") or tool_input.get("source_keys") or []
    if isinstance(raw_paths, str):
        raw_paths = [raw_paths]
    requested_paths = [str(path).strip() for path in raw_paths if str(path).strip()]
    if not requested_paths:
        return _json.dumps(
            {
                "status": "failed",
                "error": "paths is required",
                "retryable": False,
                "fallback_allowed": False,
            },
            ensure_ascii=False,
        )

    paths: list[str] = []
    invalid_paths: list[str] = []
    for path in requested_paths:
        relative_key = _verified_upload_relative_key(
            path,
            user_id=user_id,
            session_id=session_id,
        )
        if relative_key is None:
            invalid_paths.append(path)
            continue
        if relative_key not in paths:
            paths.append(relative_key)
    if comparison is not None and (invalid_paths or len(requested_paths) != len(comparison) or set(paths) != set(comparison)):
        return _json.dumps({"status":"failed","error_code":"document_comparison_binding_mismatch","retryable":False,"fallback_allowed":False})
    if invalid_paths:
        return _json.dumps(
            {
                "status": "failed",
                "error": "all paths must be safe uploads/... keys owned by the current session",
                "error_code": "unsafe_uploaded_input_path",
                "errors": [
                    {"path": path, "reason": "unsafe_or_foreign_upload_path"}
                    for path in invalid_paths
                ],
                "retryable": False,
                "fallback_allowed": False,
            },
            ensure_ascii=False,
        )

    storage_keys = [
        _session_storage_key(path, user_id=user_id, session_id=session_id)
        for path in paths
    ]
    provenance = await load_current_user_upload_provenance(
        user_id,
        session_id,
        storage_keys,
    )
    provenance_errors: list[dict[str, str]] = []
    for path, storage_key in zip(paths, storage_keys, strict=True):
        state = provenance.get(storage_key) or {}
        if state.get("status") != "trusted" or state.get("artifact") is None:
            provenance_errors.append(
                {
                    "path": path,
                    "reason": str(state.get("reason") or "upload_metadata_missing"),
                }
            )
    if provenance_errors:
        return _json.dumps(
            {
                "status": "failed",
                "error": "uploaded input provenance verification failed",
                "error_code": "untrusted_uploaded_input",
                "errors": provenance_errors,
                "retryable": False,
                "fallback_allowed": False,
            },
            ensure_ascii=False,
        )

    # A legacy run has no request guard. Check the independent session registry after
    # path/ownership validation and before fetching even the first source body.
    from agent_worker.document_request_guard import document_guard_required, exposed_legacy_outputs, require_protected_reader
    cfg={"configurable":{"user_id":user_id,"session_id":session_id,"run_id":run_id}}
    if await document_guard_required(execution_state,cfg,tool_name="inspect_uploaded_inputs",tool_input=tool_input):
        try:
            if exposed_legacy_outputs(execution_state):
                raise ValueError("unsafe_legacy_record_comparison")
            require_protected_reader(execution_state,cfg,"inspect_uploaded_inputs",tool_input)
        except (ValueError,RuntimeError):
            return _json.dumps({"status":"failed","error_code":"document_comparison_binding_mismatch","retryable":False,"fallback_allowed":False})
    s3 = get_r2_client()
    files: list[UploadedInputBytes] = []
    errors: list[dict[str, str]] = []
    for relative_key, storage_key in zip(paths, storage_keys, strict=True):
        is_json = PurePosixPath(relative_key).suffix.lower() == ".json"
        try:
            response = await asyncio.to_thread(
                s3.get_object,
                Bucket=settings.R2_GLOBAL_BUCKET,
                Key=storage_key,
            )
            body = response["Body"]
            try:
                if is_json or comparison is not None:
                    data = await asyncio.to_thread(body.read, MAX_JSON_INPUT_BYTES + 1)
                else:
                    data = await asyncio.to_thread(body.read)
            finally:
                close = getattr(body, "close", None)
                if callable(close):
                    await asyncio.to_thread(close)
        except Exception:
            errors.append(
                {
                    "path": relative_key,
                    "reason": "object_read_failed",
                }
            )
            continue
        if comparison is not None and len(data) > MAX_JSON_INPUT_BYTES:
            return _json.dumps({"status":"failed","error_code":"document_comparison_size_limit","retryable":False,"fallback_allowed":False})
        if is_json and len(data) > MAX_JSON_INPUT_BYTES:
            return _json.dumps({
                "status": "failed", "error_code": "uploaded_json_size_limit",
                "error": f"{relative_key} exceeds the {MAX_JSON_INPUT_BYTES}-byte JSON inspection limit",
                "retryable": False, "fallback_allowed": False,
            })
        observed_sha256 = "sha256:" + hashlib.sha256(data).hexdigest()
        if comparison is not None and observed_sha256 != comparison[relative_key]:
            return _json.dumps({"status":"failed","error_code":"document_comparison_source_digest_changed","retryable":False,"fallback_allowed":False})
        artifact_row = provenance[storage_key]["artifact"]
        if not verify_persisted_user_upload_bytes(
            storage_key,
            relative_path=relative_key,
            object_size_bytes=len(data),
            object_sha256=observed_sha256,
            artifact_row=artifact_row,
        ):
            errors.append(
                {
                    "path": relative_key,
                    "reason": "upload_bytes_provenance_mismatch",
                }
            )
            continue
        files.append(
            UploadedInputBytes(
                source_key=relative_key,
                file_name=PurePosixPath(relative_key).name,
                data=data,
                content_type=response.get("ContentType"),
                sha256=observed_sha256,
            )
        )

    if errors or len(files) != len(paths):
        return _json.dumps(
            {
                "status": "failed",
                "error": "uploaded input byte provenance verification failed",
                "error_code": "uploaded_input_bytes_unverified",
                "errors": errors,
                "retryable": False,
                "fallback_allowed": False,
            },
            ensure_ascii=False,
        )

    from agent_worker.uploaded_input_facts import UploadedFactsError, scope_binding
    from agent_worker.uploaded_input_facts_io import validated_structural_snapshot

    contract_ref = semantic_contract_ref()
    inventory = parse_uploaded_inputs(
        files,
        session_id=session_id,
        user_id=user_id,
        producer_binding=contract_ref,
    )
    if comparison is not None:
        try:
            project_document_inventory(inventory, comparison)
        except (TypeError, ValueError, KeyError):
            return _json.dumps({"status":"failed","error_code":"invalid_document_comparison_projection","retryable":False,"fallback_allowed":False})
    for file in inventory.uploaded_files:
        if file.file_kind == UploadedFileKind.JSON and file.errors:
            reason = file.errors[0]
            return _json.dumps({
                "status": "failed",
                "error_code": reason if reason.startswith("uploaded_json_") else "uploaded_json_invalid",
                "error": f"Could not inspect JSON document {file.source_key}",
                "retryable": False, "fallback_allowed": False,
            })
    raw_semantic_assignments = tool_input.get("semantic_assignments")
    scope = scope_binding(user_id, session_id, run_id, str((execution_state or {}).get("current_todo") or ""))
    inventory.metadata["inspection_scope"] = scope
    if raw_semantic_assignments is None and execution_state and comparison is None:
        from agent_worker.readonly_json_inspection import json_document_analysis_plan
        from agent_worker.uploaded_input_facts import JSON_RECORD_LAYOUT

        todos = execution_state.get("todos") or []
        current = next((todo for todo in todos if todo.get("id") == scope["todo_id"]), {})
        if (all(f.file_kind == UploadedFileKind.JSON for f in inventory.uploaded_files)
                and json_document_analysis_plan(execution_state, todos, current)):
            inventory.metadata["json_page_layout"] = JSON_RECORD_LAYOUT
    if raw_semantic_assignments is not None:
        try:
            # Procedure vs invariant, scoped to the exact family that needs it.
            # Full page coverage stays required for a document COMPARISON task
            # (comparison is not None) and for JSON-document inspection, where
            # reading every record is part of the task's own correctness and is
            # enforced by its own tests. It is dropped ONLY for a pure sequence
            # upload (FASTA/protein), the gene-assembly upload->design family:
            # there the request already names the target, so forcing a
            # mid-capability model to brute-force every facts page is a
            # *procedure*, not an invariant (that forced loop stalled/crashed
            # T02-class tasks). Integrity is unaffected regardless of coverage:
            # the source-trust/bytes-hash check above and
            # materialize_semantic_inventory's fact-grounding + contract binding
            # below reject any forged, stale, or non-current assignment.
            _requires_full_coverage = comparison is not None or any(
                file.file_kind == UploadedFileKind.JSON
                for file in inventory.uploaded_files
            )
            inventory = await validated_structural_snapshot(
                path=inventory_relative_key, checksum=None, user_id=user_id,
                session_id=session_id, run_id=run_id, state=execution_state,
                require_reads=_requires_full_coverage, expected_sources=set(paths),
            )
            if comparison is not None:
                raw_semantic_assignments = context_assignments(inventory, raw_semantic_assignments)
            inventory = materialize_semantic_inventory(
                inventory,
                raw_semantic_assignments,
            )
        except (UploadedInputSemanticError, ValidationError, ValueError) as exc:
            if comparison is not None:
                code = ("incomplete_document_comparison_reads"
                        if isinstance(exc, UploadedFactsError) and str(exc) == "uploaded_structural_facts_not_fully_read"
                        else "invalid_document_comparison_context")
                return _json.dumps({"status":"invalid_semantic_assignments","error_code":code,
                                    "retryable":True,"fallback_allowed":False})
            return _json.dumps(
                {
                    "status": "invalid_semantic_assignments",
                    "error": str(exc),
                    "error_code": str(exc) if isinstance(exc, UploadedFactsError) else "invalid_semantic_assignment_contract",
                    "semantic_contract": load_uploaded_input_semantic_contract(),
                    # A snapshot verification error may leave the local pre-validation
                    # parse in this variable, including unprojected source bodies.
                    **({} if isinstance(exc, UploadedFactsError) else {"structural_inventory": inventory.model_dump(mode="json")}),
                    "retryable": True,
                    "fallback_allowed": False,
                },
                ensure_ascii=False,
            )
    inventory_payload = inventory.model_dump(mode="json")

    inventory_storage_key = _session_storage_key(
        inventory_relative_key,
        user_id=user_id,
        session_id=session_id,
    )
    inventory_bytes = _json.dumps(
        inventory_payload,
        ensure_ascii=False,
        indent=2,
    ).encode("utf-8")
    inventory_checksum = "sha256:" + hashlib.sha256(inventory_bytes).hexdigest()
    from agent_worker.uploaded_input_facts_io import MAX_SNAPSHOT_BYTES
    if len(inventory_bytes) > MAX_SNAPSHOT_BYTES:
        return _json.dumps({"status": "failed", "error_code": "input_inventory_exceeds_read_limit", "retryable": False, "fallback_allowed": False})

    # Object storage and Postgres cannot share one transaction. Preserve the
    # prior generated object (if any) so a failed artifact registration can
    # compensate the S3 write instead of leaving an untracked object or
    # destroying the previously registered inventory bytes.
    prior_inventory: dict[str, Any] = {"exists": False}
    try:
        prior_response = await asyncio.to_thread(
            s3.get_object,
            Bucket=settings.R2_GLOBAL_BUCKET,
            Key=inventory_storage_key,
        )
        prior_body = prior_response["Body"]
        try:
            prior_bytes = await asyncio.to_thread(prior_body.read)
        finally:
            close = getattr(prior_body, "close", None)
            if callable(close):
                await asyncio.to_thread(close)
        prior_inventory = {
            "exists": True,
            "bytes": prior_bytes,
            "content_type": prior_response.get("ContentType")
            or "application/json",
        }
    except Exception as exc:
        if not _object_store_error_is_missing(exc):
            return _json.dumps(
                {
                    "status": "failed",
                    "error": "existing input inventory could not be safely preserved",
                    "error_code": "inventory_snapshot_failed",
                    "retryable": True,
                    "fallback_allowed": False,
                },
                ensure_ascii=False,
            )

    try:
        await asyncio.to_thread(
            s3.put_object,
            Bucket=settings.R2_GLOBAL_BUCKET,
            Key=inventory_storage_key,
            Body=inventory_bytes,
            ContentType="application/json",
        )
    except Exception:
        return _json.dumps(
            {
                "status": "failed",
                "error": "input inventory object write failed",
                "error_code": "inventory_object_write_failed",
                "retryable": True,
                "fallback_allowed": False,
            },
            ensure_ascii=False,
        )

    db = None
    try:
        async with async_session() as db:
            await upsert_session_artifact(
                db,
                session_id=UUID(str(session_id)),
                storage_key=inventory_storage_key,
                file_name=PurePosixPath(inventory_relative_key).name,
                content_type="application/json",
                size_bytes=len(inventory_bytes),
                checksum=inventory_checksum,
                source_tool="inspect_uploaded_inputs",
            )
            await db.commit()
    except Exception:
        if db is not None:
            rollback = getattr(db, "rollback", None)
            if callable(rollback):
                try:
                    await rollback()
                except Exception:
                    pass

        cleanup_status = "cleanup_failed"
        try:
            if prior_inventory.get("exists") is True:
                await asyncio.to_thread(
                    s3.put_object,
                    Bucket=settings.R2_GLOBAL_BUCKET,
                    Key=inventory_storage_key,
                    Body=prior_inventory["bytes"],
                    ContentType=prior_inventory["content_type"],
                )
                cleanup_status = "restored_previous_object"
            else:
                await asyncio.to_thread(
                    s3.delete_object,
                    Bucket=settings.R2_GLOBAL_BUCKET,
                    Key=inventory_storage_key,
                )
                cleanup_status = "deleted_new_object"
        except Exception:
            logger.error(
                "Failed to compensate an unregistered input inventory object"
            )
        return _json.dumps(
            {
                "status": "failed",
                "error": "input inventory artifact registration failed",
                "error_code": "inventory_artifact_registration_failed",
                "cleanup_status": cleanup_status,
                "retryable": True,
                "fallback_allowed": False,
            },
            ensure_ascii=False,
        )

    status = (
        "ok"
        if inventory.semantic_status == "semantically_classified"
        else "requires_semantic_classification"
    )
    return _json.dumps(
        {
            "status": status,
            "inventory_path": inventory_relative_key,
            "inventory_storage_key": inventory_storage_key,
            "inventory_sha256": inventory_checksum,
            "inventory": inventory_payload,
            "semantic_contract": load_uploaded_input_semantic_contract(),
            "errors": errors,
            "retryable": status != "ok",
            "fallback_allowed": False,
        },
        ensure_ascii=False,
    )


async def _read_document_parse_file(
    tool_input: Dict[str, Any],
    session_id: str,
    user_id: str,
) -> str:
    """Read a completed MinerU parse bundle file with user/session checks."""

    from uuid import UUID

    from api_service.service.document_parse import (
        DocumentParseError,
        DocumentParseService,
    )
    from infra.database import async_session

    parse_job_id = str(tool_input.get("parse_job_id") or "").strip()
    source_key = str(tool_input.get("source_key") or "").strip()
    path = str(tool_input.get("path") or "full.md").strip() or "full.md"
    try:
        start = int(tool_input.get("start") or 0)
        max_chars = int(tool_input.get("max_chars") or 20000)
    except (TypeError, ValueError):
        return _json.dumps(
            {
                "status": "failed",
                "error": "start and max_chars must be integers",
                "retryable": False,
                "fallback_allowed": False,
            },
            ensure_ascii=False,
        )

    if not session_id or not user_id:
        return _json.dumps(
            {
                "status": "failed",
                "error": "current user/session is required",
                "retryable": False,
                "fallback_allowed": False,
            },
            ensure_ascii=False,
        )

    try:
        user_uuid = UUID(str(user_id))
        session_uuid = UUID(str(session_id))
        job_uuid = UUID(parse_job_id) if parse_job_id else None
    except ValueError as exc:
        return _json.dumps(
            {
                "status": "failed",
                "error": f"invalid id: {exc}",
                "retryable": False,
                "fallback_allowed": False,
            },
            ensure_ascii=False,
        )

    async with async_session() as db:
        try:
            result = await DocumentParseService.read_parse_bundle_text(
                db,
                user_id=user_uuid,
                session_id=session_uuid,
                parse_job_id=job_uuid,
                source_key=source_key or None,
                path=path,
                start=start,
                max_chars=max_chars,
            )
        except DocumentParseError as exc:
            await db.rollback()
            return _json.dumps(
                {
                    "status": "failed",
                    "parse_job_id": parse_job_id or None,
                    "source_key": source_key or None,
                    "path": path,
                    "error": str(exc),
                    "retryable": False,
                    "fallback_allowed": False,
                },
                ensure_ascii=False,
            )

    result["retryable"] = False
    result["fallback_allowed"] = False
    return _json.dumps(result, ensure_ascii=False)


async def _request_document_parse(
    tool_input: Dict[str, Any],
    session_id: str,
    user_id: str,
) -> str:
    """Create a MinerU parse job without exposing backend credentials."""

    from uuid import UUID

    from api_service.service.document_parse import (
        DocumentParseError,
        DocumentParseService,
        is_retryable_parse_error,
    )
    from infra.database import async_session

    source_key = str(tool_input.get("source_key") or "").strip()
    language_mode = str(tool_input.get("language_mode") or "auto").strip() or "auto"
    if not source_key:
        return _json.dumps(
            {
                "status": "failed",
                "provider": "mineru",
                "error": "source_key is required",
                "retryable": False,
                "fallback_allowed": False,
            },
            ensure_ascii=False,
        )
    if not session_id or not user_id:
        return _json.dumps(
            {
                "status": "failed",
                "provider": "mineru",
                "source_key": source_key,
                "error": "current user/session is required",
                "retryable": False,
                "fallback_allowed": False,
            },
            ensure_ascii=False,
        )

    try:
        user_uuid = UUID(str(user_id))
        session_uuid = UUID(str(session_id))
    except ValueError as exc:
        return _json.dumps(
            {
                "status": "failed",
                "provider": "mineru",
                "source_key": source_key,
                "error": f"invalid user/session id: {exc}",
                "retryable": False,
                "fallback_allowed": False,
            },
            ensure_ascii=False,
        )

    async with async_session() as db:
        try:
            job = await DocumentParseService.create_or_get_job(
                db,
                user_id=user_uuid,
                session_id=session_uuid,
                source_key=source_key,
            )
            job = await DocumentParseService.process_with_mineru(
                db,
                job=job,
                language_mode=language_mode,
            )
            await db.commit()
        except DocumentParseError as exc:
            await db.rollback()
            return _json.dumps(
                {
                    "status": "failed",
                    "provider": "mineru",
                    "source_key": source_key,
                    "language_mode": language_mode,
                    "error": str(exc),
                    "retryable": False,
                    "fallback_allowed": False,
                },
                ensure_ascii=False,
            )

    retryable = (
        is_retryable_parse_error(job.error_message)
        if job.status in {"failed", "error"}
        else job.status not in {"completed", "cancelled"}
    )

    return _json.dumps(
        {
            "status": job.status,
            "provider": job.provider,
            "parse_job_id": str(job.id),
            "session_id": str(job.session_id),
            "source_key": source_key,
            "source_file_name": job.source_file_name,
            "storage_prefix": job.storage_prefix,
            "output_manifest": job.output_manifest,
            "error_message": job.error_message,
            "language_mode": language_mode,
            "message": (
                "MinerU precise parse finished and the parse bundle has been "
                "registered for this session."
                if job.status == "completed"
                else "MinerU precise parse did not complete successfully."
            ),
            "retryable": retryable,
            "fallback_allowed": False,
        },
        ensure_ascii=False,
    )


async def _load_skill_file(manager, skill_name: str, filename: str) -> str:
    """Load a skill document from the sandbox-mounted skills directory."""
    if not skill_name:
        return "Error: skill_name is required"
    if not filename:
        filename = "SKILL.md"

    resolved_path = skill_manager.resolve_skill_path(skill_name) or skill_name
    file_path = f"/home/user/skills/{resolved_path}/{filename}"
    result = await asyncio.to_thread(manager.run_command, f"cat {file_path}")

    if result.get("exit_code") != 0:
        stderr = result.get("stderr", "")
        if "No such file" in stderr:
            return (
                f"Error: Skill '{skill_name}' not found. Please check the skill name."
            )
        return f"Error reading {filename}: {stderr}"

    content = result.get("stdout", "")

    if filename == "SKILL.md" and content.startswith("---"):
        parts = content.split("---", 2)
        if len(parts) >= 3:
            content = parts[2].strip()

    return content
