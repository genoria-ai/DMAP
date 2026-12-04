"""Exact control-plane contract for multi-target sequence-panel selection."""

from __future__ import annotations

import copy
import hashlib
import json
import posixpath
import re
from pathlib import Path, PurePosixPath
from typing import Any, Mapping

from agent_worker.gene_assembly_phase_contract import (
    gene_assembly_phase_contract_identity,
    load_gene_assembly_phase_contract,
)
from agent_worker.host_confirmation import (
    latest_approved_sequence_identity_evidence,
)
from agent_worker.workspace_artifacts import normalize_workspace_relative_path
from infra.public_artifact import is_public_artifact_key, normalize_sha256


PANEL_TODO_TYPE = "sequence_panel_selection"
PANEL_STAGE = "sequence_panel_selection"
PANEL_STAGE_SKILL = "sequence-panel-selection"
PANEL_REVIEW_TYPE = "sequence_selection"
PANEL_EXPECTED_OUTPUTS = ["sequence_panel_selection_receipt"]
PANEL_ALLOWED_TOOLS = [
    "read_skill_file",
    "run_command",
    "request_expert_review",
]
PANEL_INTERACTION_OWNER = "gene-assembly-workflow"
PANEL_INTERACTION_CONTRACT_ID = (
    "gene-assembly-workflow.sequence-panel-selection.v1"
)
PANEL_INTERACTION_ID = "candidate_panel_selection"
PANEL_INTERACTION_PATH = (
    "skills/gene-assembly-workflow/contracts/sequence_panel_selection.v1.json"
)
_SHA256_RE = re.compile(r"^(?:sha256:)?[0-9a-f]{64}$")
_STRICT_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_GENE_WORKFLOW = "gene-assembly-workflow"
_PANEL_GATE_CODE = "sequence_panel_selection_required"
_REPO_ROOT = Path(__file__).resolve().parents[1]


def _context(todo: Mapping[str, Any]) -> Mapping[str, Any]:
    value = todo.get("context")
    return value if isinstance(value, Mapping) else {}


def _one_consistent_value(
    todo: Mapping[str, Any],
    field: str,
) -> Any:
    context = _context(todo)
    values = [
        value
        for value in (todo.get(field), context.get(field))
        if value not in (None, "", [], {})
    ]
    if not values:
        return None
    first = values[0]
    return first if all(value == first for value in values[1:]) else None


def _normalized_sha256(value: Any) -> str | None:
    digest = str(value or "").strip().lower()
    if _SHA256_RE.fullmatch(digest) is None:
        return None
    return digest.removeprefix("sha256:")


def _strict_sha256(value: Any) -> str | None:
    digest = normalize_sha256(value)
    return digest if digest and _STRICT_SHA256_RE.fullmatch(digest) else None


def _bucket_file_path(value: Any) -> str | None:
    path = str(value or "").strip()
    parsed = PurePosixPath(path)
    if (
        not path.startswith("/home/user/bucket/")
        or ".." in parsed.parts
        or path.endswith("/")
        or any(character in path for character in "\r\n\x00")
    ):
        return None
    return path


def _artifact_key(value: Any) -> str | None:
    key = normalize_workspace_relative_path(str(value or ""))
    return key if key and is_public_artifact_key(key) else None


def _absolute_bucket_artifact_path(value: Any) -> tuple[str, str] | None:
    raw = str(value or "").strip()
    if not raw or any(character in raw for character in "\r\n\x00"):
        return None
    if raw.startswith("/home/user/bucket/"):
        absolute = posixpath.normpath(raw)
    elif raw.startswith("/"):
        return None
    else:
        absolute = posixpath.normpath(posixpath.join("/home/user/bucket", raw))
    path = _bucket_file_path(absolute)
    key = _artifact_key(path)
    return (path, key) if path and key else None


def _todo_value(todo: Mapping[str, Any], field: str) -> Any:
    value = todo.get(field)
    return value if value not in (None, "", [], {}) else _context(todo).get(field)


def _todo_target(todo: Mapping[str, Any]) -> str:
    context = _context(todo)
    return str(
        todo.get("requested_target")
        or todo.get("target")
        or context.get("requested_target")
        or context.get("target")
        or ""
    ).strip()


def _panel_declaration() -> dict[str, Any] | None:
    declarations = [
        item
        for item in load_gene_assembly_phase_contract()["planner_binding"].get(
            "auxiliary_todos", []
        )
        if isinstance(item, Mapping) and item.get("todo_type") == PANEL_TODO_TYPE
    ]
    return copy.deepcopy(dict(declarations[0])) if len(declarations) == 1 else None


def sequence_panel_is_explicitly_requested(todo: Any) -> bool:
    """Accept only the manifest-declared typed opt-in, never target-count inference."""

    if not isinstance(todo, Mapping):
        return False
    declaration = _panel_declaration()
    activation = declaration.get("activation") if declaration else None
    if not isinstance(activation, Mapping):
        return False
    return bool(
        _todo_value(todo, "workflow") == _GENE_WORKFLOW
        and _todo_value(todo, str(activation["context_flag"]))
        == activation["required_value"]
        and _todo_value(todo, str(activation["source_field"]))
        == activation["source_value"]
    )


def _panel_source_binding(value: Any) -> dict[str, str] | None:
    if not isinstance(value, Mapping):
        return None
    todo_id = str(value.get("todo_id") or "").strip()
    workflow_run_id = str(value.get("workflow_run_id") or "").strip()
    workflow_instance_id = str(value.get("workflow_instance_id") or "").strip()
    requested_target = str(value.get("requested_target") or "").strip()
    accession = str(value.get("accession") or "").strip()
    path_and_key = _absolute_bucket_artifact_path(
        value.get("approved_identity_path")
    )
    declared_key = _artifact_key(value.get("approved_identity_artifact_key"))
    digest = _strict_sha256(value.get("approved_identity_sha256"))
    selected_sequence_sha256 = _strict_sha256(
        value.get("selected_sequence_sha256")
    )
    if not all(
        (
            todo_id,
            workflow_run_id,
            workflow_instance_id,
            requested_target,
            accession,
            path_and_key,
            declared_key,
            digest,
            selected_sequence_sha256,
        )
    ):
        return None
    assert (
        path_and_key is not None
        and digest is not None
        and selected_sequence_sha256 is not None
    )
    if declared_key != path_and_key[1]:
        return None
    return {
        "todo_id": todo_id,
        "workflow_run_id": workflow_run_id,
        "workflow_instance_id": workflow_instance_id,
        "requested_target": requested_target,
        "accession": accession,
        "approved_identity_path": path_and_key[0],
        "approved_identity_artifact_key": declared_key,
        "approved_identity_sha256": digest,
        "selected_sequence_sha256": selected_sequence_sha256,
    }


