"""Runtime evidence gates for artifact-producing Todo review boundaries.

The executor is allowed to *describe* completion, but descriptions are not
proof that a builder or validator ran.  This module keeps the evidence rule in
one dependency-light place so both ``todo_agent`` (before it creates a review
card) and ``tools`` (before it interrupts/accepts a review) enforce the same
contract.
"""

from __future__ import annotations

import json
import re
import shlex
from copy import deepcopy
from typing import Any, Iterable, Mapping

from agent_worker.gene_assembly_phase_contract import gene_assembly_phase_contract
from agent_worker.host_confirmation import (
    is_host_confirmation_todo,
    latest_approved_sequence_identity_evidence,
)
from agent_worker.skill_interaction_contract import (
    SkillInteractionContractError,
    materialize_skill_interaction,
    materialize_skill_review_interaction,
    validate_skill_selection_card,
)
from agent_worker.skill_review_integrity_contract import (
    load_skill_review_integrity_contract,
    profile_applies,
    review_profile,
    unique_profile_for_revision_policy,
)


_CONTROL_TOOLS = frozenset({"read_skill_file", "request_expert_review"})
_SUCCESS_RUN_STATUSES = frozenset({"done", "pass", "passed", "success", "completed"})
_FAILURE_PAYLOAD_STATUSES = frozenset(
    {
        "error",
        "failed",
        "fail",
        "failure",
        "blocked",
        "cancelled",
        "canceled",
        "requires_input",
        "need_input",
        "missing_input",
        "requires_review",
    }
)
_PATH_SUFFIXES = (
    ".json",
    ".jsonl",
    ".fasta",
    ".fa",
    ".csv",
    ".tsv",
    ".md",
    ".txt",
    ".whl",
    ".py",
    ".xlsx",
    ".zip",
)
_STRICT_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_EVIDENCE_SNAPSHOT_LIMIT = 24
_CANONICAL_EXPECTED_OUTPUT_ROLE_ALIASES = {
    "vector_authority_json": frozenset(
        {"vector_recommendation", "vector_source_decision"}
    ),
    "resolved_vector_json": frozenset({"resolved_vector"}),
    "vector_candidates_json": frozenset({"vector_candidates"}),
    "vector_junction_proposal_json": frozenset(
        {"vector_junction_proposal"}
    ),
    "frame_validation_json": frozenset({"insert_frame_validation"}),
    "vector_assembly_design_json": frozenset({"vector_assembly_design"}),
    "pca_assembly_target_fasta": frozenset({"pca_assembly_target_fasta"}),
    "vector_frame_review_payload": frozenset(
        {"vector_frame_review_payload"}
    ),
}
_CANONICAL_MANIFEST_ARTIFACT_PHASES = frozenset(
    {
        "sequence-identity:multisource",
        "vector-frame-validation",
    }
)


