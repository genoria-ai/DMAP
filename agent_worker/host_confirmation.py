"""Capability-bound protocol helpers for expression-host confirmation.

Host selection is a semantic workflow input, while the set of valid values is
an installed optimizer capability.  The agent may decide which relevant hosts
to present from the Todo context; this module only binds those suggestions to
the skill-owned codon-table manifest and preserves the upstream identity
receipt boundary.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

from contracts.state import AgentState
from agent_worker.review_decision import review_decision_is_approved
from agent_worker.skill_interaction_contract import materialize_skill_interaction


_GENE_ASSEMBLY_WORKFLOW = "gene-assembly-workflow"
_REPO_ROOT = Path(__file__).resolve().parents[1]
_HOST_CAPABILITY_MANIFEST_PATH = (
    _REPO_ROOT
    / "skills"
    / "dnachisel-optimizer"
    / "capabilities"
    / "codon_table_hosts.v1.json"
)
_HOST_CAPABILITY_SCHEMA = "dnachisel_optimizer.codon_table_hosts.v1"
_HOST_CAPABILITY_RELATIVE_PATH = (
    "skills/dnachisel-optimizer/capabilities/codon_table_hosts.v1.json"
)
_HOST_INTERACTION_CONTRACT_PATH = (
    _REPO_ROOT
    / "skills"
    / "host-confirmation"
    / "contracts"
    / "review_interactions.v1.json"
)
_HOST_INTERACTION_CONTRACT_RELATIVE_PATH = (
    "skills/host-confirmation/contracts/review_interactions.v1.json"
)
_HOST_INTERACTION_CONTRACT_ID = "host-confirmation.review-interactions.v1"
_HOST_SELECTION_INTERACTION_ID = "expression_host_selection"


class MissingApprovedSequenceIdentity(RuntimeError):
    """Raised when a host gate has no matching approved V3 sequence receipt."""


class HostCapabilityManifestError(RuntimeError):
    """Raised when no valid installed codon-table capability can be loaded."""


def _host_alias_key(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().casefold())


@lru_cache(maxsize=1)
def _load_host_capability_manifest_cached() -> dict[str, Any]:
    """Load and validate the optimizer's installed offline host inventory.

    An invalid entry invalidates the whole manifest.  Partial capability
    loading could otherwise make one process accept a host that another worker
    silently omitted.
    """

    try:
        manifest_bytes = _HOST_CAPABILITY_MANIFEST_PATH.read_bytes()
        payload = json.loads(manifest_bytes.decode("utf-8"))
    except (OSError, TypeError, ValueError):
        return {}
    if not isinstance(payload, dict) or payload.get("schema_version") != (
        _HOST_CAPABILITY_SCHEMA
    ):
        return {}
    raw_hosts = payload.get("hosts")
    if not isinstance(raw_hosts, list) or not raw_hosts:
        return {}
    review_copy = payload.get("host_confirmation_review")
    if not isinstance(review_copy, Mapping):
        return {}
    for field in (
        "title",
        "summary_template",
        "question_template",
        "approved_sequence_label",
        "why_it_matters",
        "selected_target_label",
        "approved_source_label",
        "sequence_length_label",
        "actual_system_hint",
    ):
        if not str(review_copy.get(field) or "").strip():
            return {}
    try:
        str(review_copy["summary_template"]).format(target="target")
        str(review_copy["question_template"]).format(
            target="target",
            accession="approved sequence",
        )
    except (KeyError, ValueError):
        return {}

    host_ids: set[str] = set()
    aliases: dict[str, str] = {}
    hosts: list[dict[str, Any]] = []
    for raw_host in raw_hosts:
        if not isinstance(raw_host, Mapping):
            return {}
        host_id = str(raw_host.get("id") or "").strip()
        label = str(raw_host.get("label") or "").strip()
        scientific_name = str(raw_host.get("scientific_name") or "").strip()
        table_resource = str(raw_host.get("table_resource") or "").strip()
        tax_id = raw_host.get("tax_id")
        raw_aliases = raw_host.get("aliases")
        if (
            re.fullmatch(r"[a-z][a-z0-9_]*", host_id) is None
            or host_id in host_ids
            or not label
            or not scientific_name
            or not isinstance(tax_id, int)
            or tax_id <= 0
            or table_resource != f"{host_id}_{tax_id}.csv"
            or not isinstance(raw_aliases, list)
            or not all(
                isinstance(alias, str) and bool(alias.strip())
                for alias in raw_aliases
            )
        ):
            return {}
        host_ids.add(host_id)
        normalized_aliases: list[str] = []
        for alias in [host_id, *raw_aliases]:
            key = _host_alias_key(alias)
            existing = aliases.get(key)
            if existing is not None and existing != host_id:
                return {}
            aliases[key] = host_id
            if key != host_id and key not in normalized_aliases:
                normalized_aliases.append(key)
        hosts.append(
            {
                "id": host_id,
                "tax_id": tax_id,
                "scientific_name": scientific_name,
                "label": label,
                "table_resource": table_resource,
                "aliases": normalized_aliases,
            }
        )

    validated = copy.deepcopy(payload)
    validated["hosts"] = hosts
    validated["alias_index"] = aliases
    validated["contract_ref"] = {
        "path": _HOST_CAPABILITY_RELATIVE_PATH,
        "sha256": "sha256:" + hashlib.sha256(manifest_bytes).hexdigest(),
    }
    return validated


def load_host_capability_manifest() -> dict[str, Any]:
    """Return a defensive copy of the installed codon-table manifest."""

    return copy.deepcopy(_load_host_capability_manifest_cached())


def supported_codon_table_host_ids() -> tuple[str, ...]:
    """Return canonical host IDs in skill-manifest order."""

    manifest = _load_host_capability_manifest_cached()
    hosts = manifest.get("hosts") if isinstance(manifest, Mapping) else None
    if not isinstance(hosts, list):
        return ()
    return tuple(
        str(host.get("id") or "")
        for host in hosts
        if isinstance(host, Mapping)
    )


def is_host_confirmation_todo(todo: Mapping[str, Any] | None) -> bool:
    """Return whether this Todo is the canonical expression-host decision gate."""

    if not isinstance(todo, Mapping):
        return False
    context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
    phase_id = str(todo.get("phase_id") or context.get("phase_id") or "").strip().lower()
    # Phase closure uses this same canonical id.  Looser review_type/stage
    # heuristics could emit a deterministic card for a legacy or model-authored
    # Todo that the phase runtime cannot safely close after resume.
    return phase_id == "host-confirmation"


def _parse_json_object(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = json.loads(value.strip())
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _is_successful_sequence_identity_approval(output: Mapping[str, Any]) -> bool:
    """Return whether a review output carries a real V3 approval receipt.

    A generic ``approved`` decision is only the human response.  The sequence
    gate becomes authoritative after the trusted tools runtime materializes the
    approved identity and its receipt, then records the exact success envelope
    below.  Host confirmation must never infer that transition from a
    V3-looking review input alone.
    """

    if str(output.get("status") or "").strip().lower() != "success":
        return False
    if str(output.get("decision") or "").strip().lower() != "approved":
        return False
    if str(output.get("review_type") or "").strip().lower() != "sequence_selection":
        return False
    if not review_decision_is_approved(output):
        return False

    approval = output.get("sequence_identity_approval")
    if not isinstance(approval, Mapping):
        return False
    approved_identity_raw = approval.get("approved_identity")
    approved_sha256_raw = approval.get("approved_identity_sha256")
    approval_receipt_raw = approval.get("approval_receipt")
    receipt_schema_raw = approval.get("receipt_schema_version")
    if not all(
        isinstance(value, str)
        for value in (
            approved_identity_raw,
            approved_sha256_raw,
            approval_receipt_raw,
            receipt_schema_raw,
        )
    ):
        return False
    approved_identity = approved_identity_raw.strip()
    approved_sha256 = approved_sha256_raw.strip()
    approval_receipt = approval_receipt_raw.strip()
    receipt_schema = receipt_schema_raw.strip()
    if not approved_identity or not approval_receipt:
        return False
    if re.fullmatch(r"(?:sha256:)?[0-9a-fA-F]{64}", approved_sha256) is None:
        return False
    return receipt_schema == "sequence_identity_approval_receipt.v1"


def _normalize_supported_host(value: Any) -> str | None:
    raw = _host_alias_key(value)
    if not raw:
        return None
    manifest = _load_host_capability_manifest_cached()
    aliases = manifest.get("alias_index") if isinstance(manifest, Mapping) else None
    if not isinstance(aliases, Mapping):
        return None
    canonical = aliases.get(raw)
    return str(canonical) if isinstance(canonical, str) and canonical else None


def _host_capabilities_by_id() -> dict[str, dict[str, Any]]:
    manifest = _load_host_capability_manifest_cached()
    hosts = manifest.get("hosts") if isinstance(manifest, Mapping) else None
    if not isinstance(hosts, list):
        return {}
    return {
        str(host.get("id") or ""): dict(host)
        for host in hosts
        if isinstance(host, Mapping) and str(host.get("id") or "")
    }


def _todo_host_option_context(todo: Mapping[str, Any]) -> Any:
    """Return the model/context-authored host suggestions, when present."""

    context = _todo_context(todo)
    for source in (todo, context):
        for key in (
            "host_options",
            "expression_host_options",
            "suggested_expression_hosts",
        ):
            if key in source:
                return source.get(key)
    return None


def _validated_host_review_options(
    authored_options: Any,
) -> tuple[list[dict[str, Any]], str, list[str]]:
    """Bind agent-authored options to installed canonical host capabilities.

    The model controls relevance and presentation, but it cannot invent a
    codon table.  When it supplies no usable suggestion, the complete installed
    capability inventory is exposed so the interaction remains actionable
    without assuming a familiar host.
    """

    capabilities = _host_capabilities_by_id()
    if not capabilities:
        raise HostCapabilityManifestError(
            "dnachisel optimizer host capability manifest is missing or invalid"
        )

    supplied = authored_options is not None
    raw_options = authored_options if isinstance(authored_options, list) else []
    options: list[dict[str, Any]] = []
    rejected: list[str] = []
    seen: set[str] = set()
    for raw_option in raw_options:
        if isinstance(raw_option, str):
            raw_host = raw_option
            authored: Mapping[str, Any] = {}
        elif isinstance(raw_option, Mapping):
            authored = raw_option
            raw_host = (
                authored.get("id")
                or authored.get("value")
                or authored.get("host")
                or authored.get("organism")
            )
        else:
            rejected.append(str(raw_option))
            continue
        canonical = _normalize_supported_host(raw_host)
        if canonical is None:
            rejected.append(str(raw_host or ""))
            continue
        if canonical in seen:
            continue
        seen.add(canonical)
        capability = capabilities[canonical]
        label = str(
            authored.get("label") or capability.get("label") or canonical
        ).strip()
        option: dict[str, Any] = {
            "id": canonical,
            "value": canonical,
            "label": label,
            "variant": (
                authored.get("variant")
                if authored.get("variant") in {"primary", "secondary", "danger"}
                else "secondary"
            ),
        }
        description = str(authored.get("description") or "").strip()
        if description:
            option["description"] = description
        options.append(option)

    if options:
        return options, "todo_context", rejected

    fallback = [
        {
            "id": host_id,
            "value": host_id,
            "label": str(capability.get("label") or host_id),
            "variant": "secondary",
        }
        for host_id, capability in capabilities.items()
    ]
    return fallback, (
        "skill_capability_manifest_after_invalid_context"
        if supplied
        else "skill_capability_manifest"
    ), rejected


def capability_bound_host_review_options(
    authored_options: Any,
) -> list[dict[str, Any]]:
    """Return actionable host options constrained to installed codon tables."""

    options, _source, _rejected = _validated_host_review_options(authored_options)
    return options


@lru_cache(maxsize=1)
def _host_selection_interaction_binding() -> dict[str, str]:
    """Return the exact installed Skill binding for host selection."""

    content = _HOST_INTERACTION_CONTRACT_PATH.read_bytes()
    binding = {
        "schema_version": "skill_interaction_binding.v1",
        "contract_id": _HOST_INTERACTION_CONTRACT_ID,
        "interaction_id": _HOST_SELECTION_INTERACTION_ID,
        "owner_skill": "host-confirmation",
        "path": _HOST_INTERACTION_CONTRACT_RELATIVE_PATH,
        "sha256": "sha256:" + hashlib.sha256(content).hexdigest(),
    }
    # Validate the producer-owned resource before exposing its binding. The
    # tools runtime will independently revalidate the same path and hash at the
    # interrupt boundary.
    materialize_skill_interaction(
        binding,
        required_fields=[],
        allowed_skills={"host-confirmation"},
        expected_kind="selection",
    )
    return binding


def confirmed_host_from_review_response(
    review_input: Mapping[str, Any] | None,
    response: Any,
) -> str | None:
    """Validate an explicit host choice from one exact host review response.

    Generic approvals, feedback text and arbitrary custom strings are rejected.
    ``custom_host`` is only a selector for an installed optimizer table.
    """

    if not isinstance(review_input, Mapping) or str(
        review_input.get("review_type") or ""
    ).strip().lower() != "host_confirmation":
        return None

    payload: Any = response
    if isinstance(response, str):
        raw = response.strip()
        if not raw or raw.lower().startswith("feedback:"):
            return None
        parsed = _parse_json_object(raw)
        payload = parsed if parsed is not None else raw

    if isinstance(payload, str):
        return _normalize_supported_host(payload)
    if not isinstance(payload, Mapping):
        return None

    params = payload.get("params") if isinstance(payload.get("params"), Mapping) else {}
    answers = payload.get("answers") if isinstance(payload.get("answers"), Mapping) else {}
    decision_id = str(payload.get("id") or payload.get("value") or "").strip()
    if decision_id == "custom_host":
        return _normalize_supported_host(
            params.get("expression_host")
            or params.get("host")
            or answers.get("expression_host")
        )
    if decision_id:
        # The option id is authoritative.  Stale params on cancel/reject must
        # never be reinterpreted as a host selection.
        return _normalize_supported_host(decision_id)
    return _normalize_supported_host(
        payload.get("selected_host")
        or payload.get("expression_host")
        or answers.get("expression_host")
    )


def _todo_context(todo: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if not isinstance(todo, Mapping):
        return {}
    return todo.get("context") if isinstance(todo.get("context"), Mapping) else {}


def _todo_workflow_binding(todo: Mapping[str, Any] | None) -> tuple[str, str]:
    context = _todo_context(todo)
    return (
        str(todo.get("workflow") or context.get("workflow") or "").strip()
        if isinstance(todo, Mapping)
        else "",
        str(
            todo.get("workflow_instance_id")
            or context.get("workflow_instance_id")
            or ""
        ).strip()
        if isinstance(todo, Mapping)
        else "",
    )


def _todo_targets(todo: Mapping[str, Any] | None) -> set[str]:
    context = _todo_context(todo)
    values: list[Any] = []
    if isinstance(todo, Mapping):
        values.extend(
            [
                todo.get("requested_variant"),
                todo.get("requested_target"),
                todo.get("target"),
            ]
        )
    values.extend(
        [
            context.get("requested_variant"),
            context.get("requested_target"),
            context.get("target"),
        ]
    )
    for source in (
        todo.get("targets") if isinstance(todo, Mapping) else None,
        context.get("targets"),
    ):
        if isinstance(source, list):
            values.extend(source)
    return {str(value).strip().casefold() for value in values if str(value or "").strip()}


def latest_approved_sequence_identity_evidence(
    state: Mapping[str, Any],
    consumer_todo: Mapping[str, Any],
) -> dict[str, Any]:
    """Return the latest receipt-backed identity bound to a downstream Todo."""

    todos_by_id = {
        str(todo.get("id") or ""): todo
        for todo in list(state.get("todos") or [])
        if isinstance(todo, Mapping) and str(todo.get("id") or "")
    }
    consumer_workflow, consumer_instance = _todo_workflow_binding(consumer_todo)
    consumer_targets = _todo_targets(consumer_todo)

    # Sequence approval is an instance-scoped capability for the canonical
    # assembly workflow.  A legacy/unbound Todo must never inherit an approval
    # from an earlier assembly attempt in the same conversation.
    if consumer_workflow == _GENE_ASSEMBLY_WORKFLOW and not consumer_instance:
        return {}

    for step in reversed(list(state.get("steps") or [])):
        owner = todos_by_id.get(str(step.get("todo_id") or ""))
        owner_workflow, owner_instance = _todo_workflow_binding(owner)
        if consumer_workflow == _GENE_ASSEMBLY_WORKFLOW:
            if (
                owner_workflow != consumer_workflow
                or owner_instance != consumer_instance
            ):
                continue
        else:
            if (
                consumer_workflow
                and owner_workflow
                and owner_workflow != consumer_workflow
            ):
                continue
            if consumer_instance and owner_instance != consumer_instance:
                continue
        for run in reversed(list(step.get("tool_runs") or [])):
            if run.get("name") != "request_expert_review":
                continue
            review_input = run.get("input") if isinstance(run.get("input"), Mapping) else {}
            if str(review_input.get("review_type") or "").strip().lower() != "sequence_selection":
                continue
            data = review_input.get("data") if isinstance(review_input.get("data"), Mapping) else {}
            identity = (
                data.get("sequence_identity")
                if isinstance(data.get("sequence_identity"), Mapping)
                else {}
            )
            reviewed_targets = {
                str(value).strip().casefold()
                for value in (
                    data.get("requested_variant"),
                    data.get("requested_target"),
                    identity.get("requested_target"),
                )
                if str(value or "").strip()
            }
            if consumer_targets and consumer_targets.isdisjoint(reviewed_targets):
                continue

            # This is the newest sequence-selection boundary for the exact
            # workflow instance and target.  Pending, rejected, or malformed
            # boundaries supersede older approvals; continuing the search
            # would incorrectly resurrect stale identity authority.
            if not (
                data.get("schema_version") == "sequence_identity.v3"
                or identity.get("schema_version") == "sequence_identity.v3"
            ):
                return {}
            if str(run.get("status") or "").strip().lower() != "done":
                return {}
            output = _parse_json_object(run.get("output"))
            if output is None or not _is_successful_sequence_identity_approval(output):
                return {}
            approval = output["sequence_identity_approval"]
            selected = (
                data.get("selected_sequence")
                if isinstance(data.get("selected_sequence"), Mapping)
                else {}
            )
            selected_sha256 = str(selected.get("sha256") or "").strip().lower()
            if selected_sha256.startswith("sha256:"):
                selected_sha256 = selected_sha256.split(":", 1)[1]
            if re.fullmatch(r"[0-9a-f]{64}", selected_sha256) is None:
                return {}
            approved_sha256 = str(
                approval.get("approved_identity_sha256") or ""
            ).strip().lower()
            if not approved_sha256.startswith("sha256:"):
                approved_sha256 = "sha256:" + approved_sha256
            return {
                "review_data": copy.deepcopy(dict(data)),
                "approved_identity_path": str(
                    approval.get("approved_identity") or ""
                ).strip(),
                "approved_identity_sha256": approved_sha256,
                "approval_receipt_path": str(
                    approval.get("approval_receipt") or ""
                ).strip(),
                "receipt_schema_version": str(
                    approval.get("receipt_schema_version") or ""
                ).strip(),
                "selected_sequence_sha256": "sha256:" + selected_sha256,
                "source_review_todo_id": str(step.get("todo_id") or ""),
                "source_review_tool_call_id": str(run.get("id") or ""),
            }
    return {}


def _latest_approved_sequence_review_data(
    state: Mapping[str, Any],
    host_todo: Mapping[str, Any],
) -> dict[str, Any]:
    evidence = latest_approved_sequence_identity_evidence(state, host_todo)
    review_data = evidence.get("review_data")
    return copy.deepcopy(dict(review_data)) if isinstance(review_data, Mapping) else {}


def build_host_confirmation_review_input(
    state: AgentState,
    todo: Mapping[str, Any],
    *,
    lang: str | None = None,
) -> dict[str, Any]:
    """Build a capability-bound host card from agent and upstream context."""

    context = todo.get("context") if isinstance(todo.get("context"), Mapping) else {}
    approved = _latest_approved_sequence_review_data(state, todo)
    if not approved:
        raise MissingApprovedSequenceIdentity(
            "host confirmation requires a matching approved sequence_identity.v3 review"
        )
    source = approved.get("source") if isinstance(approved.get("source"), Mapping) else {}
    selected_sequence = (
        approved.get("selected_sequence")
        if isinstance(approved.get("selected_sequence"), Mapping)
        else {}
    )
    identity = (
        approved.get("sequence_identity")
        if isinstance(approved.get("sequence_identity"), Mapping)
        else {}
    )

    targets = context.get("targets") if isinstance(context.get("targets"), list) else []
    target = str(
        approved.get("requested_variant")
        or approved.get("requested_target")
        or context.get("requested_variant")
        or context.get("requested_target")
        or context.get("target")
        or (targets[0] if targets else "")
        or "target sequence"
    ).strip()
    accession = str(
        source.get("accession_version")
        or source.get("accession")
        or identity.get("source_accession")
        or ""
    ).strip()
    database = str(source.get("database") or "").strip()
    length = selected_sequence.get("length")
    host_options, option_source, rejected_host_options = (
        _validated_host_review_options(_todo_host_option_context(todo))
    )
    host_capabilities = _host_capabilities_by_id()
    host_candidates = [
        {
            "id": str(option["id"]),
            "label": str(option["label"]),
            "scientific_name": str(
                host_capabilities[str(option["id"])]["scientific_name"]
            ),
            "tax_id": int(host_capabilities[str(option["id"])]["tax_id"]),
            "table_resource": str(
                host_capabilities[str(option["id"])]["table_resource"]
            ),
            "eligible": True,
        }
        for option in host_options
    ]
    interaction_binding = _host_selection_interaction_binding()
    capability_manifest = _load_host_capability_manifest_cached()
    review_copy = capability_manifest.get("host_confirmation_review")
    if not isinstance(review_copy, Mapping):
        raise HostCapabilityManifestError(
            "dnachisel optimizer host review capability is missing or invalid"
        )
    approved_accession = accession or str(
        review_copy.get("approved_sequence_label") or ""
    ).strip()
    summary = str(review_copy.get("summary_template") or "").format(
        target=target
    )
    question = str(review_copy.get("question_template") or "").format(
        target=target,
        accession=approved_accession,
    )

    data: dict[str, Any] = {
        "decision": "requires_review",
        "question": question,
        "selection_required": True,
        "no_default_selected": True,
        "review_contract_required": True,
        "review_contract_id": interaction_binding["contract_id"],
        "review_contract": copy.deepcopy(interaction_binding),
        "interaction_contract": copy.deepcopy(interaction_binding),
        "candidates": host_candidates,
        "requested_target": target,
        "requested_variant": str(approved.get("requested_variant") or target),
        "selected_object": {
            "requested_target": target,
            "requested_variant": str(approved.get("requested_variant") or target),
            "source_database": database or None,
            "source_accession": accession or None,
            "length_bp": length,
        },
        "display": {
            field: str(review_copy.get(field) or "").strip()
            for field in (
                "title",
                "why_it_matters",
                "selected_target_label",
                "approved_source_label",
                "sequence_length_label",
                "actual_system_hint",
            )
        },
        "host_capability": {
            "schema_version": capability_manifest.get("schema_version"),
            "capability_version": capability_manifest.get("capability_version"),
            "contract_ref": copy.deepcopy(capability_manifest.get("contract_ref")),
            "option_source": option_source,
            "supported_host_ids": list(supported_codon_table_host_ids()),
            "rejected_context_options": rejected_host_options,
        },
    }
    return {
        "review_type": "host_confirmation",
        "summary": summary,
        "reasoning": "",
        "review_contract_required": True,
        "review_contract_id": interaction_binding["contract_id"],
        "review_contract": copy.deepcopy(interaction_binding),
        "data": data,
        # The generic selection control is materialized from the exact Skill
        # contract at the tools boundary. Candidate relevance still comes from
        # model-authored Todo context, constrained by the installed capability.
        "options": [],
        "force_review": True,
        "todo_id": todo.get("id"),
    }