def sequence_panel_source_bindings(todo: Any) -> list[dict[str, str]]:
    if not isinstance(todo, Mapping):
        return []
    context = _context(todo)
    raw_sources = context.get("sequence_panel_sources")
    if isinstance(raw_sources, list) and raw_sources:
        values = [_panel_source_binding(value) for value in raw_sources]
    else:
        numbered_sources = [
            (int(match.group(1)), value)
            for key, value in context.items()
            if (
                match := re.fullmatch(r"sequence_panel_source_([1-9][0-9]*)", str(key))
            )
        ]
        values = [
            _panel_source_binding(value)
            for _index, value in sorted(numbered_sources)
        ]
    if any(value is None for value in values):
        return []
    sources = [dict(value) for value in values if value is not None]
    declaration = _panel_declaration()
    minimum = int(
        ((declaration or {}).get("ordering") or {}).get(
            "minimum_completed_targets", 1
        )
    )
    panel_run_id = str(_todo_value(todo, "workflow_run_id") or "").strip()
    if (
        len(sources) < minimum
        or len({item["todo_id"] for item in sources}) != len(sources)
        or len({item["workflow_instance_id"] for item in sources}) != len(sources)
        or len({item["approved_identity_artifact_key"] for item in sources})
        != len(sources)
        or not panel_run_id
        or {item["workflow_run_id"] for item in sources} != {panel_run_id}
    ):
        return []
    return sources


def _source_from_approved_identity(
    state: Mapping[str, Any], todo: Mapping[str, Any]
) -> dict[str, str] | None:
    if str(todo.get("status") or "") != "done":
        return None
    declaration = _panel_declaration()
    ordering = declaration.get("ordering") if declaration else None
    if not isinstance(ordering, Mapping) or str(
        _todo_value(todo, "phase_id") or ""
    ) != str(ordering.get("after_each_target_phase_id") or ""):
        return None
    if not sequence_panel_is_explicitly_requested(todo):
        return None
    workflow_run_id = str(_todo_value(todo, "workflow_run_id") or "").strip()
    workflow_instance_id = str(
        _todo_value(todo, "workflow_instance_id") or ""
    ).strip()
    requested_target = _todo_target(todo)
    if not all((workflow_run_id, workflow_instance_id, requested_target)):
        return None
    evidence = latest_approved_sequence_identity_evidence(state, todo)
    if str(evidence.get("source_review_todo_id") or "") != str(
        todo.get("id") or ""
    ):
        return None
    path_and_key = _absolute_bucket_artifact_path(
        evidence.get("approved_identity_path")
    )
    approved_sha256 = _strict_sha256(evidence.get("approved_identity_sha256"))
    selected_sha256 = _strict_sha256(evidence.get("selected_sequence_sha256"))
    review_data = evidence.get("review_data")
    review_data = review_data if isinstance(review_data, Mapping) else {}
    identity = review_data.get("sequence_identity")
    identity = identity if isinstance(identity, Mapping) else {}
    source = review_data.get("source")
    source = source if isinstance(source, Mapping) else {}
    reviewed_target = str(
        review_data.get("requested_target")
        or review_data.get("requested_variant")
        or identity.get("requested_target")
        or ""
    ).strip()
    accession = str(
        source.get("accession_version")
        or source.get("accession")
        or identity.get("source_accession")
        or ""
    ).strip()
    if (
        path_and_key is None
        or approved_sha256 is None
        or selected_sha256 is None
        or not reviewed_target
        or reviewed_target.casefold() != requested_target.casefold()
        or not accession
    ):
        return None
    return {
        "todo_id": str(todo.get("id") or ""),
        "workflow": _GENE_WORKFLOW,
        "workflow_run_id": workflow_run_id,
        "workflow_instance_id": workflow_instance_id,
        "requested_target": requested_target,
        "accession": accession,
        "approved_identity_path": path_and_key[0],
        "approved_identity_artifact_key": path_and_key[1],
        "approved_identity_sha256": approved_sha256,
        "selected_sequence_sha256": selected_sha256,
    }


