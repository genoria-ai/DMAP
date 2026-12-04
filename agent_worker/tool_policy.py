"""Resolve executor tool boundaries from model Todos and installed Skills.

The runtime owns the platform tool vocabulary and enforces the resulting
allowlist. Capability-specific choices live in each Skill's versioned
``contracts/execution.v1.json`` resource; this module deliberately contains no
skill-name tables, filename rules, or prose classifiers.
"""

from __future__ import annotations

from typing import Any, Iterable

from agent_worker.skill_execution_contract import (
    SkillExecutionContractError,
    skill_execution_contracts,
    standalone_sequence_search_contract_is_active,
)
from agent_worker.skill_manager import skill_manager
from agent_worker.todo_contract import todo_contract
from agent_worker.sequence_search_fallback import (
    agent_code_fallback_is_active,
    validate_agent_code_fallback_contract,
)


# Platform vocabulary is an infrastructure invariant, not domain policy. A
# Skill contract or Planner Todo may only authorize tools registered here.
KNOWN_EXECUTOR_TOOLS = {
    "web_search",
    "hla_sequence",
    "hla_sequence_ebi",
    "swiss_model_project_submit",
    "swiss_model_project_status",
    "wait_and_download",
    "cif_explor_all",
    "hdock_pipline",
    "predict_binding_affinity",
    "search_pdb_structures",
    "propose_artifact_revision",
    "read_skill_file",
    "run_code",
    "run_command",
    "download_file_from_server_to_sandbox",
    "upload_file_from_sandbox_to_server",
    "request_document_parse",
    "read_document_parse_file",
    "inspect_uploaded_inputs",
    "read_uploaded_input_facts",
    "inspect_workspace_file",
    "deliver_to_alphatool_device",
    "request_expert_review",
}


# These tools require the per-session sandbox workspace to be restored before
# execution. This is a platform lifecycle fact independent of any Skill.
SANDBOX_TOOL_NAMES = {
    "run_code",
    "run_command",
    "download_file_from_server_to_sandbox",
    "upload_file_from_sandbox_to_server",
}


def _context(todo: dict[str, Any]) -> dict[str, Any]:
    return todo.get("context") if isinstance(todo.get("context"), dict) else {}


def declared_tool_names(todo: dict[str, Any]) -> set[str]:
    """Return model-declared tools after applying platform vocabulary."""

    return {
        name
        for name in (
            str(item).strip() for item in (todo.get("tools") or []) if str(item).strip()
        )
        if name in KNOWN_EXECUTOR_TOOLS
    }


def ordered_todo_skill_names(todo: dict[str, Any]) -> list[str]:
    """Return canonical Skill identities in Planner-declared order."""

    context = _context(todo)
    raw_names: list[str] = []
    for source in (todo.get("skills"), context.get("skills")):
        if isinstance(source, list):
            raw_names.extend(
                str(item).strip() for item in source if str(item).strip()
            )
    for source in (todo.get("stage_skill"), context.get("stage_skill")):
        if isinstance(source, str) and source.strip():
            raw_names.append(source.strip())
    return skill_manager.canonicalize_skill_names(raw_names)


def todo_skill_names(todo: dict[str, Any]) -> set[str]:
    """Return canonical Skill identities declared in typed Todo fields."""

    return set(ordered_todo_skill_names(todo))


def execution_contracts_for_todo(todo: dict[str, Any]) -> list[dict[str, Any]]:
    """Load the installed execution contracts assigned to one Todo."""

    return skill_execution_contracts(ordered_todo_skill_names(todo))