def _context(todo: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(todo, Mapping):
        return {}
    value = todo.get("context")
    return dict(value) if isinstance(value, Mapping) else {}


def _first_nonempty(*values: Any) -> Any:
    for value in values:
        if value not in (None, "", [], {}):
            return value
    return None


def _scope_todo_ids(todo: Mapping[str, Any] | None) -> list[str]:
    """Return Todo ids whose outputs may prove the current review.

    A same-stage re-review consumes the immediately preceding repair Todo, so
    that source id is part of its evidence scope.  Arbitrary earlier Todo ids
    are deliberately not accepted.
    """

    if not isinstance(todo, Mapping):
        return []
    context = _context(todo)
    values = (
        todo.get("id"),
        context.get("source_repair_todo_id"),
    )
    result: list[str] = []
    for value in values:
        text = str(value or "").strip()
        if text and text not in result:
            result.append(text)
    return result


def _producer_authority_todo_id(
    state: Mapping[str, Any],
    todo: Mapping[str, Any] | None,
) -> str:
    """Return the Todo whose declared producer/validator trace owns review."""

    if not isinstance(todo, Mapping):
        return ""
    active_todo_id = str(todo.get("id") or "").strip()
    context = _context(todo)
    mode = str(
        _first_nonempty(
            todo.get("mode"),
            context.get("mode"),
            context.get("execution_mode"),
        )
        or ""
    ).strip().lower()
    source_repair_todo_id = str(
        context.get("source_repair_todo_id") or ""
    ).strip()
    if (
        context.get("review_only") is True
        and mode == "review"
        and source_repair_todo_id
    ):
        workflow = str(todo.get("workflow") or context.get("workflow") or "").strip()
        workflow_instance_id = str(
            todo.get("workflow_instance_id")
            or context.get("workflow_instance_id")
            or ""
        ).strip()
        stage_skill = str(
            todo.get("stage_skill") or context.get("stage_skill") or ""
        ).strip()
        phase_id = str(todo.get("phase_id") or context.get("phase_id") or "").strip()
        candidates = [
            item
            for item in state.get("todos") or []
            if isinstance(item, Mapping)
            and str(item.get("id") or "").strip() == source_repair_todo_id
        ]
        if len(candidates) != 1:
            return ""
        repair = candidates[0]
        repair_context = _context(repair)
        repair_mode = str(
            _first_nonempty(
                repair.get("mode"),
                repair_context.get("mode"),
                repair_context.get("execution_mode"),
            )
            or ""
        ).strip().lower()
        same_scope = bool(
            str(
                repair.get("workflow") or repair_context.get("workflow") or ""
            ).strip()
            == workflow
            and str(
                repair.get("workflow_instance_id")
                or repair_context.get("workflow_instance_id")
                or ""
            ).strip()
            == workflow_instance_id
            and str(
                repair.get("stage_skill")
                or repair_context.get("stage_skill")
                or ""
            ).strip()
            == stage_skill
            and str(
                repair.get("phase_id") or repair_context.get("phase_id") or ""
            ).strip()
            == phase_id
        )
        repair_complete = str(repair.get("status") or "").strip().lower() in {
            "done",
            "completed",
            "accepted_with_risk",
        }
        if (
            repair_mode != "repair"
            or repair_context.get("repair_only") is not True
            or not same_scope
            or not repair_complete
        ):
            return ""
        return source_repair_todo_id
    return active_todo_id


def _parse_json(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    text = value.strip()
    if not text or text[0] not in "[{":
        return value
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return value


def _walk(value: Any, *, depth: int = 0) -> Iterable[tuple[str | None, Any]]:
    if depth > 7:
        return
    parsed = _parse_json(value)
    if isinstance(parsed, Mapping):
        for key, item in parsed.items():
            yield str(key), item
            yield from _walk(item, depth=depth + 1)
    elif isinstance(parsed, (list, tuple)):
        for item in parsed:
            yield None, item
            yield from _walk(item, depth=depth + 1)
    elif parsed is not value:
        yield from _walk(parsed, depth=depth + 1)


def _payload_statuses(value: Any) -> set[str]:
    statuses: set[str] = set()
    parsed = _parse_json(value)
    if isinstance(parsed, Mapping):
        exit_code = parsed.get("exit_code")
        if isinstance(exit_code, int) and exit_code != 0:
            statuses.add("error")
    for key, item in _walk(parsed):
        normalized_key = str(key or "").strip().lower()
        if normalized_key in {
            "status",
            "result_status",
            "validation_status",
            "validator_status",
            "preflight_status",
        }:
            statuses.add(str(item or "").strip().lower())
    return statuses


def _dot_value(value: Any, path: str) -> Any:
    current = _parse_json(value)
    for part in str(path or "").split("."):
        if not part or not isinstance(current, Mapping) or part not in current:
            return None
        current = _parse_json(current[part])
    return current


def _record_payloads(record: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    output = _parse_json(record.get("output"))
    if not isinstance(output, Mapping):
        return []
    payloads: list[Mapping[str, Any]] = [output]
    stdout = _parse_json(output.get("stdout"))
    if isinstance(stdout, Mapping) and stdout is not output:
        payloads.insert(0, stdout)
    return payloads


def _command_script(record: Mapping[str, Any]) -> str:
    tool_input = record.get("input") or record.get("tool_input")
    if not isinstance(tool_input, Mapping):
        return ""
    command = str(tool_input.get("command") or "").strip()
    if not command or any(char in command for char in ";&|<>`$\r\n"):
        return ""
    try:
        tokens = shlex.split(command, comments=True, posix=True)
    except ValueError:
        return ""
    script_index = 2 if len(tokens) > 1 and tokens[1] == "-u" else 1
    if (
        not tokens
        or tokens[0] not in {"python", "python3"}
        or len(tokens) <= script_index
    ):
        return ""
    script = tokens[script_index]
    if any(token.endswith(".py") and token != script for token in tokens):
        return ""
    return script


def _selector_matches(record: Mapping[str, Any], selector: Mapping[str, Any]) -> bool:
    excluded = {
        str(item).strip().lower() for item in selector.get("exclude_sources") or []
    }
    if str(record.get("source") or "").strip().lower() in excluded:
        return False
    tool_name = str(selector.get("tool_name") or "").strip()
    if tool_name and str(record.get("name") or record.get("tool_name") or "") != tool_name:
        return False
    operation_kind = str(selector.get("operation_kind") or "").strip()
    if operation_kind and str(record.get("operation_kind") or "").strip() != operation_kind:
        return False
    command_script = str(selector.get("command_script") or "").strip()
    if command_script and _command_script(record) != command_script:
        return False
    output_status_path = str(selector.get("output_status_path") or "").strip()
    if output_status_path and not any(
        _dot_value(payload, output_status_path) not in (None, "")
        for payload in _record_payloads(record)
    ):
        return False
    return bool(tool_name or operation_kind or command_script or output_status_path)


def _declared_producer_payload(
    record: Mapping[str, Any], profile: Mapping[str, Any] | None
) -> Mapping[str, Any] | None:
    """Return a producer payload only when the owning Skill declares it."""

    producer = profile.get("producer") if isinstance(profile, Mapping) else None
    if not isinstance(producer, Mapping) or not _selector_matches(
        record, producer.get("selector") or {}
    ):
        return None
    payloads = _record_payloads(record)
    payload = payloads[0] if payloads else None
    if not isinstance(payload, Mapping):
        return None
    raw_output = _parse_json(record.get("output"))
    if isinstance(raw_output, Mapping) and raw_output.get("exit_code") not in (
        None,
        0,
    ):
        return None
    accepted = {
        str(item).strip().lower()
        for item in producer.get("accepted_output_statuses") or []
    }
    statuses = _payload_statuses(payload)
    if accepted and not statuses.intersection(accepted):
        return None
    embedded_review_type = str(producer.get("embedded_review_type") or "").strip()
    if embedded_review_type:
        review_payload = payload.get("review_payload")
        if not isinstance(review_payload, Mapping) or str(
            review_payload.get("review_type") or ""
        ).strip() != embedded_review_type:
            return None
    refs = _verifiable_refs(payload)
    for rule in producer.get("required_artifacts") or []:
        if not isinstance(rule, Mapping):
            return None
        role = str(rule.get("role") or "").strip()
        matches = [ref for ref in refs if str(ref.get("role") or "").strip() == role]
        if len(matches) != int(rule.get("required_count") or 0):
            return None
        required_fields = [str(item) for item in rule.get("required_fields") or []]
        if any(
            any(
                ref.get(field) in (None, "")
                or (
                    field.endswith("sha256")
                    and _STRICT_SHA256_RE.fullmatch(str(ref.get(field) or "")) is None
                )
                for field in required_fields
            )
            for ref in matches
        ):
            return None
    return payload


def _record_is_successful(
    record: Mapping[str, Any], profile: Mapping[str, Any] | None = None
) -> bool:
    status = str(record.get("status") or "").strip().lower()
    if status not in _SUCCESS_RUN_STATUSES:
        return False
    if record.get("error"):
        return False
    payload_statuses = _payload_statuses(record.get("output"))
    if payload_statuses & _FAILURE_PAYLOAD_STATUSES:
        return _declared_producer_payload(record, profile) is not None
    return True


def _record_is_validator(
    record: Mapping[str, Any], validator: Mapping[str, Any] | None
) -> bool:
    """Recognize validator evidence without requiring that it passed.

    Failure records must remain in the validator timeline.  Filtering them out
    before choosing the latest validator would allow an older pass to authorize
    review after a newer fail/error.
    """

    tool_name = str(record.get("name") or record.get("tool_name") or "")
    if tool_name in _CONTROL_TOOLS:
        return False
    if not isinstance(validator, Mapping):
        return False
    return any(
        isinstance(selector, Mapping) and _selector_matches(record, selector)
        for selector in validator.get("selectors") or []
    )


def _validator_status(record: Mapping[str, Any] | None) -> str:
    """Return the latest validator's semantic status for gating/audit."""

    if not isinstance(record, Mapping):
        return "none"
    statuses = _payload_statuses(record.get("output"))
    record_status = str(record.get("status") or "").strip().lower()
    if record.get("error") and not statuses:
        return "error"
    # Prefer a specific validation failure over a wrapper exit-code error.
    if statuses & {"fail", "failed", "failure"}:
        return "fail"
    if "error" in statuses or record_status == "error":
        return "error"
    if statuses & {"requires_input", "need_input", "missing_input"}:
        return "requires_input"
    if "requires_review" in statuses:
        return "requires_review"
    if "warn" in statuses or record_status == "warn":
        return "warn"
    if statuses & {"pass", "passed", "success", "completed", "done"}:
        return "pass"
    if record_status in {"pass", "passed", "success", "completed", "done"}:
        return "pass"
    return record_status or "unknown"


def _validator_is_reviewable(
    record: Mapping[str, Any] | None,
    validator: Mapping[str, Any] | None = None,
) -> bool:
    """Allow a latest pass or disclosed soft warning, never a hard failure."""

    if (
        not isinstance(record, Mapping)
        or record.get("error")
        or not isinstance(validator, Mapping)
    ):
        return False
    accepted = {
        str(item).strip().lower()
        for item in validator.get("accepted_statuses") or []
    }
    return _validator_status(record) in accepted


def _looks_like_path(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text or len(text) > 1000 or "\n" in text:
        return False
    lowered = text.lower().split("?", 1)[0]
    return (
        lowered.startswith(("/home/user/bucket/", "output/", "input/", "uploads/"))
        or lowered.endswith(_PATH_SUFFIXES)
    )


def _verifiable_refs(value: Any) -> list[dict[str, Any]]:
    refs: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def visit(item: Any, depth: int = 0) -> None:
        if depth > 7:
            return
        item = _parse_json(item)
        if isinstance(item, Mapping):
            digest = str(
                item.get("sha256")
                or item.get("artifact_sha256")
                or item.get("bundle_sha256")
                or item.get("reviewed_bundle_sha256")
                or ""
            ).strip()
            path = str(
                item.get("path")
                or item.get("artifact_path")
                or item.get("file_path")
                or item.get("bundle_path")
                or ""
            ).strip()
            if path and _looks_like_path(path) and _STRICT_SHA256_RE.fullmatch(digest):
                key = (path, digest)
                if key not in seen:
                    seen.add(key)
                    refs.append(
                        {
                            "path": path,
                            "sha256": digest,
                            "role": item.get("role"),
                            "schema_version": item.get("schema_version"),
                            "payload_sha256": item.get("payload_sha256"),
                            "sequence_sha256": item.get("sequence_sha256"),
                            "size_bytes": item.get("size_bytes"),
                        }
                    )
            for child in item.values():
                visit(child, depth + 1)
        elif isinstance(item, (list, tuple)):
            for child in item:
                visit(child, depth + 1)

    visit(value)
    return refs


def _is_review_control_plane_ref(
    ref: Mapping[str, Any],
    contract: Mapping[str, Any] | None,
) -> bool:
    """Return whether a review ref names installed review-control metadata.

    Review cards legitimately carry two hash-bound control-plane references:
    the interaction binding that defines the card and the active Skill review-
    integrity contract that defines its evidence policy.  Neither file is a
    scientific output of the active Todo.  Exempt the interaction schema as
    before, and exempt the integrity contract only when both path and digest
    exactly match the contract loaded for the active stage Skill.  A model-
    authored lookalike or stale digest therefore remains an unbound artifact.
    """

    if str(ref.get("schema_version") or "").strip() == (
        "skill_interaction_binding.v1"
    ):
        return True
    contract_ref = (
        contract.get("contract_ref") if isinstance(contract, Mapping) else None
    )
    if not isinstance(contract_ref, Mapping):
        return False
    contract_path = str(contract_ref.get("path") or "").strip()
    contract_sha256 = str(contract_ref.get("sha256") or "").strip()
    return bool(
        contract_path
        and _STRICT_SHA256_RE.fullmatch(contract_sha256)
        and str(ref.get("path") or "").strip() == contract_path
        and str(ref.get("sha256") or "").strip()
        == contract_sha256
    )


def _artifact_signals(value: Any) -> list[str]:
    """Return only hash-bound paths/digests, never filename-derived evidence."""

    signals: list[str] = []
    seen: set[str] = set()
    for ref in _verifiable_refs(value):
        for field in ("path", "sha256", "payload_sha256", "sequence_sha256"):
            text = str(ref.get(field) or "").strip()
            if text and text not in seen:
                seen.add(text)
                signals.append(text)
    return signals[:24]


def _has_structured_product(value: Any) -> bool:
    """Recognize structured scientific output without trusting prose summary."""

    parsed = _parse_json(value)
    if not isinstance(parsed, Mapping):
        return False
    ignored = {
        "status",
        "summary",
        "message",
        "instruction",
        "tool",
        "retryable",
        "fallback_allowed",
        "exit_code",
        "stderr",
        "stdout",
    }
    for key, item in parsed.items():
        if str(key).lower() in ignored:
            continue
        if item not in (None, "", [], {}):
            return True
    # ``run_command`` wraps the real JSON in stdout.
    stdout = parsed.get("stdout")
    if stdout is not None and stdout is not value:
        return _has_structured_product(stdout)
    return False


def _authority_evidence(
    provider: str, state: Mapping[str, Any], todo: Mapping[str, Any]
) -> dict[str, Any]:
    """Resolve a contract-selected upstream authority provider.

    Provider selection is data-driven.  The current provider reuses the
    workflow-scoped receipt resolver already shared by host confirmation; no
    review type, phase, or Skill name is inferred in this module.
    """

    if provider == "approved_sequence_identity":
        return latest_approved_sequence_identity_evidence(state, todo)
    return {}


def _authority_field_valid(field: str, value: Any) -> bool:
    text = str(value or "").strip()
    if not text:
        return False
    return _STRICT_SHA256_RE.fullmatch(text) is not None if field.endswith("sha256") else True


def _declared_binding_match(
    value: Any,
    *,
    authority: Mapping[str, Any],
    declaration: Mapping[str, Any],
) -> dict[str, bool]:
    """Compare producer bindings with a Skill-declared upstream authority."""

    comparisons = [
        item
        for item in declaration.get("comparisons") or []
        if isinstance(item, Mapping)
    ]
    result: dict[str, bool] = {
        str(item.get("snapshot_key") or ""): False for item in comparisons
    }
    result.update({"schema_valid": False, "exact_match": False})
    binding_path = str(declaration.get("binding_path") or "").strip()
    binding_schema = str(declaration.get("binding_schema_version") or "").strip()

    def visit(item: Any, depth: int = 0) -> None:
        if depth > 7:
            return
        item = _parse_json(item)
        if isinstance(item, Mapping):
            binding = _dot_value(item, binding_path)
            if isinstance(binding, Mapping) and str(
                binding.get("schema_version") or ""
            ).strip() == binding_schema:
                result["schema_valid"] = True
                all_match = True
                for comparison in comparisons:
                    snapshot_key = str(comparison.get("snapshot_key") or "")
                    binding_value = str(
                        _dot_value(binding, str(comparison.get("binding_field") or ""))
                        or ""
                    ).strip()
                    authority_value = str(
                        authority.get(str(comparison.get("authority_field") or "")) or ""
                    ).strip()
                    matches = bool(
                        _STRICT_SHA256_RE.fullmatch(binding_value)
                        and binding_value == authority_value
                    )
                    result[snapshot_key] = result.get(snapshot_key, False) or matches
                    all_match = all_match and matches
                result["exact_match"] = result["exact_match"] or all_match
            for child in item.values():
                visit(child, depth + 1)
        elif isinstance(item, (list, tuple)):
            for child in item:
                visit(child, depth + 1)

    visit(value)
    return result


def _declared_revision_is_complete(
    refs: list[dict[str, Any]], profile: Mapping[str, Any]
) -> bool:
    """Validate role counts, schemas, fields and cross-role equality groups."""

    match_groups: dict[str, set[str]] = {}
    for rule in profile.get("evidence_roles") or []:
        if not isinstance(rule, Mapping):
            return False
        role = str(rule.get("role") or "").strip()
        matches = [ref for ref in refs if str(ref.get("role") or "").strip() == role]
        required_count = int(rule.get("required_count") or 0)
        if required_count and len(matches) != required_count:
            return False
        schema = str(rule.get("schema_version") or "").strip()
        if schema and any(str(ref.get("schema_version") or "").strip() != schema for ref in matches):
            return False
        required_fields = [str(item) for item in rule.get("required_fields") or []]
        for ref in matches:
            for field in required_fields:
                value = ref.get(field)
                if value in (None, ""):
                    return False
                if field.endswith("sha256") and _STRICT_SHA256_RE.fullmatch(str(value)) is None:
                    return False
            for field in rule.get("match_fields") or []:
                value = str(ref.get(str(field)) or "").strip()
                if value:
                    match_groups.setdefault(str(field), set()).add(value)
    return all(len(values) == 1 for values in match_groups.values())


def _evidence_records(
    state: Mapping[str, Any], todo_ids: Iterable[str]
) -> list[dict[str, Any]]:
    ordered_ids = list(dict.fromkeys(str(value) for value in todo_ids if str(value)))
    ids = set(ordered_ids)
    records: list[dict[str, Any]] = []
    for step in state.get("steps") or []:
        if not isinstance(step, Mapping) or str(step.get("todo_id") or "") not in ids:
            continue
        for run in step.get("tool_runs") or []:
            if not isinstance(run, Mapping):
                continue
            records.append(
                {
                    "source": "step",
                    "todo_id": str(step.get("todo_id") or ""),
                    **dict(run),
                }
            )

    memory = state.get("dbtl_memory")
    attempts_by_todo = (
        memory.get("attempts")
        if isinstance(memory, Mapping) and isinstance(memory.get("attempts"), Mapping)
        else {}
    )
    for todo_id in ordered_ids:
        for attempt in attempts_by_todo.get(todo_id) or []:
            if not isinstance(attempt, Mapping):
                continue
            records.append(
                {
                    "source": "dbtl",
                    "todo_id": todo_id,
                    "id": attempt.get("attempt_id"),
                    "name": attempt.get("tool_name"),
                    "input": attempt.get("tool_input"),
                    **dict(attempt),
                }
            )
    return records


def _stage_skill(todo: Mapping[str, Any]) -> str:
    context = _context(todo)
    return str(
        _first_nonempty(todo.get("stage_skill"), context.get("stage_skill")) or ""
    ).strip()


def _review_contract(todo: Mapping[str, Any]) -> Mapping[str, Any] | None:
    stage_skill = _stage_skill(todo)
    return load_skill_review_integrity_contract(stage_skill) if stage_skill else None


def _canonical_manifest_expected_output_requirements(
    todo: Mapping[str, Any],
    expected_outputs: list[str],
    verifiable_refs: list[dict[str, Any]],
) -> tuple[dict[str, list[str]], list[str]]:
    """Validate artifact outputs omitted by older Skill review profiles.

    This compatibility gate is deliberately narrow. It applies only to an
    exact canonical gene-assembly Todo whose effective ``expected_outputs``
    list matches the installed phase manifest in ordering and content. Other
    workflows and legacy/ad-hoc Todos therefore retain their existing
    Skill-owned evidence behavior.

    Most canonical phases already declare complete positive role counts in
    their Skill review-integrity profile. Sequence selection has no such
    profile, while the vector profile historically declared its roles with
    ``required_count=0``. These are the two gaps closed here. Only runtime
    path+sha256 references are accepted; a model-authored review card cannot
    satisfy a missing output by naming an invented artifact.
    """

    context = _context(todo)
    workflow = str(
        _first_nonempty(todo.get("workflow"), context.get("workflow")) or ""
    ).strip()
    phase_id = str(
        _first_nonempty(todo.get("phase_id"), context.get("phase_id")) or ""
    ).strip()
    if (
        workflow != "gene-assembly-workflow"
        or phase_id not in _CANONICAL_MANIFEST_ARTIFACT_PHASES
    ):
        return {}, []

    phase = gene_assembly_phase_contract(phase_id)
    if not isinstance(phase, Mapping):
        return {}, []
    manifest_outputs = [str(item) for item in phase.get("expected_outputs") or []]
    if expected_outputs != manifest_outputs or _stage_skill(todo) != str(
        phase.get("stage_skill") or ""
    ).strip():
        return {}, []

    output_roles: dict[str, list[str]] = {}
    for output in manifest_outputs:
        roles = {
            output,
            *_CANONICAL_EXPECTED_OUTPUT_ROLE_ALIASES.get(output, frozenset()),
        }
        output_roles[output] = sorted(role for role in roles if role)

    runtime_roles = {
        str(ref.get("role") or "").strip()
        for ref in verifiable_refs
        if str(ref.get("role") or "").strip()
    }
    missing = [
        output
        for output, roles in output_roles.items()
        if runtime_roles.isdisjoint(roles)
    ]
    return output_roles, missing


def _validator_required(contract: Mapping[str, Any] | None) -> bool:
    return bool(isinstance(contract, Mapping) and contract.get("requires_validator") is True)


def _review_payload_has_data(review_input: Any) -> bool:
    if not isinstance(review_input, Mapping):
        return False
    data = review_input.get("data")
    if isinstance(data, Mapping):
        meaningful = {
            key: value
            for key, value in data.items()
            if key != "runtime_evidence" and value not in (None, "", [], {})
        }
        if meaningful:
            return True
    # Top-level typed bindings are also review data; their names are not
    # interpreted.  The runtime cares only that a producer supplied a value.
    for key, value in review_input.items():
        if key not in {"review_type", "summary", "reasoning", "options"} and value not in (
            None,
            "",
            [],
            {},
        ):
            return True
    return False


def _is_control_only_host_selection_boundary(
    todo: Mapping[str, Any],
    review_input: Any,
    *,
    declared_tools: set[str],
    expected_outputs: list[str],
    allow_review_probe: bool,
) -> bool:
    """Return whether this is the one artifact-free semantic host gate.

    A control-only tool declaration is not itself authority to disable the
    artifact evidence gate.  The exemption is limited to the canonical
    gene-assembly host-confirmation phase and its exact hash-bound Skill
    selection contract.  Malformed host cards and ordinary artifact reviews
    therefore retain the normal ``must_call_tools`` evidence requirements.
    """

    if (
        not declared_tools
        or not declared_tools.issubset(_CONTROL_TOOLS)
        or not is_host_confirmation_todo(todo)
        or _stage_skill(todo) != "host-confirmation"
        or expected_outputs != ["confirmed_expression_host"]
        or not isinstance(review_input, Mapping)
        or review_input.get("review_type") != "host_confirmation"
    ):
        return False

    context = _context(todo)
    workflow = str(
        _first_nonempty(todo.get("workflow"), context.get("workflow")) or ""
    ).strip()
    if workflow != "gene-assembly-workflow":
        return False

    if allow_review_probe:
        return dict(review_input) == {
            "review_type": "host_confirmation",
            "todo_id": todo.get("id"),
        }

    if (
        review_input.get("review_contract_required") is not True
        or review_input.get("force_review") is not True
        or review_input.get("options") != []
    ):
        return False

    data = review_input.get("data")
    binding = review_input.get("review_contract")
    if (
        not isinstance(data, Mapping)
        or not isinstance(binding, Mapping)
        or data.get("selection_required") is not True
        or data.get("no_default_selected") is not True
        or data.get("review_contract_required") is not True
        or review_input.get("review_contract_id") != binding.get("contract_id")
        or data.get("review_contract_id") != binding.get("contract_id")
        or data.get("review_contract") != binding
        or data.get("interaction_contract") != binding
    ):
        return False

    try:
        declared = validate_skill_selection_card(
            binding,
            data,
            allowed_skills={"host-confirmation"},
        )
    except SkillInteractionContractError:
        return False
    return bool(
        declared.get("interaction_kind") == "selection"
        and declared.get("review_type") == "host_confirmation"
        and declared.get("interaction_contract") == binding
    )


def _declared_producer_refs(
    record: Mapping[str, Any], profile: Mapping[str, Any] | None
) -> list[dict[str, Any]] | None:
    """Return one declared producer revision, including an empty revision."""

    producer = profile.get("producer") if isinstance(profile, Mapping) else None
    if not isinstance(producer, Mapping) or not _selector_matches(
        record, producer.get("selector") or {}
    ):
        return None
    roles = {
        str(item.get("role") or "").strip()
        for item in profile.get("evidence_roles") or []
        if isinstance(item, Mapping)
    }
    return [
        ref
        for ref in _verifiable_refs(record.get("output"))
        if str(ref.get("role") or "").strip() in roles
    ]


def _declared_validator_input(
    record: Mapping[str, Any], validator: Mapping[str, Any] | None
) -> str | None:
    """Return a validator's declared single artifact input, when applicable."""

    if not isinstance(validator, Mapping) or not _record_is_validator(record, validator):
        return None
    input_argument = str(validator.get("input_argument") or "").strip()
    if not input_argument:
        return ""
    tool_input = record.get("input") or record.get("tool_input")
    if not isinstance(tool_input, Mapping):
        return None
    command = str(tool_input.get("command") or "").strip()
    if not command or any(char in command for char in ";&|<>`$\r\n"):
        return None
    try:
        tokens = shlex.split(command, comments=True, posix=True)
    except ValueError:
        return None
    values: list[str] = []
    for index, token in enumerate(tokens):
        if token == input_argument and index + 1 < len(tokens):
            values.append(tokens[index + 1])
        elif token.startswith(input_argument + "="):
            values.append(token.split("=", 1)[1])
    return values[0] if len(values) == 1 and values[0].strip() else None


def _latest_validator_after_producer(
    records: list[dict[str, Any]],
    producer: Mapping[str, Any] | None,
    authority_todo_id: str,
    validator: Mapping[str, Any] | None,
) -> tuple[Mapping[str, Any] | None, str | None]:
    """Return the newest declared validator after the selected producer."""

    if not isinstance(producer, Mapping):
        return None, None
    producer_index = next(
        (index for index, record in enumerate(records) if record is producer),
        None,
    )
    if producer_index is None:
        return None, None
    latest: tuple[Mapping[str, Any], str] | None = None
    # Some canonical Skills run their deterministic validator inside the same
    # builder process and emit both the validation status and the complete
    # ``next_review`` in that one stdout payload.  Include the selected
    # producer itself in the validator timeline when (and only when) the
    # Skill-declared validator selector matches it.  A later matching record
    # still supersedes it, so a newer failure can never resurrect the embedded
    # pass from the producer.
    for record in records[producer_index:]:
        if str(record.get("todo_id") or "").strip() != authority_todo_id:
            continue
        report_path = _declared_validator_input(record, validator)
        if report_path is not None:
            latest = (record, report_path)
    return latest if latest is not None else (None, None)


def _latest_active_producer_evidence(
    records: list[dict[str, Any]],
    authority_todo_id: str,
    profile: Mapping[str, Any] | None,
) -> tuple[list[dict[str, Any]], Mapping[str, Any] | None]:
    """Select one atomic artifact set from the newest declared producer."""

    if not authority_todo_id:
        return [], None

    latest: tuple[dict[str, Any], list[dict[str, Any]]] | None = None
    for record in records:
        if str(record.get("todo_id") or "").strip() != authority_todo_id:
            continue
        refs = _declared_producer_refs(record, profile)
        if refs is not None:
            latest = (record, refs)
    if latest is None:
        return [], None
    record, refs = latest
    if not _record_is_successful(record, profile):
        # A failed newest invocation may already have overwritten stable paths;
        # never resurrect the preceding successful revision.
        return [], record
    return refs, record


def _latest_canonical_producer_selection(
    state: Mapping[str, Any],
    todo: Mapping[str, Any],
    records: list[dict[str, Any]],
    successful: list[dict[str, Any]],
    profile: Mapping[str, Any],
    validator: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Select the one producer revision and validator that may authorize review.

    This is the shared authority selector for both evidence preflight and
    producer-authored ``next_review`` hydration.  In particular, it deliberately
    keeps the newest failed producer/validator in the timeline so callers can
    never resurrect an older successful review payload.
    """

    authority_todo_id = _producer_authority_todo_id(state, todo)
    selected_refs, latest_attempt = _latest_active_producer_evidence(
        records,
        authority_todo_id,
        profile,
    )
    latest_attempt_successful = bool(
        isinstance(latest_attempt, Mapping)
        and _record_is_successful(latest_attempt, profile)
    )
    selected_producer = latest_attempt if latest_attempt_successful else None
    selected_producer_indexes = {
        index
        for index, record in enumerate(successful)
        if record is selected_producer
    }
    latest_validator, latest_validator_input = _latest_validator_after_producer(
        records,
        selected_producer,
        authority_todo_id,
        validator,
    )
    validator_records = (
        [latest_validator]
        if _validator_is_reviewable(latest_validator, validator)
        else []
    )
    return {
        "authority_todo_id": authority_todo_id,
        "selected_refs": selected_refs,
        "selected_producer": selected_producer,
        "selected_producer_indexes": selected_producer_indexes,
        "latest_producer_attempt_successful": latest_attempt_successful,
        "latest_validator": latest_validator,
        "latest_validator_input": latest_validator_input,
        "validator_records": validator_records,
    }


def _latest_per_role_evidence(
    successful: list[dict[str, Any]],
    todo: Mapping[str, Any],
    profile: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], set[int]]:
    """Select the newest active-Todo producer for each declared artifact role."""

    active_todo_id = str(todo.get("id") or "").strip()
    if not active_todo_id:
        return [], set()
    role_order = [
        str(item.get("role") or "").strip()
        for item in profile.get("evidence_roles") or []
        if isinstance(item, Mapping) and str(item.get("role") or "").strip()
    ]
    role_set = set(role_order)
    producer = profile.get("producer")

    latest_by_role: dict[str, tuple[int, list[dict[str, Any]]]] = {}
    for record_index, record in enumerate(successful):
        if str(record.get("todo_id") or "").strip() != active_todo_id:
            continue
        if (
            isinstance(producer, Mapping)
            and producer.get("reset_all_roles") is True
            and _declared_producer_payload(record, profile) is not None
        ):
            latest_by_role.clear()
        refs_by_role: dict[str, list[dict[str, Any]]] = {}
        for ref in _verifiable_refs(record.get("output")):
            role = str(ref.get("role") or "").strip().lower()
            if role in role_set:
                refs_by_role.setdefault(role, []).append(ref)
        for role, refs in refs_by_role.items():
            latest_by_role[role] = (record_index, refs)

    selected: list[dict[str, Any]] = []
    producer_indexes: set[int] = set()
    for role in role_order:
        latest = latest_by_role.get(role)
        if latest is None:
            continue
        record_index, refs = latest
        producer_indexes.add(record_index)
        selected.extend(refs)
    return selected, producer_indexes


def _latest_active_vector_evidence(
    successful: list[dict[str, Any]], todo: Mapping[str, Any]
) -> tuple[list[dict[str, Any]], set[int]]:
    """Compatibility wrapper backed entirely by the owning Skill contract."""

    contract = _review_contract(todo)
    profiles = contract.get("profiles") if isinstance(contract, Mapping) else []
    profile = next(
        (
            item
            for item in profiles or []
            if isinstance(item, Mapping)
            and item.get("revision_policy")
            == "latest_successful_producer_per_role"
        ),
        None,
    )
    if profile is None:
        profile = unique_profile_for_revision_policy(
            "latest_successful_producer_per_role"
        )
    if not isinstance(profile, Mapping):
        return [], set()
    return _latest_per_role_evidence(successful, todo, profile)


def _bounded_snapshot_items(
    priority: list[Any],
    remaining: list[Any],
) -> list[Any]:
    """Keep a complete authoritative chain, then fill the ordinary cap.

    The chain is normally seven records, but deliberately retaining all of it
    also preserves ambiguity when a malformed newest producer emits duplicate
    role references.  Generic evidence keeps the historical 24-item bound.
    """

    room = max(0, _EVIDENCE_SNAPSHOT_LIMIT - len(priority))
    return [*priority, *remaining[:room]]


def review_evidence_preflight(
    state: Mapping[str, Any],
    todo: Mapping[str, Any] | None,
    review_input: Any,
    *,
    allow_control_only_review_probe: bool = False,
) -> dict[str, Any]:
    """Return a deterministic evidence decision for an expert-review request."""

    todo = todo if isinstance(todo, Mapping) else {}
    context = _context(todo)
    expected_raw = _first_nonempty(
        todo.get("expected_outputs"), context.get("expected_outputs")
    )
    if isinstance(expected_raw, str):
        expected_outputs = [expected_raw] if expected_raw else []
    else:
        expected_outputs = [str(item) for item in (expected_raw or []) if str(item)]
    must_call_tools = bool(
        _first_nonempty(todo.get("must_call_tools"), context.get("must_call_tools"))
    )
    review_type = (
        str(review_input.get("review_type") or "").strip()
        if isinstance(review_input, Mapping)
        else ""
    )
    contract = _review_contract(todo)
    profile = review_profile(contract, review_type)
    if not profile_applies(profile, todo):
        profile = None
    declared_tools_raw = _first_nonempty(
        todo.get("tools"), context.get("tools")
    )
    declared_tools = {
        str(item).strip()
        for item in (
            [declared_tools_raw]
            if isinstance(declared_tools_raw, str)
            else declared_tools_raw or []
        )
        if str(item or "").strip()
    }
    declared_artifact_boundary = bool(
        context.get("artifact_boundary") is True
        or todo.get("artifact_boundary") is True
        or (isinstance(contract, Mapping) and contract.get("artifact_boundary") is True)
    )
    control_only_boundary = bool(
        not declared_artifact_boundary
        and _is_control_only_host_selection_boundary(
            todo,
            review_input,
            declared_tools=declared_tools,
            expected_outputs=expected_outputs,
            allow_review_probe=allow_control_only_review_probe,
        )
    )
    artifact_boundary = bool(
        (must_call_tools and not control_only_boundary)
        or declared_artifact_boundary
    )
    validator = (
        profile.get("validator")
        if isinstance(profile, Mapping) and isinstance(profile.get("validator"), Mapping)
        else contract.get("validator")
        if isinstance(contract, Mapping) and isinstance(contract.get("validator"), Mapping)
        else None
    )
    scope_ids = _scope_todo_ids(todo)
    records = _evidence_records(state, scope_ids)

    successful = [
        record
        for record in records
        if str(record.get("name") or record.get("tool_name") or "") not in _CONTROL_TOOLS
        and _record_is_successful(record, profile)
    ]
    validator_timeline = [
        record for record in records if _record_is_validator(record, validator)
    ]
    latest_validator = validator_timeline[-1] if validator_timeline else None
    validator_records = (
        [latest_validator]
        if _validator_is_reviewable(latest_validator, validator)
        else []
    )
    revision_policy = (
        str(profile.get("revision_policy") or "all_successful")
        if isinstance(profile, Mapping)
        else "all_successful"
    )
    profile_roles = (
        profile.get("evidence_roles") or [] if isinstance(profile, Mapping) else []
    )
    specialized_roles = {
        str(item.get("role") or "").strip()
        for item in profile_roles
        if isinstance(item, Mapping)
        and str(item.get("role") or "").strip()
    }
    selected_refs: list[dict[str, Any]] = []
    selected_producer_indexes: set[int] = set()
    selected_producer: Mapping[str, Any] | None = None
    producer_authority_todo_id = str(todo.get("id") or "").strip()
    latest_producer_attempt_successful = True
    latest_validator_input: str | None = None
    if isinstance(profile, Mapping) and revision_policy == "latest_successful_producer_per_role":
        selected_refs, selected_producer_indexes = _latest_per_role_evidence(
            successful, todo, profile
        )
    elif isinstance(profile, Mapping) and revision_policy == "latest_canonical_producer_attempt":
        canonical = _latest_canonical_producer_selection(
            state,
            todo,
            records,
            successful,
            profile,
            validator,
        )
        producer_authority_todo_id = str(
            canonical["authority_todo_id"] or ""
        )
        selected_refs = list(canonical["selected_refs"] or [])
        selected_producer = canonical["selected_producer"]
        selected_producer_indexes = set(
            canonical["selected_producer_indexes"] or set()
        )
        latest_producer_attempt_successful = bool(
            canonical["latest_producer_attempt_successful"]
        )
        latest_validator = canonical["latest_validator"]
        latest_validator_input = canonical["latest_validator_input"]
        validator_records = list(canonical["validator_records"] or [])

    artifact_signals: list[str] = []
    historical_specialized_signals: set[str] = set()
    ordinary_verifiable_refs: list[dict[str, Any]] = []
    seen_signal: set[str] = set()
    seen_ref: set[tuple[str, str]] = set()
    structured_product = False
    for record in successful:
        artifacts = record.get("artifacts")
        if isinstance(artifacts, list) and artifacts:
            structured_product = True
            for artifact in artifacts:
                if isinstance(artifact, Mapping):
                    path = str(artifact.get("path") or "").strip()
                    if path and path not in seen_signal:
                        seen_signal.add(path)
                        artifact_signals.append(path)
        output = record.get("output")
        structured_product = structured_product or _has_structured_product(output)
        for signal in _artifact_signals(output):
            if signal not in seen_signal:
                seen_signal.add(signal)
                artifact_signals.append(signal)
        output_refs = _verifiable_refs(output)
        for ref in output_refs:
            role = str(ref.get("role") or "").strip()
            if revision_policy != "all_successful" and role in specialized_roles:
                historical_specialized_signals.update(
                    str(ref.get(field) or "").strip()
                    for field in (
                        "path",
                        "sha256",
                        "payload_sha256",
                        "sequence_sha256",
                    )
                    if str(ref.get(field) or "").strip()
                )
                continue
            key = (str(ref["path"]), str(ref["sha256"]))
            if key not in seen_ref:
                seen_ref.add(key)
                ordinary_verifiable_refs.append(ref)

    verifiable_refs = [*selected_refs, *ordinary_verifiable_refs]
    if revision_policy == "latest_successful_producer_per_role":
        selected_paths = [
            str(ref.get("path") or "").strip()
            for ref in selected_refs
            if str(ref.get("path") or "").strip()
        ]
        snapshot_artifact_signals = _bounded_snapshot_items(
            list(dict.fromkeys(selected_paths)),
            [signal for signal in artifact_signals if signal not in selected_paths],
        )
        prioritized_successful = [
            record
            for index, record in enumerate(successful)
            if index in selected_producer_indexes
        ]
        ordinary_successful = [
            record
            for index, record in enumerate(successful)
            if index not in selected_producer_indexes
        ]
        snapshot_successful = _bounded_snapshot_items(
            prioritized_successful,
            ordinary_successful,
        )
        snapshot_verifiable_refs = _bounded_snapshot_items(
            selected_refs,
            ordinary_verifiable_refs,
        )
    elif revision_policy == "latest_canonical_producer_attempt":
        latest_revision_signals = []
        for ref in selected_refs:
            for field in ("path", "sha256", "payload_sha256", "sequence_sha256"):
                signal = str(ref.get(field) or "").strip()
                if signal and signal not in latest_revision_signals:
                    latest_revision_signals.append(signal)
        snapshot_artifact_signals = _bounded_snapshot_items(
            latest_revision_signals,
            [
                signal
                for signal in artifact_signals
                if signal not in historical_specialized_signals
            ],
        )
        prioritized_successful = [
            record
            for index, record in enumerate(successful)
            if index in selected_producer_indexes
        ]
        ordinary_successful = [
            record
            for index, record in enumerate(successful)
            if index not in selected_producer_indexes
            and _declared_producer_refs(record, profile) is None
        ]
        snapshot_successful = _bounded_snapshot_items(
            prioritized_successful,
            ordinary_successful,
        )
        snapshot_verifiable_refs = _bounded_snapshot_items(
            selected_refs,
            ordinary_verifiable_refs,
        )
    else:
        snapshot_artifact_signals = artifact_signals[:_EVIDENCE_SNAPSHOT_LIMIT]
        snapshot_successful = successful[:_EVIDENCE_SNAPSHOT_LIMIT]
        snapshot_verifiable_refs = verifiable_refs[:_EVIDENCE_SNAPSHOT_LIMIT]

    # A model-authored review card may *refer to* runtime evidence, but it may
    # never create that evidence.  Keep review refs separate so an invented
    # path+digest cannot satisfy the artifact gate or become persisted lineage.
    review_refs = _verifiable_refs(review_input)
    runtime_ref_keys = {
        (str(ref["path"]), str(ref["sha256"])) for ref in verifiable_refs
    }
    unbound_review_refs = [
        ref
        for ref in review_refs
        if (str(ref["path"]), str(ref["sha256"])) not in runtime_ref_keys
    ]
    unbound_review_artifact_refs = [
        ref
        for ref in unbound_review_refs
        if not _is_review_control_plane_ref(ref, contract)
    ]

    requires_validator = artifact_boundary and _validator_required(contract)
    authority_declaration = (
        profile.get("authority_binding") if isinstance(profile, Mapping) else None
    )
    authority = (
        _authority_evidence(
            str(authority_declaration.get("provider") or ""), state, todo
        )
        if isinstance(authority_declaration, Mapping)
        else {}
    )
    has_receipt_backed_authority = bool(
        isinstance(authority_declaration, Mapping)
        and all(
            _authority_field_valid(field, authority.get(field))
            for field in authority_declaration.get("required_authority_fields") or []
        )
    )
    binding_records = [
        successful[index]
        for index in sorted(selected_producer_indexes)
    ]
    binding_matches = [
        _declared_binding_match(
            record.get("output"),
            authority=authority,
            declaration=authority_declaration,
        )
        for record in binding_records
        if isinstance(authority_declaration, Mapping)
    ]
    comparison_snapshot = {
        str(comparison.get("snapshot_key") or ""): bool(
            has_receipt_backed_authority
            and any(
                match.get(str(comparison.get("snapshot_key") or "")) is True
                for match in binding_matches
            )
        )
        for comparison in (
            authority_declaration.get("comparisons") or []
            if isinstance(authority_declaration, Mapping)
            else []
        )
        if isinstance(comparison, Mapping)
    }
    has_authority_binding = bool(
        has_receipt_backed_authority
        and any(item["exact_match"] for item in binding_matches)
    )
    has_latest_revision = bool(
        revision_policy != "latest_canonical_producer_attempt"
        or _declared_revision_is_complete(selected_refs, profile or {})
    )
    validator_role = (
        str(validator.get("binds_to_role") or "").strip()
        if isinstance(validator, Mapping)
        else ""
    )
    selected_validator_refs = [
        ref for ref in selected_refs if str(ref.get("role") or "").strip() == validator_role
    ]
    has_latest_validation = bool(
        revision_policy != "latest_canonical_producer_attempt"
        or (
            bool(validator_records)
            and (
                not validator_role
                or (
                    len(selected_validator_refs) == 1
                    and latest_validator_input
                    == str(selected_validator_refs[0].get("path") or "").strip()
                )
            )
        )
    )
    has_artifact_output = bool(artifact_signals or verifiable_refs or structured_product)
    has_review_payload = bool(_review_payload_has_data(review_input) or verifiable_refs)
    expected_output_artifact_roles, missing_expected_outputs = (
        _canonical_manifest_expected_output_requirements(
            todo,
            expected_outputs,
            verifiable_refs,
        )
    )

    missing: list[str] = []
    if must_call_tools and not control_only_boundary and not successful:
        missing.append("successful_substantive_tool")
    if artifact_boundary and expected_outputs and not has_artifact_output:
        missing.append("artifact_output")
    missing.extend(
        f"missing_expected_output:{output}"
        for output in missing_expected_outputs
    )
    if requires_validator and not validator_records:
        missing.append("validator_pass")
    if requires_validator and not verifiable_refs:
        missing.append("verifiable_artifact_ref")
    if requires_validator and not has_review_payload:
        missing.append("review_payload")
    # A review card may describe runtime evidence, but every path+digest pair
    # it exposes must be one the active Todo actually produced.  Keeping
    # unbound refs only in the diagnostic snapshot lets a stale validator or a
    # model-authored card show one digest to the user while the worker persists
    # a different artifact revision after approval.
    if artifact_boundary and unbound_review_artifact_refs:
        missing.append("unbound_review_artifact_ref")
    if isinstance(authority_declaration, Mapping) and not has_receipt_backed_authority:
        missing.append(str(authority_declaration.get("missing_receipt_code")))
    if isinstance(authority_declaration, Mapping) and not has_authority_binding:
        missing.append(str(authority_declaration.get("missing_binding_code")))
    if revision_policy == "latest_canonical_producer_attempt" and not has_latest_revision:
        missing.append(
            str(profile.get("revision_missing_code") or "latest_artifact_revision")
        )
    if revision_policy == "latest_canonical_producer_attempt" and not has_latest_validation:
        missing.append(
            str(profile.get("validation_missing_code") or "latest_artifact_validation")
        )

    snapshot = {
        "evidence_scope_todo_ids": scope_ids,
        "successful_tools": [
            {
                "todo_id": record.get("todo_id"),
                "tool_run_id": record.get("id") or record.get("attempt_id"),
                "tool_name": record.get("name") or record.get("tool_name"),
                "validator_pass": record in validator_records,
            }
            for record in snapshot_successful
        ],
        "artifact_signals": snapshot_artifact_signals,
        "verifiable_artifacts": snapshot_verifiable_refs,
        "review_artifact_refs": review_refs[:_EVIDENCE_SNAPSHOT_LIMIT],
        "unbound_review_artifact_refs": unbound_review_artifact_refs[
            :_EVIDENCE_SNAPSHOT_LIMIT
        ],
        "validator_pass": bool(validator_records),
        "latest_validator_status": _validator_status(latest_validator),
        "authority_binding": has_authority_binding,
        "receipt_backed_authority": has_receipt_backed_authority,
        "latest_producer_attempt_successful": latest_producer_attempt_successful,
        "latest_artifact_revision": has_latest_revision,
        "latest_artifact_validation": has_latest_validation,
        "review_integrity_contract": (
            deepcopy(contract.get("contract_ref")) if isinstance(contract, Mapping) else None
        ),
        "expected_outputs": expected_outputs,
        "expected_output_artifact_roles": expected_output_artifact_roles,
        "missing_expected_outputs": missing_expected_outputs,
        **comparison_snapshot,
    }
    namespace = (
        str(profile.get("snapshot_namespace") or "").strip()
        if isinstance(profile, Mapping)
        else ""
    )
    if namespace:
        snapshot.update(
            {
                f"{namespace}_evidence_scope_todo_id": producer_authority_todo_id,
                f"{namespace}_evidence_revision_policy": str(
                    profile.get("snapshot_revision_policy") or revision_policy
                ),
            }
        )
        if revision_policy == "latest_canonical_producer_attempt":
            snapshot.update(
                {
                    f"{namespace}_review_todo_id": str(todo.get("id") or "").strip(),
                    f"{namespace}_evidence_authority_valid": bool(
                        producer_authority_todo_id
                    ),
                    f"latest_{namespace}_attempt_successful": latest_producer_attempt_successful,
                    f"latest_{namespace}_artifact_revision": has_latest_revision,
                    f"latest_{namespace}_validation": has_latest_validation,
                }
            )
    if isinstance(authority_declaration, Mapping):
        for source, target in (
            authority_declaration.get("snapshot_aliases") or {}
        ).items():
            if source in snapshot:
                snapshot[str(target)] = snapshot[source]
    return {
        "ok": not missing,
        "applicable": artifact_boundary,
        "missing_evidence": missing,
        "snapshot": snapshot,
        "instruction": (
            "The declared review-integrity contract is not yet satisfied. Run the "
            "Skill-declared producer and validator, then bind the review card to "
            "the exact artifact path and sha256 before retrying the review."
        ),
    }


def latest_producer_next_review_input(
    state: Mapping[str, Any],
    todo: Mapping[str, Any] | None,
    review_type: str,
) -> dict[str, Any] | None:
    """Return one trusted producer-authored review input from durable state.

    The helper is intentionally contract-driven rather than review-name or
    Skill-name driven.  It applies only to a review-integrity profile whose
    revision policy selects the latest canonical producer attempt and whose
    validator emits a complete, contract-bound ``next_review`` object.  The
    returned mapping is an opaque deep copy of that object with only its routing
    ``tool`` field removed for use as ``request_expert_review`` arguments.

    A failed newest producer or validator, a validator for an older artifact
    revision, or an arbitrary cross-Todo record returns ``None``.  Older success
    is never used as fallback.
    """

    if not isinstance(todo, Mapping) or not isinstance(review_type, str):
        return None
    if not review_type or review_type != review_type.strip():
        return None

    contract = _review_contract(todo)
    profile = review_profile(contract, review_type)
    if (
        not isinstance(contract, Mapping)
        or not isinstance(profile, Mapping)
        or not profile_applies(profile, todo)
        or str(profile.get("revision_policy") or "")
        != "latest_canonical_producer_attempt"
    ):
        return None
    validator = (
        profile.get("validator")
        if isinstance(profile.get("validator"), Mapping)
        else contract.get("validator")
        if isinstance(contract.get("validator"), Mapping)
        else None
    )
    if not isinstance(validator, Mapping):
        return None

    records = _evidence_records(state, _scope_todo_ids(todo))
    successful = [
        record
        for record in records
        if str(record.get("name") or record.get("tool_name") or "")
        not in _CONTROL_TOOLS
        and _record_is_successful(record, profile)
    ]
    canonical = _latest_canonical_producer_selection(
        state,
        todo,
        records,
        successful,
        profile,
        validator,
    )
    selected_refs = list(canonical.get("selected_refs") or [])
    latest_validator = canonical.get("latest_validator")
    latest_validator_input = str(
        canonical.get("latest_validator_input") or ""
    ).strip()
    if (
        not canonical.get("latest_producer_attempt_successful")
        or not _declared_revision_is_complete(selected_refs, profile)
        or not isinstance(latest_validator, Mapping)
        or not _record_is_successful(latest_validator, profile)
        or not _validator_is_reviewable(latest_validator, validator)
    ):
        return None

    validator_role = str(validator.get("binds_to_role") or "").strip()
    if validator_role:
        validator_refs = [
            ref
            for ref in selected_refs
            if str(ref.get("role") or "").strip() == validator_role
        ]
        if (
            len(validator_refs) != 1
            or latest_validator_input
            != str(validator_refs[0].get("path") or "").strip()
        ):
            return None

    producer_payloads = [
        payload
        for payload in _record_payloads(latest_validator)
        if isinstance(payload.get("next_review"), Mapping)
    ]
    if len(producer_payloads) != 1:
        return None
    next_review = producer_payloads[0]["next_review"]
    if (
        not isinstance(next_review, Mapping)
        or next_review.get("tool") != "request_expert_review"
        or next_review.get("review_type") != review_type
        or not isinstance(next_review.get("summary"), str)
        or not isinstance(next_review.get("reasoning"), str)
        or not isinstance(next_review.get("data"), Mapping)
        or not isinstance(next_review.get("options"), list)
        or next_review.get("review_contract_required") is not True
    ):
        return None

    data = next_review["data"]
    binding = next_review.get("review_contract")
    contract_id = str(next_review.get("review_contract_id") or "").strip()
    if (
        not isinstance(binding, Mapping)
        or not contract_id
        or str(binding.get("contract_id") or "").strip() != contract_id
        or data.get("review_contract_required") is not True
        or data.get("review_contract_id") != contract_id
        or data.get("review_contract") != binding
        or data.get("interaction_contract") != binding
    ):
        return None

    stage_skill = _stage_skill(todo)
    if not stage_skill:
        return None
    try:
        materialized = materialize_skill_review_interaction(
            binding,
            data=data,
            options=next_review.get("options"),
            allowed_skills={stage_skill},
        )
    except SkillInteractionContractError:
        return None
    if (
        materialized.get("review_type") != review_type
        or materialized.get("summary") != next_review.get("summary")
        or materialized.get("reasoning") != next_review.get("reasoning")
        or materialized.get("interaction_contract") != binding
    ):
        return None

    review_input = deepcopy(dict(next_review))
    review_input.pop("tool", None)
    # Reuse the full evidence gate after selecting the exact producer payload so
    # authority receipts and artifact bindings cannot diverge from hydration.
    if not review_evidence_preflight(state, todo, review_input).get("ok"):
        return None
    return review_input


def producer_next_review_policy_applies(
    todo: Mapping[str, Any] | None,
    review_type: str,
) -> bool:
    """Return whether this review must use the latest producer payload.

    This is the policy-only companion to
    :func:`latest_producer_next_review_input`.  Callers use it to distinguish
    an inapplicable review profile from an applicable profile whose newest
    producer/validator evidence is missing or stale.
    """

    if not isinstance(todo, Mapping) or not isinstance(review_type, str):
        return False
    if not review_type or review_type != review_type.strip():
        return False
    contract = _review_contract(todo)
    profile = review_profile(contract, review_type)
    return bool(
        isinstance(contract, Mapping)
        and isinstance(profile, Mapping)
        and profile_applies(profile, todo)
        and str(profile.get("revision_policy") or "")
        == "latest_canonical_producer_attempt"
    )


def attach_review_runtime_evidence(
    review_input: Mapping[str, Any], preflight: Mapping[str, Any]
) -> dict[str, Any]:
    """Attach a stable, non-prose evidence snapshot to the exact review card."""

    enriched = deepcopy(dict(review_input))
    if not preflight.get("applicable"):
        return enriched
    data = enriched.get("data")
    data = deepcopy(dict(data)) if isinstance(data, Mapping) else {}
    data["runtime_evidence"] = deepcopy(preflight.get("snapshot") or {})
    enriched["data"] = data
    return enriched