def _panel_materialization_key(sources: list[dict[str, str]]) -> str:
    payload = [
        {
            "todo_id": item["todo_id"],
            "workflow_run_id": item["workflow_run_id"],
            "workflow_instance_id": item["workflow_instance_id"],
            "requested_target": item["requested_target"],
            "approved_identity_artifact_key": item[
                "approved_identity_artifact_key"
            ],
            "approved_identity_sha256": item["approved_identity_sha256"],
        }
        for item in sources
    ]
    return hashlib.sha256(
        json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()


def materialize_sequence_panel_control_todo(
    state: Mapping[str, Any], todos: list[dict[str, Any]]
) -> bool:
    """Insert one phase-free control Todo after every requested identity closes."""

    declaration = _panel_declaration()
    if declaration is None:
        return False
    state_with_todos = {**dict(state), "todos": todos}
    grouped: dict[tuple[str, str], list[tuple[int, dict[str, str]]]] = {}
    for index, todo in enumerate(todos):
        if not isinstance(todo, Mapping):
            continue
        source = _source_from_approved_identity(state_with_todos, todo)
        if source is None:
            continue
        grouped.setdefault(
            (source["workflow"], source["workflow_run_id"]), []
        ).append((index, source))

    for (workflow, workflow_run_id), indexed_sources in grouped.items():
        minimum = int(declaration["ordering"]["minimum_completed_targets"])
        phase_identity_todos = [
            todo
            for todo in todos
            if isinstance(todo, Mapping)
            and str(_todo_value(todo, "workflow") or "") == workflow
            and str(_todo_value(todo, "workflow_run_id") or "")
            == workflow_run_id
            and str(_todo_value(todo, "phase_id") or "")
            == str(declaration["ordering"]["after_each_target_phase_id"])
            and sequence_panel_is_explicitly_requested(todo)
        ]
        has_selected_identity_children = any(
            str(_todo_value(todo, "sequence_phase_role") or "").strip()
            == "selected_identity"
            for todo in phase_identity_todos
        )
        requested_identity_todos = [
            todo
            for todo in phase_identity_todos
            if (
                not has_selected_identity_children
                or str(_todo_value(todo, "sequence_phase_role") or "").strip()
                == "selected_identity"
            )
        ]
        # A candidate-panel run retains the original discovery Todos as
        # durable evidence and adds one selected-identity Todo per chosen row.
        # Once selected children exist, only that cohort is a panel
        # prerequisite; legacy single-cohort plans without the role marker
        # continue to use their original identity Todos.
        if (
            len(indexed_sources) < minimum
            or len(indexed_sources) != len(requested_identity_todos)
            or any(str(todo.get("status") or "") != "done" for todo in requested_identity_todos)
        ):
            continue
        sources = [item[1] for item in sorted(indexed_sources)]
        if (
            len({item["todo_id"] for item in sources}) != len(sources)
            or len({item["workflow_instance_id"] for item in sources})
            != len(sources)
            or len({item["approved_identity_artifact_key"] for item in sources})
            != len(sources)
        ):
            continue
        source_ids = [item["todo_id"] for item in sources]
        existing_panels = [
            item
            for item in todos
            if str(_todo_value(item, "todo_type") or "") == PANEL_TODO_TYPE
            and str(_todo_value(item, "workflow_run_id") or "")
            == workflow_run_id
        ]
        if existing_panels:
            # Replay is idempotent. A conflicting control Todo in the same Run
            # is a fail-closed condition and must not be hidden by a duplicate.
            return False

        digest = _panel_materialization_key(sources)
        relative_dir = f"sequence_panels/{digest[:20]}"
        candidates_key = f"{relative_dir}/sequence_panel_candidates.json"
        review_key = f"{relative_dir}/sequence_panel_review.json"
        candidates_path = f"/home/user/bucket/{candidates_key}"
        review_path = f"/home/user/bucket/{review_key}"
        source_context = {
            f"sequence_panel_source_{index}": {
                "todo_id": source["todo_id"],
                "workflow_run_id": source["workflow_run_id"],
                "workflow_instance_id": source["workflow_instance_id"],
                "requested_target": source["requested_target"],
                "accession": source["accession"],
                "approved_identity_path": source["approved_identity_path"],
                "approved_identity_artifact_key": source[
                    "approved_identity_artifact_key"
                ],
                "approved_identity_sha256": source["approved_identity_sha256"],
                "selected_sequence_sha256": source[
                    "selected_sequence_sha256"
                ],
            }
            for index, source in enumerate(sources, start=1)
        }
        source_list = [copy.deepcopy(value) for value in source_context.values()]
        candidate_workflow_bindings = [
            {
                "source_identity_todo_id": source["todo_id"],
                "workflow_run_id": source["workflow_run_id"],
                "workflow_instance_id": source["workflow_instance_id"],
                "requested_target": source["requested_target"],
                "accession": source["accession"],
                "sequence_sha256": source["selected_sequence_sha256"].removeprefix(
                    "sha256:"
                ),
                "approved_identity_artifact_key": source[
                    "approved_identity_artifact_key"
                ],
                "approved_identity_sha256": source[
                    "approved_identity_sha256"
                ],
            }
            for source in sources
        ]
        context = {
            **dict(declaration["context_bindings"]),
            **source_context,
            "workflow": workflow,
            "workflow_run_id": workflow_run_id,
            "workflow_instance_id": f"gene-assembly-panel:{workflow_run_id}",
            "todo_type": declaration["todo_type"],
            "stage": declaration["stage"],
            "stage_skill": declaration["stage_skill"],
            "skills": list(declaration["skills"]),
            "tools": list(declaration["tools"]),
            "review_type": declaration["review_type"],
            "expected_outputs": list(declaration["expected_outputs"]),
            "must_call_tools": True,
            "plan_only": False,
            "sequence_panel_requested": True,
            "sequence_panel_request_source": "explicit_request",
            "source_identity_todo_ids": source_ids,
            "sequence_panel_sources": source_list,
            "sequence_panel_candidate_workflow_bindings": (
                candidate_workflow_bindings
            ),
            "sequence_panel_candidates_output_path": candidates_path,
            "sequence_panel_candidates_artifact_key": candidates_key,
            "sequence_panel_review_output_path": review_path,
            "sequence_panel_review_artifact_key": review_key,
            "panel_materialization_sha256": "sha256:" + digest,
            "phase_contract_binding": gene_assembly_phase_contract_identity(),
        }
        panel_todo = {
            "id": f"sequence-panel-{digest[:16]}",
            "name": "Select sequence targets for the panel",
            "description": (
                "Build the hash-bound sequence candidate set and record every "
                "independent identity workflow selected by the user."
            ),
            "status": "pending",
            "result": None,
            "skills": list(declaration["skills"]),
            "tools": list(declaration["tools"]),
            "workflow": workflow,
            "workflow_run_id": workflow_run_id,
            "workflow_instance_id": context["workflow_instance_id"],
            "todo_type": declaration["todo_type"],
            "stage": declaration["stage"],
            "stage_skill": declaration["stage_skill"],
            "validation_status": "unknown",
            "context": context,
        }
        before_phase = str(declaration["ordering"]["before_phase_id"])
        source_indices = {index for index, _source in indexed_sources}
        insertion_index = next(
            (
                index
                for index, todo in enumerate(todos)
                if index not in source_indices
                and str(_todo_value(todo, "workflow_run_id") or "")
                == workflow_run_id
                and str(_todo_value(todo, "phase_id") or "") == before_phase
            ),
            max(source_indices) + 1,
        )
        todos.insert(insertion_index, panel_todo)
        return True
    return False


def sequence_panel_interaction_binding_matches(binding: Any) -> bool:
    """Match the one gene-owned interaction delegated to the panel Skill."""

    if not isinstance(binding, Mapping):
        return False
    digest = str(binding.get("sha256") or "").strip().lower()
    try:
        contract_path = (_REPO_ROOT / PANEL_INTERACTION_PATH).resolve(strict=True)
        owner_root = (_REPO_ROOT / "skills" / PANEL_INTERACTION_OWNER).resolve(
            strict=True
        )
        if not contract_path.is_relative_to(owner_root) or not contract_path.is_file():
            return False
        raw = contract_path.read_bytes()
        manifest = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    actual_digest = "sha256:" + hashlib.sha256(raw).hexdigest()
    return bool(
        binding.get("schema_version") == "skill_interaction_binding.v1"
        and binding.get("owner_skill") == PANEL_INTERACTION_OWNER
        and binding.get("contract_id") == PANEL_INTERACTION_CONTRACT_ID
        and binding.get("interaction_id") == PANEL_INTERACTION_ID
        and binding.get("path") == PANEL_INTERACTION_PATH
        and digest == actual_digest
        and isinstance(manifest, Mapping)
        and manifest.get("schema_version") == "skill_interaction_contract.v1"
        and manifest.get("owner_skill") == PANEL_INTERACTION_OWNER
        and manifest.get("contract_id") == PANEL_INTERACTION_CONTRACT_ID
        and isinstance(manifest.get("interactions"), Mapping)
        and PANEL_INTERACTION_ID in manifest["interactions"]
    )


def sequence_panel_candidates_artifact(
    todo: Mapping[str, Any],
    review_input: Any = None,
) -> dict[str, str] | None:
    """Return the public candidate artifact ref emitted by the canonical producer."""

    context = _context(todo)
    data = (
        review_input.get("data")
        if isinstance(review_input, Mapping)
        and isinstance(review_input.get("data"), Mapping)
        else {}
    )
    artifact = data.get("source_artifact")
    if not isinstance(artifact, Mapping):
        artifact = context.get("sequence_panel_candidates_artifact")
    if not isinstance(artifact, Mapping):
        return None
    artifact_key = _artifact_key(artifact.get("artifact_key"))
    artifact_sha = _strict_sha256(artifact.get("sha256"))
    expected_key = _artifact_key(
        context.get("sequence_panel_candidates_artifact_key")
    )
    if (
        artifact.get("schema_version") != "sequence_panel_candidates.v1"
        or "path" in artifact
        or artifact_key is None
        or artifact_sha is None
        or expected_key is None
        or artifact_key != expected_key
    ):
        return None
    return {
        "schema_version": "sequence_panel_candidates.v1",
        "artifact_key": artifact_key,
        "sha256": artifact_sha,
    }


def _declared_output_path_and_key(
    context: Mapping[str, Any], *, kind: str
) -> tuple[str, str] | None:
    path = _bucket_file_path(context.get(f"sequence_panel_{kind}_output_path"))
    key = _artifact_key(context.get(f"sequence_panel_{kind}_artifact_key"))
    if path is None or key is None or normalize_workspace_relative_path(path) != key:
        return None
    return path, key


def sequence_panel_control_todo_is_valid(todo: Any) -> bool:
    """Recognize only the manifest-owned phase-free selection control Todo."""

    if not isinstance(todo, Mapping):
        return False
    context = _context(todo)
    skills = [
        str(item or "").strip()
        for item in (todo.get("skills") or context.get("skills") or [])
        if str(item or "").strip()
    ]
    tools = [
        str(item or "").strip()
        for item in (todo.get("tools") or context.get("tools") or [])
        if str(item or "").strip()
    ]
    expected_outputs = _one_consistent_value(todo, "expected_outputs")
    sources = sequence_panel_source_bindings(todo)
    source_ids = context.get("source_identity_todo_ids")
    candidate_bindings = context.get("sequence_panel_candidate_workflow_bindings")
    expected_candidate_bindings = [
        {
            "source_identity_todo_id": source["todo_id"],
            "workflow_run_id": source["workflow_run_id"],
            "workflow_instance_id": source["workflow_instance_id"],
            "requested_target": source["requested_target"],
            "accession": source["accession"],
            "sequence_sha256": source["selected_sequence_sha256"].removeprefix(
                "sha256:"
            ),
            "approved_identity_artifact_key": source[
                "approved_identity_artifact_key"
            ],
            "approved_identity_sha256": source["approved_identity_sha256"],
        }
        for source in sources
    ]
    contract_binding = context.get("phase_contract_binding")
    return bool(
        _one_consistent_value(todo, "workflow") == _GENE_WORKFLOW
        and _one_consistent_value(todo, "todo_type") == PANEL_TODO_TYPE
        and _one_consistent_value(todo, "stage") == PANEL_STAGE
        and _one_consistent_value(todo, "stage_skill") == PANEL_STAGE_SKILL
        and _one_consistent_value(todo, "review_type") == PANEL_REVIEW_TYPE
        and skills == [PANEL_STAGE_SKILL]
        and tools == PANEL_ALLOWED_TOOLS
        and expected_outputs == PANEL_EXPECTED_OUTPUTS
        and context.get("selection_control_only") is True
        and context.get("phase_policy") == "control_only_no_phase"
        and context.get("plan_only") is False
        and context.get("must_call_tools") is True
        and sequence_panel_is_explicitly_requested(todo)
        and len(sources)
        >= int(
            ((_panel_declaration() or {}).get("ordering") or {}).get(
                "minimum_completed_targets", 1
            )
        )
        and context.get("sequence_panel_sources")
        == [
            {
                "todo_id": source["todo_id"],
                "workflow_run_id": source["workflow_run_id"],
                "workflow_instance_id": source["workflow_instance_id"],
                "requested_target": source["requested_target"],
                "accession": source["accession"],
                "approved_identity_path": source["approved_identity_path"],
                "approved_identity_artifact_key": source[
                    "approved_identity_artifact_key"
                ],
                "approved_identity_sha256": source["approved_identity_sha256"],
                "selected_sequence_sha256": source[
                    "selected_sequence_sha256"
                ],
            }
            for source in sources
        ]
        and source_ids == [source["todo_id"] for source in sources]
        and candidate_bindings == expected_candidate_bindings
        and _declared_output_path_and_key(context, kind="candidates") is not None
        and _declared_output_path_and_key(context, kind="review") is not None
        and isinstance(contract_binding, Mapping)
        and dict(contract_binding) == gene_assembly_phase_contract_identity()
        and not str(todo.get("phase_id") or context.get("phase_id") or "").strip()
    )


def _review_binding(review_input: Any) -> Mapping[str, Any] | None:
    if not isinstance(review_input, Mapping):
        return None
    data = review_input.get("data")
    layers = [data, review_input] if isinstance(data, Mapping) else [review_input]
    bindings: list[Mapping[str, Any]] = []
    for layer in layers:
        if not isinstance(layer, Mapping):
            continue
        for field in ("interaction_contract", "review_contract"):
            value = layer.get(field)
            if isinstance(value, Mapping):
                bindings.append(value)
    if not bindings or any(dict(item) != dict(bindings[0]) for item in bindings[1:]):
        return None
    return bindings[0]


def sequence_panel_review_matches_todo(
    todo: Any,
    review_input: Any,
) -> bool:
    """Bind an exact panel review to its execution-ready control Todo."""

    if not sequence_panel_control_todo_is_valid(todo) or not isinstance(
        review_input, Mapping
    ):
        return False
    if review_input.get("review_type") != PANEL_REVIEW_TYPE:
        return False
    binding = _review_binding(review_input)
    if not sequence_panel_interaction_binding_matches(binding):
        return False
    data = review_input.get("data")
    if not isinstance(data, Mapping):
        return False
    candidates = data.get("candidates")
    sources = sequence_panel_source_bindings(todo)
    if not isinstance(candidates, list) or len(candidates) != len(sources):
        return False
    if "selection_maximum" in data and (
        isinstance(data["selection_maximum"], bool)
        or not isinstance(data["selection_maximum"], int)
        or not 1 <= data["selection_maximum"] <= 100
    ):
        return False
    sources_by_artifact = {
        (
            source["approved_identity_artifact_key"],
            source["approved_identity_sha256"],
        ): source
        for source in sources
    }
    normalized_candidates: list[dict[str, str]] = []
    matched_workflow_instances: set[str] = set()
    for candidate in candidates:
        if not isinstance(candidate, Mapping) or candidate.get("eligible") is not True:
            return False
        candidate_id = str(candidate.get("candidate_id") or "").strip()
        requested_target = str(candidate.get("requested_target") or "").strip()
        accession = str(candidate.get("accession") or "").strip()
        sequence_sha256 = str(candidate.get("sequence_sha256") or "").strip().lower()
        source_identity = candidate.get("source_identity")
        if not isinstance(source_identity, Mapping):
            return False
        source_key = _artifact_key(source_identity.get("artifact_key"))
        source_sha = _strict_sha256(source_identity.get("sha256"))
        source = sources_by_artifact.get((source_key or "", source_sha or ""))
        if (
            not candidate_id
            or not requested_target
            or not accession
            or re.fullmatch(r"[0-9a-f]{64}", sequence_sha256) is None
            or source is None
            or requested_target != source["requested_target"]
            or accession != source["accession"]
            or sequence_sha256
            != source["selected_sequence_sha256"].removeprefix("sha256:")
            or source["workflow_instance_id"] in matched_workflow_instances
        ):
            return False
        matched_workflow_instances.add(source["workflow_instance_id"])
        normalized_candidates.append(
            {
                "candidate_id": candidate_id,
                "requested_target": requested_target,
                "accession": accession,
                "sequence_sha256": sequence_sha256,
                "workflow_instance_id": source["workflow_instance_id"],
            }
        )
    if (
        len({item["candidate_id"] for item in normalized_candidates})
        != len(normalized_candidates)
        or matched_workflow_instances
        != {source["workflow_instance_id"] for source in sources}
    ):
        return False
    source_identities = data.get("source_identities")
    expected_source_identities = [
        {
            "requested_target": source["requested_target"],
            "artifact_key": source["approved_identity_artifact_key"],
            "sha256": source["approved_identity_sha256"],
        }
        for source in sources
    ]
    if source_identities != expected_source_identities:
        return False
    source = data.get("source_artifact")
    expected_source = sequence_panel_candidates_artifact(todo, review_input)
    if not isinstance(source, Mapping) or expected_source is None:
        return False
    if (
        source.get("schema_version") != expected_source["schema_version"]
        or source.get("artifact_key") != expected_source["artifact_key"]
        or _strict_sha256(source.get("sha256")) != expected_source["sha256"]
    ):
        return False
    review_artifact = data.get("review_artifact")
    expected_review = _declared_output_path_and_key(_context(todo), kind="review")
    return bool(
        isinstance(review_artifact, Mapping)
        and review_artifact.get("schema_version") == "sequence_panel_review.v1"
        and review_artifact.get("role") == "sequence_panel_review"
        and "path" not in review_artifact
        and expected_review is not None
        and _artifact_key(review_artifact.get("artifact_key")) == expected_review[1]
        and _strict_sha256(review_artifact.get("sha256")) is not None
    )


def _json_object_bytes(value: Any) -> bytes:
    return (
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")


def _loaded_json_object(raw: bytes) -> dict[str, Any] | None:
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return dict(value) if isinstance(value, Mapping) else None


def sequence_panel_artifact_byte_evidence(
    todo: Mapping[str, Any],
    review_input: Mapping[str, Any],
    artifact_bytes: Any,
) -> dict[str, dict[str, Any]] | None:
    """Verify the exact candidates/review bytes before minting authority."""

    if not isinstance(artifact_bytes, Mapping):
        return None
    context = _context(todo)
    candidates_output = _declared_output_path_and_key(context, kind="candidates")
    review_output = _declared_output_path_and_key(context, kind="review")
    data = review_input.get("data")
    if (
        candidates_output is None
        or review_output is None
        or not isinstance(data, Mapping)
    ):
        return None
    candidates_raw = artifact_bytes.get(candidates_output[0])
    review_raw = artifact_bytes.get(review_output[0])
    if not isinstance(candidates_raw, bytes) or not isinstance(review_raw, bytes):
        return None
    source_artifact = data.get("source_artifact")
    review_artifact = data.get("review_artifact")
    if not isinstance(source_artifact, Mapping) or not isinstance(
        review_artifact, Mapping
    ):
        return None
    candidates_sha = "sha256:" + hashlib.sha256(candidates_raw).hexdigest()
    review_sha = "sha256:" + hashlib.sha256(review_raw).hexdigest()
    if (
        candidates_sha != _strict_sha256(source_artifact.get("sha256"))
        or review_sha != _strict_sha256(review_artifact.get("sha256"))
    ):
        return None
    candidates_payload = _loaded_json_object(candidates_raw)
    review_payload = _loaded_json_object(review_raw)
    expected_candidates_payload = {
        "schema_version": "sequence_panel_candidates.v1",
        "candidate_count": len(data.get("candidates") or []),
        "source_identities": copy.deepcopy(data.get("source_identities")),
        "candidates": copy.deepcopy(data.get("candidates")),
    }
    expected_review_payload = {
        "schema_version": "sequence_panel_review.v1",
        "review_type": PANEL_REVIEW_TYPE,
        "selection_required": True,
        "source_artifact": copy.deepcopy(dict(source_artifact)),
        "source_identities": copy.deepcopy(data.get("source_identities")),
        "candidates": copy.deepcopy(data.get("candidates")),
        "interaction_contract": copy.deepcopy(dict(_review_binding(review_input) or {})),
        **({"selection_maximum": data["selection_maximum"]} if "selection_maximum" in data else {}),
    }
    if (
        candidates_payload != expected_candidates_payload
        or review_payload != expected_review_payload
        or _json_object_bytes(candidates_payload) != candidates_raw
        or _json_object_bytes(review_payload) != review_raw
    ):
        return None
    return {
        "source_artifact": {
            "artifact_key": candidates_output[1],
            "sha256": candidates_sha,
            "size_bytes": len(candidates_raw),
        },
        "review_artifact": {
            "artifact_key": review_output[1],
            "sha256": review_sha,
            "size_bytes": len(review_raw),
        },
    }


def sequence_panel_review_evidence_bypass(
    todo: Any,
    review_input: Any,
) -> dict[str, Any] | None:
    """Bypass scientific artifact preflight only for the exact control review."""

    if not sequence_panel_review_matches_todo(todo, review_input):
        return None
    return {
        "ok": True,
        "applicable": False,
        "missing_evidence": [],
        "snapshot": {
            "evidence_scope_todo_ids": [str(todo.get("id") or "")],
            "successful_tools": ["run_command"],
            "artifact_signals": ["sequence_panel_review"],
            "verifiable_artifacts": [],
            "review_artifact_refs": [],
            "unbound_review_artifact_refs": [],
            "validator_pass": False,
            "latest_validator_status": "control_only",
            "expected_outputs": list(PANEL_EXPECTED_OUTPUTS),
        },
    }


def build_sequence_panel_selection_receipt(
    *,
    todo: Any,
    review_input: Any,
    review_response: Any,
    validated_selection: Any,
    review_tool_call_id: str,
    artifact_bytes: Any = None,
) -> dict[str, Any] | None:
    """Mint the deterministic receipt for one contract-validated response."""

    if (
        not sequence_panel_review_matches_todo(todo, review_input)
        or not isinstance(validated_selection, Mapping)
        or not isinstance(validated_selection.get("payload"), Mapping)
        or not isinstance(validated_selection.get("selected_rows"), list)
        or not sequence_panel_interaction_binding_matches(
            validated_selection.get("interaction_contract")
        )
        or dict(validated_selection["interaction_contract"])
        != dict(_review_binding(review_input) or {})
    ):
        return None
    payload = copy.deepcopy(dict(validated_selection["payload"]))
    selected_rows = copy.deepcopy(list(validated_selection["selected_rows"]))
    selected_candidates = payload.get("selected_candidates")
    data = review_input.get("data") if isinstance(review_input, Mapping) else None
    artifact_evidence = (
        sequence_panel_artifact_byte_evidence(
            todo,
            review_input,
            artifact_bytes,
        )
        if isinstance(data, Mapping)
        else None
    )
    if (
        payload.get("decision") != "candidate_panel_selected"
        or payload.get("review_type") != PANEL_REVIEW_TYPE
        or not isinstance(selected_candidates, list)
        or not selected_candidates
        or len(selected_rows) != len(selected_candidates)
        or artifact_evidence is None
    ):
        return None
    sources = sequence_panel_source_bindings(todo)
    workflow_run_id = str(_todo_value(todo, "workflow_run_id") or "").strip()
    reviewed_rows = data.get("candidates")
    if (
        not workflow_run_id
        or not isinstance(reviewed_rows, list)
        or len(reviewed_rows) != len(sources)
        or len(selected_candidates) > len(reviewed_rows)
    ):
        return None
    sources_by_artifact = {
        (
            source["approved_identity_artifact_key"],
            source["approved_identity_sha256"],
        ): source
        for source in sources
    }
    candidate_workflow_bindings: list[dict[str, str]] = []
    for row in reviewed_rows:
        if not isinstance(row, Mapping):
            return None
        source_identity = row.get("source_identity")
        if not isinstance(source_identity, Mapping):
            return None
        source_key = _artifact_key(source_identity.get("artifact_key"))
        source_sha = _strict_sha256(source_identity.get("sha256"))
        source = sources_by_artifact.get((source_key or "", source_sha or ""))
        candidate_id = str(row.get("candidate_id") or "").strip()
        requested_target = str(row.get("requested_target") or "").strip()
        accession = str(row.get("accession") or "").strip()
        sequence_sha256 = str(row.get("sequence_sha256") or "").strip().lower()
        if (
            source is None
            or not candidate_id
            or requested_target != source["requested_target"]
            or accession != source["accession"]
            or re.fullmatch(r"[0-9a-f]{64}", sequence_sha256) is None
            or sequence_sha256
            != source["selected_sequence_sha256"].removeprefix("sha256:")
        ):
            return None
        candidate_workflow_bindings.append(
            {
                "candidate_id": candidate_id,
                "workflow_run_id": workflow_run_id,
                "requested_target": requested_target,
                "accession": accession,
                "sequence_sha256": "sha256:" + sequence_sha256,
                "workflow_instance_id": source["workflow_instance_id"],
                "source_identity_todo_id": source["todo_id"],
                "approved_identity_artifact_key": source[
                    "approved_identity_artifact_key"
                ],
                "approved_identity_sha256": source["approved_identity_sha256"],
            }
        )
    if (
        len({item["candidate_id"] for item in candidate_workflow_bindings})
        != len(candidate_workflow_bindings)
        or len(
            {item["workflow_instance_id"] for item in candidate_workflow_bindings}
        )
        != len(candidate_workflow_bindings)
    ):
        return None
    bindings_by_candidate = {
        item["candidate_id"]: item for item in candidate_workflow_bindings
    }
    selected_target_identity_set: list[dict[str, str]] = []
    for candidate in selected_candidates:
        if not isinstance(candidate, Mapping):
            return None
        candidate_id = str(candidate.get("candidate_id") or "").strip()
        binding = bindings_by_candidate.get(candidate_id)
        if binding is None:
            return None
        selected_target_identity_set.append(copy.deepcopy(binding))
    if len({item["workflow_instance_id"] for item in selected_target_identity_set}) != len(
        selected_target_identity_set
    ):
        return None
    validated_payload_sha256 = "sha256:" + hashlib.sha256(
        json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    reviewed_data_sha256 = "sha256:" + hashlib.sha256(
        json.dumps(
            data,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    ).hexdigest()
    selected_groups: list[dict[str, Any]] = []
    grouped: dict[str, list[dict[str, str]]] = {}
    for item in selected_target_identity_set:
        grouped.setdefault(item["requested_target"], []).append(
            copy.deepcopy(item)
        )
    selected_groups = [
        {"requested_target": target, "selected_identities": identities}
        for target, identities in grouped.items()
    ]
    receipt = {
        "schema_version": "sequence_panel_selection_receipt.v1",
        "status": "selection_recorded",
        "decision": "candidate_panel_selected",
        "review_type": PANEL_REVIEW_TYPE,
        "workflow_run_id": workflow_run_id,
        "review_response": copy.deepcopy(review_response),
        "validated_selection": payload,
        "validated_payload_sha256": validated_payload_sha256,
        "selected_candidates": copy.deepcopy(selected_candidates),
        "selected_rows": selected_rows,
        "candidate_workflow_bindings": candidate_workflow_bindings,
        "selected_target_identity_set": selected_target_identity_set,
        "selected_target_groups": selected_groups,
        "selected_workflow_instance_ids": [
            item["workflow_instance_id"] for item in selected_target_identity_set
        ],
        "interaction_contract": copy.deepcopy(
            dict(validated_selection["interaction_contract"])
        ),
        "interaction_contract_file_sha256": str(
            validated_selection["interaction_contract"]["sha256"]
        ),
        "review_tool_call_id": str(review_tool_call_id or ""),
        "reviewed_data_sha256": reviewed_data_sha256,
        "source_artifact": copy.deepcopy(
            dict(sequence_panel_candidates_artifact(todo, review_input) or {})
        ),
        "artifact_byte_evidence": artifact_evidence,
        **({"selection_maximum": data["selection_maximum"]} if "selection_maximum" in data else {}),
    }
    receipt["receipt_sha256"] = "sha256:" + hashlib.sha256(
        json.dumps(
            receipt,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    ).hexdigest()
    return receipt


def _valid_persisted_panel_receipt(
    panel_todo: Mapping[str, Any],
) -> dict[str, Any] | None:
    if not sequence_panel_control_todo_is_valid(panel_todo):
        return None
    context = _context(panel_todo)
    receipt = context.get("selection_receipt")
    if not isinstance(receipt, Mapping):
        return None
    candidate_bindings = receipt.get("candidate_workflow_bindings")
    selected_set = receipt.get("selected_target_identity_set")
    selected_instances = receipt.get("selected_workflow_instance_ids")
    expected_sources = sequence_panel_source_bindings(panel_todo)
    workflow_run_id = str(_todo_value(panel_todo, "workflow_run_id") or "").strip()
    validated_selection = receipt.get("validated_selection")
    artifact_evidence = receipt.get("artifact_byte_evidence")
    interaction_contract = receipt.get("interaction_contract")
    maximum = receipt.get("selection_maximum", len(expected_sources))
    if isinstance(maximum, bool) or not isinstance(maximum, int) or not 1 <= maximum <= 100:
        return None
    if (
        receipt.get("schema_version") != "sequence_panel_selection_receipt.v1"
        or receipt.get("status") != "selection_recorded"
        or receipt.get("decision") != "candidate_panel_selected"
        or receipt.get("review_type") != PANEL_REVIEW_TYPE
        or not workflow_run_id
        or receipt.get("workflow_run_id") != workflow_run_id
        or not isinstance(candidate_bindings, list)
        or len(candidate_bindings) != len(expected_sources)
        or not candidate_bindings
        or not isinstance(selected_set, list)
        or not 1 <= len(selected_set) <= min(len(candidate_bindings), maximum)
        or not isinstance(selected_instances, list)
        or selected_instances
        != [str(item.get("workflow_instance_id") or "") for item in selected_set]
        or not isinstance(validated_selection, Mapping)
        or receipt.get("validated_payload_sha256")
        != "sha256:"
        + hashlib.sha256(
            json.dumps(
                validated_selection,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        or not sequence_panel_interaction_binding_matches(interaction_contract)
        or receipt.get("interaction_contract_file_sha256")
        != interaction_contract.get("sha256")
        or not isinstance(artifact_evidence, Mapping)
    ):
        return None
    expected_by_instance = {
        item["workflow_instance_id"]: item for item in expected_sources
    }
    candidate_ids: set[str] = set()
    normalized_bindings: list[dict[str, str]] = []
    for raw in candidate_bindings:
        if not isinstance(raw, Mapping):
            return None
        candidate_id = str(raw.get("candidate_id") or "").strip()
        workflow_instance_id = str(
            raw.get("workflow_instance_id") or ""
        ).strip()
        source = expected_by_instance.get(workflow_instance_id)
        normalized = {
            "candidate_id": candidate_id,
            "workflow_run_id": str(raw.get("workflow_run_id") or "").strip(),
            "requested_target": str(raw.get("requested_target") or "").strip(),
            "accession": str(raw.get("accession") or "").strip(),
            "sequence_sha256": str(raw.get("sequence_sha256") or "").strip(),
            "workflow_instance_id": workflow_instance_id,
            "source_identity_todo_id": str(
                raw.get("source_identity_todo_id") or ""
            ).strip(),
            "approved_identity_artifact_key": str(
                raw.get("approved_identity_artifact_key") or ""
            ).strip(),
            "approved_identity_sha256": str(
                raw.get("approved_identity_sha256") or ""
            ).strip(),
        }
        if (
            source is None
            or not candidate_id
            or candidate_id in candidate_ids
            or normalized["workflow_run_id"] != workflow_run_id
            or normalized["requested_target"] != source["requested_target"]
            or normalized["accession"] != source["accession"]
            or normalized["sequence_sha256"]
            != source["selected_sequence_sha256"]
            or normalized["source_identity_todo_id"] != source["todo_id"]
            or normalized["approved_identity_artifact_key"]
            != source["approved_identity_artifact_key"]
            or normalized["approved_identity_sha256"]
            != source["approved_identity_sha256"]
        ):
            return None
        candidate_ids.add(candidate_id)
        normalized_bindings.append(normalized)
    normalized_by_candidate = {
        item["candidate_id"]: item for item in normalized_bindings
    }
    normalized_selected: list[dict[str, str]] = []
    for raw in selected_set:
        if not isinstance(raw, Mapping):
            return None
        candidate_id = str(raw.get("candidate_id") or "").strip()
        expected = normalized_by_candidate.get(candidate_id)
        if expected is None or dict(raw) != expected:
            return None
        normalized_selected.append(expected)
    if len({item["candidate_id"] for item in normalized_selected}) != len(
        normalized_selected
    ):
        return None
    selected_candidates = validated_selection.get("selected_candidates")
    expected_selected_candidates = [
        {
            "candidate_id": item["candidate_id"],
            "requested_target": item["requested_target"],
            "accession": item["accession"],
            "sequence_sha256": item["sequence_sha256"].removeprefix("sha256:"),
        }
        for item in normalized_selected
    ]
    if (
        validated_selection.get("decision") != "candidate_panel_selected"
        or validated_selection.get("review_type") != PANEL_REVIEW_TYPE
        or selected_candidates != expected_selected_candidates
        or receipt.get("selected_candidates") != expected_selected_candidates
    ):
        return None
    expected_groups: list[dict[str, Any]] = []
    grouped: dict[str, list[dict[str, str]]] = {}
    for item in normalized_selected:
        grouped.setdefault(item["requested_target"], []).append(
            copy.deepcopy(item)
        )
    expected_groups = [
        {"requested_target": target, "selected_identities": identities}
        for target, identities in grouped.items()
    ]
    if receipt.get("selected_target_groups") != expected_groups:
        return None
    candidates_evidence = artifact_evidence.get("source_artifact")
    review_evidence = artifact_evidence.get("review_artifact")
    source_artifact = receipt.get("source_artifact")
    expected_review = _declared_output_path_and_key(context, kind="review")
    if (
        not isinstance(candidates_evidence, Mapping)
        or not isinstance(review_evidence, Mapping)
        or not isinstance(source_artifact, Mapping)
        or candidates_evidence.get("artifact_key")
        != source_artifact.get("artifact_key")
        or candidates_evidence.get("sha256") != source_artifact.get("sha256")
        or expected_review is None
        or review_evidence.get("artifact_key") != expected_review[1]
        or _strict_sha256(review_evidence.get("sha256")) is None
        or not isinstance(candidates_evidence.get("size_bytes"), int)
        or candidates_evidence.get("size_bytes") <= 0
        or not isinstance(review_evidence.get("size_bytes"), int)
        or review_evidence.get("size_bytes") <= 0
    ):
        return None
    persisted = copy.deepcopy(dict(receipt))
    receipt_sha256 = persisted.pop("receipt_sha256", None)
    expected_receipt_sha256 = "sha256:" + hashlib.sha256(
        json.dumps(
            persisted,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    ).hexdigest()
    if receipt_sha256 != expected_receipt_sha256:
        return None
    return {
        **copy.deepcopy(dict(receipt)),
        "candidate_workflow_bindings": normalized_bindings,
        "selected_target_identity_set": normalized_selected,
    }


def valid_persisted_sequence_panel_receipt(
    panel_todo: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Validate the durable panel receipt for scheduler consumers.

    The control Todo is a separate approval boundary from the candidate-set
    receipt.  Downstream fan-out must use the same fail-closed validator as the
    panel gate rather than treating a ``done`` status or an arbitrary mapping
    in ``context`` as user approval.
    """

    return _valid_persisted_panel_receipt(panel_todo)


def retained_sequence_panel_identity_rows(
    todos: list[Mapping[str, Any]],
    selected: Any,
    workflow_run_id: str,
) -> list[dict[str, Any]] | None:
    """Narrow candidate-set authority through a panel, never replace it.

    Panel row IDs differ from resolver candidate IDs. Match the biological
    tuple plus the independent instance, then return the *original* receipt
    rows so every downstream phase preserves its original provenance.
    """

    if not isinstance(selected, list) or not all(isinstance(row, Mapping) for row in selected):
        return None
    cohort = [todo for todo in todos if str(_todo_value(todo, "workflow_run_id") or "") == workflow_run_id]
    panels = [todo for todo in cohort if _todo_value(todo, "todo_type") == PANEL_TODO_TYPE]
    requested = any(
        _todo_value(todo, "sequence_phase_role") == "selected_identity"
        and sequence_panel_is_explicitly_requested(todo)
        for todo in cohort
    )
    if not requested and not panels:
        return [dict(row) for row in selected]
    if len(panels) != 1 or panels[0].get("status") != "done":
        return None
    receipt = valid_persisted_sequence_panel_receipt(panels[0])
    if receipt is None:
        return None

    def identity(row: Mapping[str, Any]) -> tuple[str, ...]:
        return tuple(str(row.get(field) or "").strip() for field in (
            "workflow_instance_id", "requested_target", "accession",
        )) + (str(row.get("sequence_sha256") or "").lower().removeprefix("sha256:"),)

    original_keys = [identity(row) for row in selected]
    panel_keys = [identity(row) for row in receipt["candidate_workflow_bindings"]]
    if (
        any(not all(key) for key in original_keys)
        or len(set(original_keys)) != len(original_keys)
        or len(panel_keys) != len(original_keys)
        or set(panel_keys) != set(original_keys)
    ):
        return None
    retained = {identity(row) for row in receipt["selected_target_identity_set"]}
    if not retained or not retained.issubset(set(original_keys)):
        return None
    return [dict(row) for row in selected if identity(row) in retained]


def _panel_scope_key(todo: Mapping[str, Any]) -> tuple[str, str] | None:
    workflow = str(_todo_value(todo, "workflow") or "").strip()
    workflow_run_id = str(_todo_value(todo, "workflow_run_id") or "").strip()
    return (workflow, workflow_run_id) if workflow and workflow_run_id else None


def apply_sequence_panel_selection_gates(todos: list[dict[str, Any]]) -> bool:
    """Gate host/downstream work and project one reviewed panel selection."""

    declaration = _panel_declaration()
    if declaration is None:
        return False
    identity_phase = str(declaration["ordering"]["after_each_target_phase_id"])
    panels = {
        scope: todo
        for todo in todos
        if isinstance(todo, Mapping)
        and str(_todo_value(todo, "todo_type") or "") == PANEL_TODO_TYPE
        and (scope := _panel_scope_key(todo)) is not None
    }
    changed = False
    for todo in todos:
        if not isinstance(todo, dict) or not sequence_panel_is_explicitly_requested(todo):
            continue
        if str(_todo_value(todo, "todo_type") or "") == PANEL_TODO_TYPE:
            continue
        if str(_todo_value(todo, "phase_id") or "") == identity_phase:
            continue
        scope = _panel_scope_key(todo)
        panel = panels.get(scope) if scope is not None else None
        receipt = _valid_persisted_panel_receipt(panel) if panel is not None else None
        context = dict(_context(todo))
        if receipt is None:
            gate = {
                "status": "blocked",
                "code": _PANEL_GATE_CODE,
                "required_todo_id": str(panel.get("id") or "") if panel else "",
            }
            if context.get("sequence_panel_gate") != gate:
                context["sequence_panel_gate"] = gate
                todo["context"] = context
                changed = True
            if str(todo.get("status") or "") in {"pending", "running"}:
                todo["status"] = "planned"
                if _todo_value(todo, "phase_id"):
                    todo["phase_status"] = "planned"
                changed = True
            continue

        selected_by_instance = {
            item["workflow_instance_id"]: item
            for item in receipt["selected_target_identity_set"]
        }
        workflow_instance_id = str(
            _todo_value(todo, "workflow_instance_id") or ""
        ).strip()
        selected = selected_by_instance.get(workflow_instance_id)
        if selected is None:
            # Public discovery parents and receipt-fanned identities have
            # different instance namespaces. Keep a target's original phase
            # templates until their materializer consumes them, provided the
            # exact original discovery instance owns that target and at least
            # one of its identity children was retained. No template becomes
            # identity authority merely by sharing a display name.
            parent_target = _todo_target(todo)
            matching_discoveries = [
                source for source in todos
                if _panel_scope_key(source) == scope
                and _todo_value(source, "sequence_phase_role") == "initial_discovery"
                and str(_todo_value(source, "workflow_instance_id") or "") == workflow_instance_id
                and _todo_target(source) == parent_target
            ]
            if len(matching_discoveries) == 1 and any(
                row["requested_target"] == parent_target
                for row in selected_by_instance.values()
            ):
                context.pop("sequence_panel_gate", None)
                context["sequence_panel_selection"] = {
                    "status": "selected_template",
                    "control_todo_id": str(panel.get("id") or ""),
                    "workflow_instance_id": workflow_instance_id,
                }
                if dict(_context(todo)) != context:
                    todo["context"] = context
                    changed = True
                continue
        if selected is None:
            if str(todo.get("status") or "") not in {
                "done",
                "failed",
                "cancelled",
                "superseded",
            }:
                todo["status"] = "superseded"
                if _todo_value(todo, "phase_id"):
                    todo["phase_status"] = "superseded"
                todo["validation_status"] = "pass"
                todo["validation_summary"] = "not selected in sequence panel"
                todo["result"] = (
                    "This target was not retained in the reviewed sequence panel."
                )
                changed = True
            context.pop("sequence_panel_gate", None)
            context["sequence_panel_selection"] = {
                "status": "not_selected",
                "control_todo_id": str(panel.get("id") or ""),
                "workflow_instance_id": workflow_instance_id,
            }
            todo["context"] = context
            continue

        context.pop("sequence_panel_gate", None)
        projected = {
            "status": "selected",
            "control_todo_id": str(panel.get("id") or ""),
            **copy.deepcopy(selected),
        }
        if context.get("sequence_panel_selection") != projected:
            context["sequence_panel_selection"] = projected
            todo["context"] = context
            changed = True
    return changed


def sequence_panel_todo_is_blocked(todo: Any) -> bool:
    if not isinstance(todo, Mapping):
        return False
    if str(_todo_value(todo, "todo_type") or "") == PANEL_TODO_TYPE:
        return not sequence_panel_control_todo_is_valid(todo)
    gate = _context(todo).get("sequence_panel_gate")
    return bool(
        isinstance(gate, Mapping)
        and gate.get("status") == "blocked"
        and gate.get("code") == _PANEL_GATE_CODE
    )


__all__ = [
    "retained_sequence_panel_identity_rows",
    "sequence_panel_artifact_byte_evidence",
    "PANEL_ALLOWED_TOOLS",
    "PANEL_EXPECTED_OUTPUTS",
    "PANEL_REVIEW_TYPE",
    "PANEL_STAGE",
    "PANEL_STAGE_SKILL",
    "PANEL_TODO_TYPE",
    "valid_persisted_sequence_panel_receipt",
    "build_sequence_panel_selection_receipt",
    "apply_sequence_panel_selection_gates",
    "materialize_sequence_panel_control_todo",
    "sequence_panel_candidates_artifact",
    "sequence_panel_control_todo_is_valid",
    "sequence_panel_is_explicitly_requested",
    "sequence_panel_interaction_binding_matches",
    "sequence_panel_review_evidence_bypass",
    "sequence_panel_review_matches_todo",
    "sequence_panel_source_bindings",
    "sequence_panel_todo_is_blocked",
]