def execution_contract_bindings_for_todo(
    todo: dict[str, Any],
) -> list[dict[str, Any]]:
    """Return compact path-and-hash capability bindings for executor context."""

    context = _context(todo)
    raw_stage_skill = todo.get("stage_skill") or context.get("stage_skill")
    canonical_stage_skills = skill_manager.canonicalize_skill_names(
        [raw_stage_skill] if isinstance(raw_stage_skill, str) else []
    )
    active_stage_skill = (
        canonical_stage_skills[0] if len(canonical_stage_skills) == 1 else ""
    )
    bindings: list[dict[str, Any]] = []
    for contract in execution_contracts_for_todo(todo):
        binding: dict[str, Any] = {
            "schema_version": contract["schema_version"],
            "skill_name": contract["skill_name"],
            "tool_boundary": contract["tool_boundary"],
            "required_tools": list(contract["required_tools"]),
            "optional_tools": list(contract["optional_tools"]),
            "forbidden_tools": list(contract["forbidden_tools"]),
            "required_skill_reads": list(
                contract.get("required_skill_reads") or []
            ),
            "contract_ref": dict(contract["contract_ref"]),
        }
        command_contract = contract.get("run_command")
        activation = (
            str(command_contract.get("activation") or "assigned").strip()
            if isinstance(command_contract, dict)
            else ""
        )
        command_is_active = bool(
            isinstance(command_contract, dict)
            and (
                standalone_sequence_search_contract_is_active(
                    command_contract,
                    todo=todo,
                )
                if activation == "standalone_sequence_search"
                else (
                    activation != "stage_skill"
                    or active_stage_skill == contract["skill_name"]
                )
            )
        )
        if command_is_active and isinstance(command_contract, dict):
            binding["run_command"] = {
                "entrypoints": [
                    dict(entrypoint)
                    for entrypoint in command_contract.get("entrypoints") or []
                    if isinstance(entrypoint, dict)
                ],
                "shell_policy": command_contract.get("shell_policy"),
                "activation": command_contract.get("activation"),
                "entrypoint_scope": command_contract.get("entrypoint_scope"),
            }
        raw_fallback = contract.get("agent_code_fallback")
        if isinstance(raw_fallback, dict):
            fallback = validate_agent_code_fallback_contract(raw_fallback)
            if agent_code_fallback_is_active(todo, fallback):
                binding["agent_code_fallback"] = {
                    "schema_version": fallback["schema_version"],
                    "tool_name": fallback["tool_name"],
                    "max_attempts": fallback["max_attempts"],
                    "trigger_classifications": list(
                        fallback["trigger_classifications"]
                    ),
                    "result_schema_version": fallback[
                        "result_schema_version"
                    ],
                    "receipt_schema_version": fallback[
                        "receipt_schema_version"
                    ],
                    "terminal_statuses": list(fallback["terminal_statuses"]),
                    "output_path_template": fallback["output_path_template"],
                    "resolver_entrypoint": fallback["resolver_entrypoint"],
                    "resolver_option": fallback["resolver_option"],
                    "resolver_path_context_field": fallback[
                        "resolver_path_context_field"
                    ],
                    "resolver_sha256_context_field": fallback[
                        "resolver_sha256_context_field"
                    ],
                    "contract_ref": dict(contract.get("contract_ref") or {}),
                }
        bindings.append(binding)
    return bindings


def _is_review_only(todo: dict[str, Any]) -> bool:
    """Recognize review-only work solely from typed Todo contract fields."""

    context = _context(todo)
    contract = todo_contract(todo)
    return contract.get("mode") == "review" or context.get("review_only") is True


def is_review_todo(todo: dict[str, Any]) -> bool:
    """Compatibility wrapper for exact typed review-only detection."""

    return _is_review_only(todo)


def todo_is_read_only_no_review(todo: dict[str, Any]) -> bool:
    """Return whether exact Todo flags prohibit an expert-review action."""

    if _is_review_only(todo):
        return False
    context = _context(todo)
    return context.get("read_only") is True or context.get("no_expert_review") is True


def blocked_tool_receipt(tool_name: str, allowed: set[str]) -> dict[str, Any]:
    """The executor emits this receipt before scheduling any prohibited invocation."""
    return {"status": "blocked", "tool": tool_name,
            "error": f"Tool '{tool_name}' is not allowed for this todo. Allowed tools: {', '.join(sorted(allowed))}.",
            "retryable": False, "fallback_allowed": False}


def todo_is_upload_inspection(todo: dict[str, Any]) -> bool:
    """Recognize the typed inventory-producing Todo without Skill-name rules.

    This predicate controls idempotent completion after a durable input
    inventory already exists; tool authorization itself still comes entirely
    from the assigned Skill execution contract.
    """

    return todo_contract(todo).get("todo_type") == "upload_inspection"


