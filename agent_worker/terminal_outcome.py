"""Pure inspection of a LangGraph state when execution reaches ``END``.

The graph can legitimately reach the summary node after a Todo failure because
downstream phases are cancelled by the phase-state controller.  Reaching
``END`` therefore does not, by itself, mean the Run succeeded.  This module is
shared by the summary node and the durable Run finalizer so the UI message and
database status cannot disagree.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Mapping

from agent_worker.alphatool_handoff import (
    latest_approved_alphatool_build,
    load_automation_terminal_endpoint,
)
from agent_worker.legacy_self_load_handoff import (
    is_obsolete_self_load_handoff_record,
)
from agent_worker.sequence_candidate_set import (
    valid_persisted_sequence_candidate_set_receipt,
)
from agent_worker.review_decision import review_decision_is_approved
from agent_worker.sequence_panel_selection import retained_sequence_panel_identity_rows


_DONE_STATUSES = {"done", "completed"}
_IGNORED_STATUSES = {"superseded"}
_TERMINAL_NON_FAILURE_STATUSES = _DONE_STATUSES | {"superseded"}
_UNRESOLVED_STATUSES = {"planned", "pending", "running"}
_FAILED_VALIDATIONS = {"fail", "failed", "error"}
_SHA256_RE = re.compile(r"sha256:[0-9a-f]{64}\Z")
_PHASE03_HANDOFF_CODE = "sequence_candidate_phase03_boundary"
_PHASE04_HANDOFF_CODE = "sequence_candidate_phase04_boundary"
_PHASE05_HANDOFF_CODE = "sequence_candidate_phase05_boundary"
_PHASE06_HANDOFF_CODE = "sequence_candidate_phase06_boundary"
_PHASE07_HANDOFF_CODE = "sequence_candidate_phase07_boundary"
_PHASE03_ARTIFACT_SCHEMAS = {
    "optimized_sequence": "optimized_sequence_fasta.v1",
    "optimization_report": "dnachisel_optimization.v2",
}
_DOWNSTREAM_GENE_PHASE_IDS = {
    "vector-frame-validation",
    "assembly-primer-design",
    "error-correction",
    "oligo-order-review",
}
# Gene-assembly phase todo_types whose declared ``expected_outputs`` are
# workspace files, not a review card or a single context scalar. A done todo of
# one of these types that reaches the generic terminal fallthrough (i.e. no
# phase handoff claimed it) with zero delivered artifacts produced nothing and
# must fail closed rather than be reported completed. ``host_confirmation`` and
# ``sequence_search`` are deliberately excluded: they deliver a confirmed host /
# selected-identity card, which has no workspace-file artifact.
_FILE_PRODUCING_TODO_TYPES = {
    "codon_optimization",
    "vector_frame_validation",
    "assembly_primer_design",
    "assembly_strategy_comparison",
    "error_correction_assessment",
    "oligo_order_generation",
    "variant_library_generation",
    "assembly_design",
}


def _has_delivered_artifact(item: Mapping[str, Any]) -> bool:
    """Return whether a closed producer Todo recorded any delivered artifact.

    Both completion writers (expert-review approval and the deterministic
    error-correction path) persist the delivered files under ``produced_artifacts``
    and ``artifact_lineage`` in the Todo context. Either being a non-empty list
    is proof the declared deliverable exists.
    """

    context = _item_context(item)
    for key in ("produced_artifacts", "artifact_lineage"):
        value = context.get(key)
        if isinstance(value, (list, tuple)) and len(value) > 0:
            return True
    return False


def _undelivered_file_producer(
    item: Mapping[str, Any],
) -> bool:
    """A done, phase-bound file producer that delivered nothing.

    Scoped to versioned phase-contract activations so a free-form Todo that
    merely reuses a producer ``todo_type`` string is never gated.
    """

    if str(_item_value(item, "todo_type") or "").strip() not in _FILE_PRODUCING_TODO_TYPES:
        return False
    if str(_item_context(item).get("activation_source") or "").strip() != "versioned_phase_contract":
        return False
    return not _has_delivered_artifact(item)
@dataclass(frozen=True)
class TerminalOutcome:
    """Result of checking whether a graph-ended state really completed."""

    succeeded: bool
    kind: str
    item_label: str = ""
    detail: str = ""


def _label(item: Mapping[str, Any], *, fallback: str) -> str:
    return str(
        item.get("name")
        or item.get("phase_name")
        or item.get("description")
        or item.get("phase_id")
        or item.get("id")
        or fallback
    ).strip()


def _detail(item: Mapping[str, Any]) -> str:
    return str(
        item.get("result")
        or item.get("validation_summary")
        or ""
    ).strip()[:800]


def _item_context(item: Mapping[str, Any]) -> Mapping[str, Any]:
    context = item.get("context")
    return context if isinstance(context, Mapping) else {}


def _item_value(item: Mapping[str, Any], key: str) -> Any:
    value = item.get(key)
    if value not in (None, ""):
        return value
    return _item_context(item).get(key)


def _unfinished_automation_endpoint(
    state: Mapping[str, Any],
    todos: list[Mapping[str, Any]],
) -> TerminalOutcome | None:
    """Prevent a partial one-phase plan from masquerading as endpoint success."""

    endpoint = load_automation_terminal_endpoint()
    if endpoint is None:
        if any(
            str(_item_context(todo).get("target_output_skill") or "").strip()
            for todo in todos
        ):
            return TerminalOutcome(
                succeeded=False,
                kind="incomplete",
                item_label="automation workflow",
                detail="The Skill-owned terminal endpoint contract is unavailable or invalid.",
            )
        return None
    automation_todos = [
        todo
        for todo in todos
        if str(_item_value(todo, "workflow") or "")
        == endpoint.workflow
        and str(todo.get("status") or "").lower() not in _IGNORED_STATUSES
    ]
    endpoint_requests: dict[tuple[str, str], Mapping[str, Any]] = {}
    for todo in automation_todos:
        context = _item_context(todo)
        target_skill = str(context.get("target_output_skill") or "").strip()
        if not target_skill:
            continue
        instance = str(
            _item_value(todo, "workflow_instance_id") or "legacy"
        ).strip()
        endpoint_requests[(instance, target_skill)] = todo

    latest_approved_build = latest_approved_alphatool_build(state)
    for (instance, target_skill), source in endpoint_requests.items():
        # Completed workflow instances are durable history. Only the newest
        # explicitly approved terminal build is the endpoint of the current
        # closure; an older pre-handoff instance must not poison a later Run.
        if (
            target_skill == endpoint.stage_skill
            and latest_approved_build is not None
            and instance != latest_approved_build.workflow_instance_id
        ):
            continue
        target_done_todos = [
            todo
            for todo in automation_todos
            if str(_item_value(todo, "workflow_instance_id") or "legacy").strip()
            == instance
            and str(_item_value(todo, "stage_skill") or "").strip()
            == target_skill
            and str(todo.get("status") or "").lower() in _DONE_STATUSES
        ]
        target_done = bool(target_done_todos)
        if target_skill == endpoint.stage_skill:
            approved_build = latest_approved_build
            target_done = bool(
                approved_build
                and any(
                    str(todo.get("id") or "")
                    == approved_build.source_todo_id
                    for todo in target_done_todos
                )
            )
        else:
            approved_build = None
        if not target_done:
            return TerminalOutcome(
                succeeded=False,
                kind="incomplete",
                item_label=_label(source, fallback="lab automation endpoint"),
                detail=(
                    "The requested automation endpoint has not been reached: "
                    f"{target_skill}."
                ),
            )

        # The Skill-declared endpoint closes on its exact approved artifact.
        # Optional delivery guidance is follow-up work, not another phase.
    return None


def _phase01_terminal_handoff(
    state: Mapping[str, Any],
    todos: list[Mapping[str, Any]],
) -> TerminalOutcome | None:
    """Recognize the explicitly bounded public-candidate completion.

    A Phase-01-only run must be successful as that *bounded handoff*, but it
    must not look like completion of the entire assembly workflow.  The marker
    is therefore accepted only with the durable candidate-set receipt and the
    exact set of completed selected-identity children it names.
    """

    handoff = state.get("phase01_terminal_handoff")
    if not isinstance(handoff, Mapping):
        return None
    if (
        handoff.get("status") != "complete"
        or handoff.get("code") != "sequence_candidate_phase01_boundary"
    ):
        return None
    run_id = str(handoff.get("workflow_run_id") or "").strip()
    control_id = str(handoff.get("control_todo_id") or "").strip()
    receipt_sha256 = str(handoff.get("receipt_sha256") or "").strip().lower()
    child_ids = handoff.get("selected_identity_todo_ids")
    selected_count = handoff.get("selected_count")
    if (
        not run_id
        or not control_id
        or not receipt_sha256
        or not isinstance(child_ids, list)
        or not child_ids
        or len({str(value or "").strip() for value in child_ids}) != len(child_ids)
        or selected_count != len(child_ids)
    ):
        return None
    by_id = {str(todo.get("id") or ""): todo for todo in todos}
    control = by_id.get(control_id)
    if control is None or str(control.get("status") or "") != "done":
        return None
    receipt = valid_persisted_sequence_candidate_set_receipt(control)
    selected = receipt.get("selected_target_identity_set") if receipt else None
    if retained_sequence_panel_identity_rows(todos, selected, run_id) is None:
        return None
    if (
        receipt is None
        or str(receipt.get("workflow_run_id") or "").strip() != run_id
        or str(receipt.get("receipt_sha256") or "").strip().lower() != receipt_sha256
        or not isinstance(selected, list)
        or len(selected) != len(child_ids)
    ):
        return None
    child_id_set = {str(value).strip() for value in child_ids}
    children = [by_id.get(todo_id) for todo_id in child_id_set]
    if any(child is None for child in children):
        return None
    matched_receipt_rows: set[tuple[str, str, str, str, str]] = set()
    for child in children:
        assert child is not None
        context = _item_context(child)
        authority = context.get("selected_identity_authority")
        if (
            str(child.get("status") or "") != "done"
            or context.get("sequence_phase_role") != "selected_identity"
            or not isinstance(authority, Mapping)
            or str(authority.get("workflow_run_id") or "").strip() != run_id
            or str(authority.get("source_receipt_sha256") or "").strip().lower()
            != receipt_sha256
        ):
            return None
        key = (
            str(authority.get("workflow_instance_id") or "").strip(),
            str(authority.get("requested_target") or "").strip(),
            str(authority.get("candidate_id") or "").strip(),
            str(authority.get("accession") or "").strip(),
            str(authority.get("sequence_sha256") or "").strip().lower(),
        )
        if not all(key):
            return None
        matches = [
            row
            for row in selected
            if isinstance(row, Mapping)
            and (
                str(row.get("workflow_instance_id") or "").strip(),
                str(row.get("requested_target") or "").strip(),
                str(row.get("candidate_id") or "").strip(),
                str(row.get("accession") or "").strip(),
                str(row.get("sequence_sha256") or "").strip().lower(),
            )
            == key
        ]
        if len(matches) != 1 or key in matched_receipt_rows:
            return None
        matched_receipt_rows.add(key)
    if len(matched_receipt_rows) != len(selected):
        return None
    downstream = [
        todo
        for todo in todos
        if str(todo.get("id") or "") not in child_id_set
        and str(todo.get("id") or "") != control_id
        and str(_item_value(todo, "workflow") or "")
        == "gene-assembly-workflow"
        and str(_item_value(todo, "phase_id") or "")
        not in {"", "sequence-identity:multisource"}
        and str(todo.get("status") or "").lower()
        not in {"done", "superseded", "cancelled", "failed"}
    ]
    for todo in downstream:
        gate = _item_context(todo).get("phase01_terminal_gate")
        if (
            not isinstance(gate, Mapping)
            or gate.get("status") != "blocked"
            or gate.get("code") != "sequence_candidate_phase01_boundary"
            or str(gate.get("workflow_run_id") or "").strip() != run_id
        ):
            return None
    return TerminalOutcome(
        succeeded=True,
        kind="phase01_handoff",
        item_label="Phase 01 sequence selection",
        detail=(
            "Public sequence selection and receipt-bound identity resolution "
            "completed; later assembly phases were deliberately deferred."
        ),
    )


def _phase02_terminal_handoff(
    state: Mapping[str, Any],
    todos: list[Mapping[str, Any]],
) -> TerminalOutcome | None:
    """Recognize a bounded, receipt-preserving Phase-02 host cohort closure."""

    handoff = state.get("phase02_terminal_handoff")
    if not isinstance(handoff, Mapping) or (
        handoff.get("status") != "complete"
        or handoff.get("code") != "sequence_candidate_phase02_boundary"
    ):
        return None
    run_id = str(handoff.get("workflow_run_id") or "").strip()
    control_id = str(handoff.get("control_todo_id") or "").strip()
    receipt_sha256 = str(handoff.get("receipt_sha256") or "").strip().lower()
    host_ids = handoff.get("selected_host_todo_ids")
    selected_count = handoff.get("selected_count")
    if (
        not run_id
        or not control_id
        or not receipt_sha256
        or not isinstance(host_ids, list)
        or not host_ids
        or len({str(value or "").strip() for value in host_ids}) != len(host_ids)
        or selected_count != len(host_ids)
    ):
        return None
    by_id = {str(todo.get("id") or ""): todo for todo in todos}
    control = by_id.get(control_id)
    if control is None or str(control.get("status") or "") != "done":
        return None
    receipt = valid_persisted_sequence_candidate_set_receipt(control)
    selected = receipt.get("selected_target_identity_set") if receipt else None
    selected = retained_sequence_panel_identity_rows(todos, selected, run_id)
    if (
        receipt is None
        or str(receipt.get("workflow_run_id") or "").strip() != run_id
        or str(receipt.get("receipt_sha256") or "").strip().lower() != receipt_sha256
        or not isinstance(selected, list)
        or len(selected) != len(host_ids)
    ):
        return None
    selected_by_key: dict[tuple[str, str, str, str, str], Mapping[str, Any]] = {}
    for row in selected:
        if not isinstance(row, Mapping):
            return None
        key = (
            str(row.get("workflow_instance_id") or "").strip(),
            str(row.get("requested_target") or "").strip(),
            str(row.get("candidate_id") or "").strip(),
            str(row.get("accession") or "").strip(),
            str(row.get("sequence_sha256") or "").strip().lower(),
        )
        if not all(key) or key in selected_by_key:
            return None
        selected_by_key[key] = row
    seen: set[tuple[str, str, str, str, str]] = set()
    for host_id in host_ids:
        host = by_id.get(str(host_id or "").strip())
        if host is None or str(host.get("status") or "") != "done":
            return None
        context = _item_context(host)
        authority = context.get("host_confirmation_authority")
        if (
            context.get("host_confirmation_role")
            != "selected_identity_host_confirmation"
            or not isinstance(authority, Mapping)
        ):
            return None
        key = (
            str(authority.get("workflow_instance_id") or "").strip(),
            str(authority.get("requested_target") or "").strip(),
            str(authority.get("candidate_id") or "").strip(),
            str(authority.get("accession") or "").strip(),
            str(authority.get("sequence_sha256") or "").strip().lower(),
        )
        source_identity_id = str(authority.get("source_identity_todo_id") or "").strip()
        source_identity = by_id.get(source_identity_id)
        if (
            not all(key)
            or key in seen
            or key not in selected_by_key
            or str(authority.get("workflow_run_id") or "").strip() != run_id
            or str(authority.get("source_control_todo_id") or "").strip()
            != control_id
            or str(authority.get("source_receipt_sha256") or "").strip().lower()
            != receipt_sha256
            or str(host.get("workflow_instance_id") or "").strip() != key[0]
            or source_identity is None
            or str(source_identity.get("status") or "") != "done"
            or _item_context(source_identity).get("sequence_phase_role")
            != "selected_identity"
        ):
            return None
        source_authority = _item_context(source_identity).get(
            "selected_identity_authority"
        )
        if not isinstance(source_authority, Mapping) or (
            (
                str(source_authority.get("workflow_instance_id") or "").strip(),
                str(source_authority.get("requested_target") or "").strip(),
                str(source_authority.get("candidate_id") or "").strip(),
                str(source_authority.get("accession") or "").strip(),
                str(source_authority.get("sequence_sha256") or "").strip().lower(),
            )
            != key
        ):
            return None
        seen.add(key)
    if seen != set(selected_by_key):
        return None

    ignored_ids = {control_id, *(str(value).strip() for value in host_ids)}
    for todo in todos:
        todo_id = str(todo.get("id") or "")
        if todo_id in ignored_ids:
            continue
        context = _item_context(todo)
        if (
            str(_item_value(todo, "workflow") or "") != "gene-assembly-workflow"
            or str(_item_value(todo, "workflow_run_id") or "") not in {"", run_id}
            or str(_item_value(todo, "phase_id") or "")
            in {"", "sequence-identity:multisource", "host-confirmation"}
            or str(todo.get("status") or "").lower()
            in {"done", "superseded", "cancelled", "failed"}
        ):
            continue
        gate = context.get("phase02_terminal_gate")
        if (
            not isinstance(gate, Mapping)
            or gate.get("status") != "blocked"
            or gate.get("code") != "sequence_candidate_phase02_boundary"
            or str(gate.get("workflow_run_id") or "").strip() != run_id
            or gate.get("host_cohort_complete") is not True
        ):
            return None
    return TerminalOutcome(
        succeeded=True,
        kind="phase02_handoff",
        item_label="Phase 02 expression-host confirmation",
        detail=(
            "Receipt-bound expression-host confirmations completed for every "
            "selected identity; later assembly phases were deliberately deferred."
        ),
    )


def _phase03_terminal_handoff(
    state: Mapping[str, Any],
    todos: list[Mapping[str, Any]],
) -> TerminalOutcome | None:
    """Recognize only a fully approved, receipt-bound codon cohort closure."""

    handoff = state.get("phase03_terminal_handoff")
    if not isinstance(handoff, Mapping) or (
        handoff.get("status") != "complete"
        or handoff.get("code") != _PHASE03_HANDOFF_CODE
    ):
        return None
    run_id = str(handoff.get("workflow_run_id") or "").strip()
    control_id = str(handoff.get("control_todo_id") or "").strip()
    receipt_sha = str(handoff.get("receipt_sha256") or "").strip().lower()
    codon_ids = handoff.get("selected_codon_todo_ids")
    if (
        not run_id
        or not control_id
        or not _SHA256_RE.fullmatch(receipt_sha)
        or not isinstance(codon_ids, list)
        or not codon_ids
        or len({str(value or "").strip() for value in codon_ids}) != len(codon_ids)
        or handoff.get("selected_count") != len(codon_ids)
    ):
        return None
    by_id = {str(todo.get("id") or ""): todo for todo in todos}
    control = by_id.get(control_id)
    receipt = valid_persisted_sequence_candidate_set_receipt(control) if control else None
    selected = receipt.get("selected_target_identity_set") if receipt else None
    selected = retained_sequence_panel_identity_rows(todos, selected, run_id)
    if (
        receipt is None
        or str(receipt.get("workflow_run_id") or "").strip() != run_id
        or str(receipt.get("receipt_sha256") or "").strip().lower() != receipt_sha
        or not isinstance(selected, list)
        or len(selected) != len(codon_ids)
    ):
        return None
    selected_keys = {
        (
            str(row.get("workflow_instance_id") or "").strip(),
            str(row.get("requested_target") or "").strip(),
            str(row.get("candidate_id") or "").strip(),
            str(row.get("accession") or "").strip(),
            str(row.get("sequence_sha256") or "").strip().lower(),
        )
        for row in selected
        if isinstance(row, Mapping)
    }
    if len(selected_keys) != len(selected) or any(not all(key) for key in selected_keys):
        return None

    latest_reviews: dict[str, Mapping[str, Any]] = {}
    for step in state.get("steps") or []:
        if not isinstance(step, Mapping):
            continue
        todo_id = str(step.get("todo_id") or "")
        for review in step.get("tool_runs") or []:
            review_input = review.get("input") if isinstance(review, Mapping) and isinstance(review.get("input"), Mapping) else {}
            if (
                not isinstance(review, Mapping)
                or review.get("name") != "request_expert_review"
                or str(review_input.get("review_type") or "").strip().lower()
                != "optimization_review"
            ):
                continue
            # The newest optimization review supersedes every prior review for
            # this Todo.  An old approval cannot authorize a later revision.
            latest_reviews[todo_id] = review

    seen: set[tuple[str, str, str, str, str]] = set()
    for codon_id in codon_ids:
        todo = by_id.get(str(codon_id or "").strip())
        context = _item_context(todo)
        authority = context.get("codon_optimization_authority")
        if (
            todo is None
            or str(todo.get("status") or "") != "done"
            or context.get("codon_optimization_role") != "selected_identity_codon_optimization"
            or not isinstance(authority, Mapping)
        ):
            return None
        key = (
            str(authority.get("workflow_instance_id") or "").strip(),
            str(authority.get("requested_target") or "").strip(),
            str(authority.get("candidate_id") or "").strip(),
            str(authority.get("accession") or "").strip(),
            str(authority.get("sequence_sha256") or "").strip().lower(),
        )
        if (
            not all(key)
            or key in seen
            or key not in selected_keys
            or str(authority.get("workflow_run_id") or "").strip() != run_id
            or str(authority.get("source_control_todo_id") or "").strip() != control_id
            or str(authority.get("source_receipt_sha256") or "").strip().lower() != receipt_sha
            or str(todo.get("workflow_instance_id") or "").strip() != key[0]
            or str(context.get("confirmed_expression_host") or "").strip()
            != str(authority.get("confirmed_expression_host") or "").strip()
        ):
            return None
        artifacts = context.get("produced_artifacts")
        artifacts = artifacts if isinstance(artifacts, list) else []
        review = latest_reviews.get(str(todo.get("id") or ""))
        if not _phase03_review_binds_current_artifacts(
            review=review,
            todo=todo,
            authority=authority,
            artifacts=artifacts,
        ):
            return None
        seen.add(key)
    if seen != selected_keys:
        return None

    ignored = {control_id, *(str(value).strip() for value in codon_ids)}
    for todo in todos:
        if str(todo.get("id") or "") in ignored:
            continue
        context = _item_context(todo)
        if (
            str(_item_value(todo, "workflow") or "") != "gene-assembly-workflow"
            or str(_item_value(todo, "workflow_run_id") or "") not in {"", run_id}
            or str(_item_value(todo, "phase_id") or "")
            in {"", "sequence-identity:multisource", "host-confirmation", "codon-optimization"}
            or str(todo.get("status") or "").lower()
            in {"done", "superseded", "cancelled", "failed"}
        ):
            continue
        gate = context.get("phase03_terminal_gate")
        if (
            not isinstance(gate, Mapping)
            or gate.get("status") != "blocked"
            or gate.get("code") != "sequence_candidate_phase03_boundary"
            or str(gate.get("workflow_run_id") or "").strip() != run_id
            or gate.get("codon_cohort_complete") is not True
        ):
            return None
    return TerminalOutcome(
        succeeded=True,
        kind="phase03_handoff",
        item_label="Phase 03 codon optimization",
        detail=(
            "Receipt-bound codon optimizations were approved for every selected "
            "identity; vector design and later phases remain deliberately deferred."
        ),
    )


def _phase04_terminal_handoff(
    state: Mapping[str, Any],
    todos: list[Mapping[str, Any]],
) -> TerminalOutcome | None:
    """Validate the strict Phase-04 vector/frame completion receipt."""

    handoff = state.get("phase04_terminal_handoff")
    if not isinstance(handoff, Mapping):
        return None
    if handoff.get("status") != "complete" or handoff.get("code") != _PHASE04_HANDOFF_CODE:
        return None
    handoff_run_id = str(handoff.get("workflow_run_id") or "").strip()
    digest = str(handoff.get("handoff_sha256") or "").strip().lower()
    if not handoff_run_id or not _SHA256_RE.fullmatch(digest):
        return None
    try:
        from agent_worker.nodes.phase_state import build_phase04_terminal_handoff

        expected = build_phase04_terminal_handoff(state, [dict(item) for item in todos])
    except Exception:
        expected = None
    if not isinstance(expected, Mapping) or dict(expected) != dict(handoff):
        return None
    blocked = set(str(value or "").strip() for value in handoff.get("blocked_phase_ids") or [])
    required_blocked = {"assembly-primer-design", "error-correction", "oligo-order-review"}
    if blocked != required_blocked:
        return None
    ids = handoff.get("selected_vector_todo_ids")
    if not isinstance(ids, list) or not ids or len(set(str(value or "").strip() for value in ids)) != len(ids):
        return None
    by_id = {str(todo.get("id") or ""): todo for todo in todos}
    if any(str(todo_id).strip() not in by_id for todo_id in ids):
        return None
    vector_todos = [by_id[str(todo_id).strip()] for todo_id in ids]
    if any(
        str(_item_value(todo, "phase_id") or "").strip() != "vector-frame-validation"
        or str(_item_value(todo, "workflow_run_id") or "").strip()
        != handoff_run_id
        or str(todo.get("status") or "").lower() != "done"
        for todo in vector_todos
    ):
        return None
    vector_scopes = {
        str(_item_context(todo).get("workflow_scope") or "").strip()
        for todo in vector_todos
    }
    vector_modes = {
        str(_item_context(todo).get("assembly_mode") or "").strip()
        for todo in vector_todos
    }
    if len(vector_scopes) != 1 or len(vector_modes) != 1:
        return None
    vector_scope = next(iter(vector_scopes))
    vector_mode = next(iter(vector_modes))
    if vector_mode != "vector_cloning":
        return None
    if vector_scope not in {"", "vector_frame_only"}:
        return TerminalOutcome(
            succeeded=False,
            kind="phase04_handoff_pending",
            item_label="Phase 04 vector/frame validation",
            detail=(
                "The vector/frame review belongs to an assembly/full route; "
                "Phase 05 primer design must be materialized before completion."
            ),
        )
    # A legacy checkpoint can retain the Phase-04 receipt after the controller
    # has already released Phase 05+. For assembly/full routes that marker is
    # historical evidence, not a terminal result; otherwise END would report
    # success while primer/correction/order work is still pending.
    later_ids = {"assembly-primer-design", "error-correction", "oligo-order-review"}
    later_children = [
        todo for todo in todos
        if str(_item_value(todo, "phase_id") or "").strip() in later_ids
        and str(_item_value(todo, "workflow_run_id") or "").strip()
        == handoff_run_id
        and str(_item_context(todo).get("downstream_identity_role") or "").strip()
        == "selected_identity_downstream"
    ]
    scope_values = {
        str(_item_context(todo).get("workflow_scope") or "").strip()
        for todo in later_children
    }
    if later_children and scope_values - {"", "vector_frame_only"}:
        return None
    for todo in todos:
        phase_id = str(_item_value(todo, "phase_id") or "").strip()
        if phase_id not in required_blocked:
            continue
        todo_run_id = str(_item_value(todo, "workflow_run_id") or "").strip()
        if todo_run_id not in {"", handoff_run_id}:
            continue
        if str(todo.get("status") or "").lower() in {"done", "failed", "cancelled", "superseded"}:
            continue
        gate = _item_context(todo).get("phase04_terminal_gate")
        if (
            not isinstance(gate, Mapping)
            or gate.get("status") != "blocked"
            or gate.get("code") != _PHASE04_HANDOFF_CODE
            or str(gate.get("workflow_run_id") or "").strip()
            != handoff_run_id
            or gate.get("vector_cohort_complete") is not True
        ):
            return None
    return TerminalOutcome(
        succeeded=True,
        kind="phase04_handoff",
        item_label="Phase 04 vector/frame validation",
        detail=(
            "The exact vector and insert-frame design was approved for every "
            "selected identity. Phase 05 and later remain deliberately deferred."
        ),
    )


def _intermediate_phase_handoff(
    state: Mapping[str, Any],
    todos: list[Mapping[str, Any]],
    *,
    state_key: str,
    code: str,
    builder_name: str,
    selected_key: str,
    blocked_phase_ids: set[str],
    phase_id: str,
    next_phase_ids: set[str],
    label: str,
) -> TerminalOutcome | None:
    """Validate a Phase-05/06 receipt without treating it as final success."""

    marker = state.get(state_key)
    if marker is None:
        return None
    if not isinstance(marker, Mapping):
        return TerminalOutcome(
            succeeded=False,
            kind=f"{state_key}_invalid",
            item_label=label,
            detail="The declared phase handoff is not a mapping receipt.",
        )
    if marker.get("status") != "complete" or marker.get("code") != code:
        return TerminalOutcome(
            succeeded=False,
            kind=f"{state_key}_invalid",
            item_label=label,
            detail="The declared phase handoff has an invalid status or code.",
        )
    marker_run_id = str(marker.get("workflow_run_id") or "").strip()
    digest = str(marker.get("handoff_sha256") or "").strip().lower()
    if not marker_run_id or not _SHA256_RE.fullmatch(digest):
        return TerminalOutcome(
            succeeded=False,
            kind=f"{state_key}_invalid",
            item_label=label,
            detail="The declared phase handoff is missing a valid digest.",
        )
    try:
        from agent_worker.nodes import phase_state as phase_state_module

        builder = getattr(phase_state_module, builder_name)
        expected = builder(state, [dict(item) for item in todos])
    except Exception:
        expected = None
    if not isinstance(expected, Mapping) or dict(expected) != dict(marker):
        return TerminalOutcome(
            succeeded=False,
            kind=f"{state_key}_invalid",
            item_label=label,
            detail="The declared phase handoff no longer matches current artifacts.",
        )
    blocked = {
        str(value or "").strip() for value in marker.get("blocked_phase_ids") or []
    }
    if blocked != blocked_phase_ids:
        return TerminalOutcome(
            succeeded=False,
            kind=f"{state_key}_invalid",
            item_label=label,
            detail="The declared phase handoff has an invalid blocked-phase set.",
        )
    selected_ids = marker.get(selected_key)
    if (
        not isinstance(selected_ids, list)
        or not selected_ids
        or len({str(value or "").strip() for value in selected_ids}) != len(selected_ids)
    ):
        return TerminalOutcome(
            succeeded=False,
            kind=f"{state_key}_invalid",
            item_label=label,
            detail="The declared phase handoff has no exact selected Todo cohort.",
        )
    by_id = {str(todo.get("id") or ""): todo for todo in todos}
    if any(str(value or "").strip() not in by_id for value in selected_ids):
        return TerminalOutcome(
            succeeded=False,
            kind=f"{state_key}_invalid",
            item_label=label,
            detail="The declared phase handoff references a missing Todo.",
        )
    if any(
        str(_item_value(by_id[str(value or "").strip()], "workflow_run_id") or "").strip()
        != marker_run_id
        for value in selected_ids
    ):
        return TerminalOutcome(
            succeeded=False,
            kind=f"{state_key}_invalid",
            item_label=label,
            detail="The declared phase handoff references a Todo from another workflow run.",
        )
    # A valid intermediate receipt is historical evidence once its successor
    # has been materialized. If no successor exists, graph END is incomplete,
    # never a generic success.
    successor_exists = any(
        str(_item_value(todo, "phase_id") or "").strip() in next_phase_ids
        and str(_item_context(todo).get("workflow") or _item_value(todo, "workflow") or "")
        == "gene-assembly-workflow"
        and str(_item_value(todo, "workflow_run_id") or "").strip()
        in {"", marker_run_id}
        and str(todo.get("status") or "").lower() not in _IGNORED_STATUSES
        for todo in todos
    )
    if successor_exists:
        return None
    return TerminalOutcome(
        succeeded=False,
        kind=f"{state_key}_pending",
        item_label=label,
        detail=(
            f"{label} is complete, but its successor phase {sorted(next_phase_ids)!r} "
            "has not been materialized."
        ),
    )


def _phase05_terminal_handoff(
    state: Mapping[str, Any], todos: list[Mapping[str, Any]]
) -> TerminalOutcome | None:
    return _intermediate_phase_handoff(
        state,
        todos,
        state_key="phase05_terminal_handoff",
        code=_PHASE05_HANDOFF_CODE,
        builder_name="build_phase05_terminal_handoff",
        selected_key="selected_primer_todo_ids",
        blocked_phase_ids={"error-correction", "oligo-order-review"},
        phase_id="assembly-primer-design",
        next_phase_ids={"error-correction", "oligo-order-review"},
        label="Phase 05 primer design",
    )


def _phase06_terminal_handoff(
    state: Mapping[str, Any], todos: list[Mapping[str, Any]]
) -> TerminalOutcome | None:
    return _intermediate_phase_handoff(
        state,
        todos,
        state_key="phase06_terminal_handoff",
        code=_PHASE06_HANDOFF_CODE,
        builder_name="build_phase06_terminal_handoff",
        selected_key="selected_correction_todo_ids",
        blocked_phase_ids={"oligo-order-review"},
        phase_id="error-correction",
        next_phase_ids={"oligo-order-review"},
        label="Phase 06 error correction",
    )


def _phase07_terminal_handoff(
    state: Mapping[str, Any],
    todos: list[Mapping[str, Any]],
) -> TerminalOutcome | None:
    """Validate the order receipt and keep the full-scope controller edge live."""

    handoff = state.get("phase07_terminal_handoff")
    if not isinstance(handoff, Mapping):
        return None
    if handoff.get("status") != "complete" or handoff.get("code") != _PHASE07_HANDOFF_CODE:
        return None
    digest = str(handoff.get("handoff_sha256") or "").strip().lower()
    if not _SHA256_RE.fullmatch(digest):
        return None
    try:
        from agent_worker.nodes.phase_state import build_phase07_terminal_handoff

        expected = build_phase07_terminal_handoff(state, [dict(item) for item in todos])
    except Exception:
        expected = None
    if not isinstance(expected, Mapping) or dict(expected) != dict(handoff):
        return TerminalOutcome(
            succeeded=False,
            kind="phase07_handoff_invalid",
            item_label="Phase 07 oligo order",
            detail=(
                "The declared order completion lacks a current hash-bound order, "
                "report, or design handoff."
            ),
        )

    order_todo_ids = handoff.get("selected_order_todo_ids")
    if (
        not isinstance(order_todo_ids, list)
        or not order_todo_ids
        or len({str(todo_id or "").strip() for todo_id in order_todo_ids})
        != len(order_todo_ids)
        or any(not str(todo_id or "").strip() for todo_id in order_todo_ids)
    ):
        return TerminalOutcome(
            succeeded=False,
            kind="phase07_handoff_invalid",
            item_label="Phase 07 oligo order",
            detail="The order completion receipt has no selected order Todo set.",
        )
    by_id = {str(todo.get("id") or ""): todo for todo in todos}
    order_todos = [by_id.get(str(todo_id).strip()) for todo_id in order_todo_ids]
    if any(todo is None for todo in order_todos):
        return TerminalOutcome(
            succeeded=False,
            kind="phase07_handoff_invalid",
            item_label="Phase 07 oligo order",
            detail="The order completion receipt references a missing Todo.",
        )
    scopes = {
        str(_item_context(todo).get("workflow_scope") or "").strip()
        for todo in order_todos
    }
    modes = {
        str(_item_context(todo).get("assembly_mode") or "").strip()
        for todo in order_todos
    }
    if len(scopes) != 1 or len(modes) != 1:
        return TerminalOutcome(
            succeeded=False,
            kind="phase07_handoff_invalid",
            item_label="Phase 07 oligo order",
            detail="The order cohort mixes workflow scopes or assembly modes.",
        )
    scope = next(iter(scopes))
    mode = next(iter(modes))
    if scope not in {"assembly_only", "full_alphatool"} or mode not in {
        "vector_cloning",
        "gene_only_pca",
    }:
        return TerminalOutcome(
            succeeded=False,
            kind="phase07_handoff_invalid",
            item_label="Phase 07 oligo order",
            detail="The order cohort has an unsupported route binding.",
        )
    bindings = handoff.get("controller_bindings")
    if not isinstance(bindings, list) or len(bindings) != len(order_todos):
        return TerminalOutcome(
            succeeded=False,
            kind="phase07_handoff_invalid",
            item_label="Phase 07 oligo order",
            detail="The order receipt lacks one controller binding per selected Todo.",
        )
    binding_by_id = {
        str(item.get("todo_id") or "").strip(): item
        for item in bindings
        if isinstance(item, Mapping)
    }
    if set(binding_by_id) != {str(todo_id).strip() for todo_id in order_todo_ids}:
        return TerminalOutcome(
            succeeded=False,
            kind="phase07_handoff_invalid",
            item_label="Phase 07 oligo order",
            detail="The order receipt controller binding set is ambiguous.",
        )
    for todo_id, order_todo in zip(order_todo_ids, order_todos):
        binding = binding_by_id[str(todo_id).strip()]
        context = _item_context(order_todo)
        if (
            str(binding.get("workflow_scope") or "").strip()
            != str(context.get("workflow_scope") or "").strip()
            or str(binding.get("assembly_mode") or "").strip()
            != str(context.get("assembly_mode") or "").strip()
            or str(binding.get("target_output_skill") or "").strip()
            != str(context.get("target_output_skill") or "").strip()
            or bool(binding.get("automatic_lab_automation_entry"))
            != (context.get("automatic_lab_automation_entry") is True)
            or str(binding.get("source_design_handoff_path") or "").strip()
            != str(context.get("source_design_handoff_path") or "").strip()
            or str(binding.get("source_design_handoff_sha256") or "").strip().lower()
            != str(context.get("source_design_handoff_sha256") or "").strip().lower()
        ):
            return TerminalOutcome(
                succeeded=False,
                kind="phase07_handoff_invalid",
                item_label="Phase 07 oligo order",
                detail="The order receipt controller binding was mutated after approval.",
            )
    if scope == "assembly_only" and any(
        _item_context(todo).get("automatic_lab_automation_entry") is True
        or bool(str(_item_context(todo).get("target_output_skill") or "").strip())
        for todo in order_todos
    ):
        return TerminalOutcome(
            succeeded=False,
            kind="phase07_handoff_invalid",
            item_label="Phase 07 oligo order",
            detail="An assembly-only order receipt cannot request automation entry.",
        )
    if scope == "full_alphatool" and mode == "vector_cloning":
        # The next phase is materialized by the controller/planner. Do not let
        # a graph END before that handoff masquerade as a completed run.
        matching_automation: list[Mapping[str, Any]] = []
        relevant_automation: list[Mapping[str, Any]] = []
        malformed_mapping = False
        order_by_id = {str(todo.get("id") or "").strip(): todo for todo in order_todos}
        order_ids = set(order_by_id)
        order_instances = {
            str(
                _item_value(order, "workflow_instance_id")
                or _item_context(order).get("workflow_instance_id")
                or ""
            ).strip()
            for order in order_todos
        }
        order_instances.discard("")
        for automation in todos:
            if str(_item_value(automation, "workflow") or "") != "lab-automation-workflow":
                continue
            automation_context = _item_context(automation)
            if str(automation.get("status") or "").lower() in _IGNORED_STATUSES:
                continue
            source_order_id = str(
                automation_context.get("source_gene_order_todo_id") or ""
            ).strip()
            source_instance = str(
                automation_context.get("source_gene_workflow_instance_id") or ""
            ).strip()
            target_stage = str(
                automation_context.get("target_stage_skill")
                or automation_context.get("stage_skill")
                or automation.get("stage_skill")
                or ""
            ).strip()
            # Only the first child (Phase 08 / design-to-protocol) participates
            # in the Phase-07 handoff. Later children intentionally carry the
            # same source order id but are not additional Phase-08 mappings.
            is_phase08_child = target_stage == "design-to-protocol"
            belongs_to_current_order = source_order_id in order_ids
            belongs_to_current_instance = source_instance in order_instances
            if not is_phase08_child or not (
                belongs_to_current_order or belongs_to_current_instance
            ):
                continue
            relevant_automation.append(automation)
            source_order = order_by_id.get(source_order_id)
            if source_order is None:
                malformed_mapping = True
                continue
            source_context = _item_context(source_order)
            if (
                str(automation_context.get("source_gene_workflow_instance_id") or "").strip()
                != str(source_order.get("workflow_instance_id") or source_context.get("workflow_instance_id") or "").strip()
                or str(automation_context.get("target_stage_skill") or automation_context.get("stage_skill") or "").strip()
                != "design-to-protocol"
                or str(automation_context.get("target_output_skill") or "").strip()
                != "device-sop-to-alphatool"
                or str(automation_context.get("gene_assembly_workflow_scope") or "").strip()
                != "full_alphatool"
                or str(automation_context.get("source_design_handoff_path") or "").strip()
                != str(source_context.get("source_design_handoff_path") or "").strip()
                or str(automation_context.get("source_design_handoff_sha256") or "").strip().lower()
                != str(source_context.get("source_design_handoff_sha256") or "").strip().lower()
            ):
                malformed_mapping = True
                continue
            matching_automation.append(automation)
        matching_source_ids = [
            str(_item_context(todo).get("source_gene_order_todo_id") or "").strip()
            for todo in matching_automation
        ]
        # No Phase-08 child is the normal pre-materialization state.  Once any
        # child claiming this cohort exists, however, the mapping must be a
        # strict bijection: one child per approved order, no duplicate child,
        # no missing order, and no malformed/foreign source binding.  A set
        # cardinality check alone incorrectly accepts (A, A, B) for (A, B).
        if not relevant_automation:
            return TerminalOutcome(
                succeeded=False,
                kind="automation_pending",
                item_label="Step 8 design-to-protocol",
                detail=(
                    "The reviewed order package is complete; the controller has "
                    "not yet materialized the design-to-protocol phase."
                ),
            )
        if (
            malformed_mapping
            or len(matching_automation) != len(order_todos)
            or len(set(matching_source_ids)) != len(matching_source_ids)
            or set(matching_source_ids) != order_ids
        ):
            return TerminalOutcome(
                succeeded=False,
                kind="phase07_handoff_invalid",
                item_label="Phase 07 oligo order",
                detail=(
                    "The Phase 07 order cohort does not map one-to-one to the "
                    "materialized Phase 08 design-to-protocol children."
                ),
            )
        # Let the normal unresolved/automation-endpoint checks inspect the
        # materialized child. A phase-07 receipt must never short-circuit a
        # pending Phase-08 Todo.
        return None
    return TerminalOutcome(
        succeeded=True,
        kind="phase07_handoff",
        item_label="Phase 07 oligo order",
        detail=(
            "The reviewed oligo order package, design report, and hash-bound "
            "handoff are complete for every selected identity."
        ),
    )


def _phase03_review_binds_current_artifacts(
    *,
    review: Mapping[str, Any] | None,
    todo: Mapping[str, Any],
    authority: Mapping[str, Any],
    artifacts: list[Any],
) -> bool:
    """Prove the latest approved card covers this exact codon revision.

    The review-integrity contract persists ``runtime_evidence`` on the card and
    ``produced_artifacts`` on the Todo when approval closes it.  Compare both
    independently persisted projections: neither a prior approved card nor a
    later same-named workspace artifact may substitute for the reviewed bytes.
    """

    if not isinstance(review, Mapping):
        return False
    review_input = review.get("input")
    if (
        not isinstance(review_input, Mapping)
        or str(review.get("status") or "").strip().lower() != "done"
        or not review_decision_is_approved(
            review.get("output"), review_card=review_input
        )
    ):
        return False
    review_id = str(review.get("id") or "").strip()
    context = _item_context(todo)
    instance = str(todo.get("workflow_instance_id") or "").strip()
    if not review_id or not instance:
        return False

    current_by_role: dict[str, tuple[str, str, str, str]] = {}
    for artifact in artifacts:
        if not isinstance(artifact, Mapping):
            continue
        role = str(artifact.get("role") or "").strip()
        expected_schema = _PHASE03_ARTIFACT_SCHEMAS.get(role)
        if expected_schema is None:
            continue
        path = str(artifact.get("path") or "").strip()
        file_sha = str(artifact.get("sha256") or "").strip().lower()
        sequence_sha = str(artifact.get("sequence_sha256") or "").strip().lower()
        key = (path, file_sha, sequence_sha, str(artifact.get("schema_version") or "").strip())
        if (
            not path
            or not _SHA256_RE.fullmatch(file_sha)
            or not _SHA256_RE.fullmatch(sequence_sha)
            or key[3] != expected_schema
            or role in current_by_role
            or str(artifact.get("review_type") or "").strip().lower()
            != "optimization_review"
            or str(artifact.get("review_tool_call_id") or "").strip() != review_id
            or str(
                artifact.get("producer_workflow_instance_id")
                or artifact.get("workflow_instance_id")
                or ""
            ).strip()
            != instance
        ):
            return False
        current_by_role[role] = key
    if set(current_by_role) != set(_PHASE03_ARTIFACT_SCHEMAS):
        return False
    if len({key[2] for key in current_by_role.values()}) != 1:
        return False

    data = review_input.get("data")
    if not isinstance(data, Mapping):
        return False
    runtime = data.get("runtime_evidence")
    if not isinstance(runtime, Mapping) or (
        str(runtime.get("optimization_review_todo_id") or "").strip()
        != str(todo.get("id") or "").strip()
        or str(runtime.get("optimization_evidence_scope_todo_id") or "").strip()
        != str(todo.get("id") or "").strip()
        # These names are intentionally generic in review_integrity.py.  The
        # profile namespace only prefixes the scope/revision-policy keys; it
        # does not rename the three truth-value fields.
        or runtime.get("latest_producer_attempt_successful") is not True
        or runtime.get("latest_artifact_revision") is not True
        or runtime.get("latest_artifact_validation") is not True
        or runtime.get("authority_binding") is not True
        or runtime.get("receipt_backed_authority") is not True
    ):
        return False
    reviewed = runtime.get("verifiable_artifacts")
    if not isinstance(reviewed, list):
        return False
    reviewed_by_role: dict[str, tuple[str, str, str, str]] = {}
    for artifact in reviewed:
        if not isinstance(artifact, Mapping):
            continue
        role = str(artifact.get("role") or "").strip()
        if role not in _PHASE03_ARTIFACT_SCHEMAS:
            continue
        key = (
            str(artifact.get("path") or "").strip(),
            str(artifact.get("sha256") or "").strip().lower(),
            str(artifact.get("sequence_sha256") or "").strip().lower(),
            str(artifact.get("schema_version") or "").strip(),
        )
        if role in reviewed_by_role or key != current_by_role[role]:
            return False
        reviewed_by_role[role] = key
    if reviewed_by_role != current_by_role:
        return False

    identity = data.get("identity_binding")
    validation = data.get("validation")
    source_sha = str(authority.get("sequence_sha256") or "").strip().lower()
    host = str(authority.get("confirmed_expression_host") or "").strip()
    return bool(
        isinstance(identity, Mapping)
        and str(identity.get("selected_sequence_sha256") or "").strip().lower()
        == source_sha
        and isinstance(validation, Mapping)
        and str(validation.get("organism") or "").strip() == host
        and str(validation.get("organism_source") or "").strip() == "explicit_cli"
        and str(context.get("confirmed_expression_host") or "").strip() == host
    )


def _declares_phase03_terminal_handoff(state: Mapping[str, Any]) -> bool:
    """Return whether the scheduler declared a completed Phase-03 boundary."""

    handoff = state.get("phase03_terminal_handoff")
    return bool(
        isinstance(handoff, Mapping)
        and handoff.get("status") == "complete"
        and handoff.get("code") == _PHASE03_HANDOFF_CODE
    )


def _later_continuation_is_terminal(
    state: Mapping[str, Any],
    todos: list[Mapping[str, Any]],
) -> bool:
    """Detect a completed continuation that makes a stale Phase-03 marker historical.

    The phase-state controller can recompute an earlier bounded handoff while
    doing its final idle scan.  That marker is valid evidence for a genuine
    Phase-03-only run, but it must not win after a later receipt-bound cohort or
    the AlphaTool endpoint has actually completed.  This helper is deliberately
    conservative: it requires a later identity-bound/automation Todo, no
    unresolved Todo, no active current Todo, and a valid automation endpoint
    when one is present.
    """

    later_todos = [
        todo
        for todo in todos
        if (
            str(_item_value(todo, "phase_id") or "").strip()
            in _DOWNSTREAM_GENE_PHASE_IDS
            and str(_item_context(todo).get("downstream_identity_role") or "").strip()
            == "selected_identity_downstream"
        )
        or str(_item_value(todo, "workflow") or "").strip()
        == "lab-automation-workflow"
    ]
    if not later_todos:
        return False

    if any(
        str(todo.get("status") or "").strip().lower()
        not in _TERMINAL_NON_FAILURE_STATUSES
        for todo in todos
        if not is_obsolete_self_load_handoff_record(todo)
    ):
        return False

    current_todo = state.get("current_todo")
    if current_todo not in (None, ""):
        current_id = str(current_todo).strip()
        if not any(str(todo.get("id") or "") == current_id for todo in todos):
            # An obsolete handoff id is harmless; any other dangling active
            # pointer means the checkpoint is not a trustworthy terminal state.
            if not any(
                str(todo.get("id") or "") == current_id
                and is_obsolete_self_load_handoff_record(todo)
                for todo in todos
            ):
                return False
        elif not any(
            str(todo.get("id") or "") == current_id
            and is_obsolete_self_load_handoff_record(todo)
            for todo in todos
        ):
            return False

    # A full AlphaTool route may have all Todos marked done while its exact
    # endpoint approval is still missing.  Reuse the same endpoint validator
    # used by the ordinary terminal classifier before ignoring Phase 03.
    if _unfinished_automation_endpoint(state, todos) is not None:
        return False
    return True


def inspect_terminal_outcome(state: Mapping[str, Any] | None) -> TerminalOutcome:
    """Classify a state after LangGraph has exhausted without an interrupt.

    Superseded work belongs to an obsolete target/revision and is ignored.
    Empty Todo/phase collections are valid for chat-only Runs.  Any current
    failed validation, explicit failure, or non-terminal work at graph ``END``
    is a Run failure rather than a successful completion.
    """

    values = state if isinstance(state, Mapping) else {}
    items: list[tuple[Mapping[str, Any], str, str]] = []
    approved_terminal_build = latest_approved_alphatool_build(values)
    obsolete_handoff_ids: set[str] = set()
    obsolete_handoff_phase_ids: set[str] = set()

    todo_items: list[Mapping[str, Any]] = []
    todos = values.get("todos")
    if isinstance(todos, list):
        for item in todos:
            if isinstance(item, Mapping):
                # Ignore obsolete post-terminal metadata only after the exact
                # Skill-declared endpoint approval exists; an orphan legacy
                # record still fails closed.
                if (
                    approved_terminal_build is not None
                    and is_obsolete_self_load_handoff_record(item)
                ):
                    obsolete_handoff_ids.add(str(item.get("id") or ""))
                    phase_id = str(_item_value(item, "phase_id") or "").strip()
                    if phase_id:
                        obsolete_handoff_phase_ids.add(phase_id)
                    continue
                todo_items.append(item)
                items.append((item, str(item.get("status") or "").lower(), "todo"))

    phases = values.get("phase_plan")
    if isinstance(phases, list):
        for item in phases:
            if isinstance(item, Mapping):
                if str(item.get("phase_id") or "") in obsolete_handoff_phase_ids:
                    continue
                status = str(
                    item.get("phase_status") or item.get("status") or ""
                ).lower()
                items.append((item, status, "phase"))

    for item, status, source in items:
        if status in _IGNORED_STATUSES:
            continue
        validation = str(item.get("validation_status") or "").lower()
        if status == "failed" or validation in _FAILED_VALIDATIONS:
            return TerminalOutcome(
                succeeded=False,
                kind="failed",
                item_label=_label(item, fallback=source),
                detail=_detail(item),
            )

    phase07_handoff = _phase07_terminal_handoff(values, todo_items)
    if phase07_handoff is not None:
        return phase07_handoff
    if isinstance(values.get("phase07_terminal_handoff"), Mapping):
        marker = values["phase07_terminal_handoff"]
        order_ids = {
            str(value or "").strip()
            for value in marker.get("selected_order_todo_ids") or []
        }
        automation_materialized = any(
            str(_item_value(todo, "workflow") or "") == "lab-automation-workflow"
            and str(_item_context(todo).get("source_gene_order_todo_id") or "") in order_ids
            for todo in todo_items
        )
        if not automation_materialized:
            return TerminalOutcome(
                succeeded=False,
                kind="phase07_handoff_invalid",
                item_label="Phase 07 oligo order",
                detail=(
                    "The declared Phase 07 completion lacks a current hash-bound "
                    "order package or its controller handoff is invalid."
                ),
            )

    phase06_handoff = _phase06_terminal_handoff(values, todo_items)
    if phase06_handoff is not None:
        return phase06_handoff

    phase05_handoff = _phase05_terminal_handoff(values, todo_items)
    if phase05_handoff is not None:
        return phase05_handoff

    phase04_handoff = _phase04_terminal_handoff(values, todo_items)
    if phase04_handoff is not None:
        return phase04_handoff
    if isinstance(values.get("phase04_terminal_handoff"), Mapping):
        return TerminalOutcome(
            succeeded=False,
            kind="phase04_handoff_invalid",
            item_label="Phase 04 vector/frame validation",
            detail=(
                "The declared Phase 04 completion lacks a current hash-bound "
                "vector review or its exact approved artifacts."
            ),
        )

    phase03_handoff = _phase03_terminal_handoff(values, todo_items)
    stale_phase03_marker = False
    if phase03_handoff is not None:
        # A valid Phase-03 receipt remains the terminal result only when no
        # later continuation has reached a terminal state.  If the scheduler
        # left this marker behind after Phase 04+ or AlphaTool completion, it is
        # historical metadata and must not regress the user-visible summary.
        stale_phase03_marker = _later_continuation_is_terminal(values, todo_items)
        if not stale_phase03_marker:
            return phase03_handoff
    # This marker is written only when the scheduler believes every codon
    # child has closed.  Its verifier is the security boundary.  Never let a
    # malformed declared completion fall through to the generic all-Todos-done
    # outcome, which has no artifact/review lineage semantics.
    if _declares_phase03_terminal_handoff(values) and not stale_phase03_marker:
        return TerminalOutcome(
            succeeded=False,
            kind="phase03_handoff_invalid",
            item_label="Phase 03 codon optimization",
            detail=(
                "The declared Phase 03 completion lacks a current hash-bound "
                "optimization review or its exact approved artifacts."
            ),
        )

    phase02_handoff = _phase02_terminal_handoff(values, todo_items)
    if phase02_handoff is not None:
        return phase02_handoff

    # A resumed checkpoint can retain the earlier bounded marker after Phase 02
    # has already completed. Prefer the newest validated boundary so the UI
    # never regresses a completed host cohort to a Phase-01-only summary.
    phase01_handoff = _phase01_terminal_handoff(values, todo_items)
    if phase01_handoff is not None:
        return phase01_handoff

    automation_endpoint = _unfinished_automation_endpoint(values, todo_items)
    if automation_endpoint is not None:
        return automation_endpoint

    if (
        values.get("current_todo") is not None
        and str(values.get("current_todo") or "") not in obsolete_handoff_ids
    ):
        current_id = str(values.get("current_todo") or "current todo")
        current_item = next(
            (
                item
                for item, _status, source in items
                if source == "todo" and str(item.get("id") or "") == current_id
            ),
            None,
        )
        return TerminalOutcome(
            succeeded=False,
            kind="incomplete",
            item_label=_label(current_item or {}, fallback=current_id),
            detail=_detail(current_item or {}),
        )

    for item, status, source in items:
        if status in _IGNORED_STATUSES:
            continue
        if status in _UNRESOLVED_STATUSES or status not in _TERMINAL_NON_FAILURE_STATUSES:
            return TerminalOutcome(
                succeeded=False,
                kind="incomplete",
                item_label=_label(item, fallback=source),
                detail=_detail(item),
            )

    # Honesty gate: a run reaching this generic fallthrough was not claimed by
    # any phase handoff. A file-producing phase marked done here with no
    # delivered artifact produced nothing (the "completed != delivered"
    # failure), so it must fail closed instead of reporting success.
    for item, status, source in items:
        if source != "todo" or status not in _DONE_STATUSES:
            continue
        if _undelivered_file_producer(item):
            return TerminalOutcome(
                succeeded=False,
                kind="undelivered",
                item_label=_label(item, fallback=source),
                detail=(
                    "The phase was marked done but produced no declared "
                    "deliverable artifact."
                ),
            )

    return TerminalOutcome(succeeded=True, kind="completed")


__all__ = ["TerminalOutcome", "inspect_terminal_outcome"]