def _validated_contract_tool_sets(
    contracts: Iterable[dict[str, Any]],
) -> tuple[set[str], set[str], set[str], bool]:
    required: set[str] = set()
    optional: set[str] = set()
    forbidden: set[str] = set()
    exact = False
    for contract in contracts:
        contract_tools = {
            str(tool)
            for field in ("required_tools", "optional_tools", "forbidden_tools")
            for tool in contract.get(field, [])
        }
        unknown = contract_tools - KNOWN_EXECUTOR_TOOLS
        if unknown:
            raise SkillExecutionContractError(
                "Skill execution contract references unknown platform tools: "
                + ", ".join(sorted(unknown))
            )
        required.update(contract.get("required_tools") or [])
        optional.update(contract.get("optional_tools") or [])
        forbidden.update(contract.get("forbidden_tools") or [])
        exact = exact or contract.get("tool_boundary") == "exact"

    conflicts = required & forbidden
    if conflicts:
        raise SkillExecutionContractError(
            "Assigned Skill execution contracts conflict on required tools: "
            + ", ".join(sorted(conflicts))
        )
    return required, optional, forbidden, exact


def normalized_declared_tool_names_for_todo(todo: dict[str, Any]) -> list[str]:
    """Normalize a Planner Todo using Skill-owned required tool declarations.

    Required tools are materialized into executable Todos so the plan and the
    executor see the same capability boundary. Optional tools are permissions,
    not mandatory plan steps, and therefore are not inserted into ``todo.tools``.
    Review-only Todos retain their model-authored read/review surface instead of
    inheriting a Skill's build requirements.
    """

    contracts = execution_contracts_for_todo(todo)
    required, optional, forbidden, exact = _validated_contract_tool_sets(contracts)
    ordered: list[str] = []
    for item in todo.get("tools") or []:
        name = str(item).strip()
        if name in KNOWN_EXECUTOR_TOOLS and name not in ordered:
            ordered.append(name)

    if not _is_review_only(todo):
        for name in sorted(required):
            if name not in ordered:
                ordered.append(name)

    if exact:
        contract_allowed = required | optional
        ordered = [name for name in ordered if name in contract_allowed]
    ordered = [name for name in ordered if name not in forbidden]

    if _context(todo).get("no_expert_review") is True:
        ordered = [name for name in ordered if name != "request_expert_review"]
    return ordered


def allowed_tool_names_for_todo(todo: dict[str, Any]) -> set[str]:
    """Resolve the authoritative executor allowlist for one Todo.

    ``extend_declared`` contracts add their required and optional capabilities
    to the Planner's declared tools. If any assigned contract is ``exact``,
    model-declared tools outside the union of assigned Skill contracts are
    rejected. Cross-Skill forbidden tools always win. Review-only mode is an
    exact typed override: it uses the Planner-authored review surface and does
    not silently gain build tools from the same Skill.
    """

    declared = declared_tool_names(todo)
    contracts = execution_contracts_for_todo(todo)
    required, optional, forbidden, exact = _validated_contract_tool_sets(contracts)

    if _is_review_only(todo):
        allowed = set(declared)
        if exact:
            allowed &= required | optional
    elif exact:
        allowed = required | optional
    else:
        allowed = declared | required | optional

    allowed -= forbidden
    if _context(todo).get("no_expert_review") is True:
        allowed.discard("request_expert_review")
    return allowed


def todo_requires_workspace_prepare(todo: dict[str, Any]) -> bool:
    """Return whether an authorized tool requires sandbox workspace restore."""

    return bool(allowed_tool_names_for_todo(todo) & SANDBOX_TOOL_NAMES)


__all__ = [
    "KNOWN_EXECUTOR_TOOLS",
    "SANDBOX_TOOL_NAMES",
    "allowed_tool_names_for_todo",
    "declared_tool_names",
    "execution_contract_bindings_for_todo",
    "execution_contracts_for_todo",
    "is_review_todo",
    "normalized_declared_tool_names_for_todo",
    "ordered_todo_skill_names",
    "todo_is_read_only_no_review",
    "todo_is_upload_inspection",
    "todo_requires_workspace_prepare",
    "todo_skill_names",
]
