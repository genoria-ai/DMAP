"""Contract boundary for Phase 01 Agent-authored public search recovery.

The installed search scripts remain authoritative and run first.  This module
does not perform a search and does not choose a biological identity.  It only
validates the narrow recovery authority declared by the assigned Skill:

* a canonical search must first produce a typed outcome;
* recovery is limited to one explicit workflow phase and a bounded attempt
  count;
* every recovery attempt emits a target-bound, byte-hashed public provenance
  receipt and an ENA/NCBI-compatible nucleotide artifact; and
* only a validated successful artifact may be passed to the canonical identity
  resolver.

Keeping this logic outside ``todo_agent`` makes the policy independently
testable and prevents a generic ``run_code`` permission from becoming an
unbounded escape hatch.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import shlex
from datetime import datetime
from pathlib import PurePosixPath
from typing import Any, Iterable, Literal, Mapping
from urllib.parse import urlsplit

from contracts.sequence_discovery import derive_target_intent
from agent_worker.skill_execution_contract import load_skill_execution_contract


_CONTRACT_SCHEMA = "sequence_search_agent_code_fallback.v1"
_RESULT_SCHEMA = "public_sequence_search_fallback.v1"
_RECEIPT_SCHEMA = "public_sequence_search_fallback_receipt.v1"
_SHA256_RE = re.compile(r"^(?:sha256:)?([0-9a-f]{64})$", re.IGNORECASE)
_DNA_RE = re.compile(r"^[ACGTURYSWKMBDHVN.-]+$", re.IGNORECASE)
_ACCESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{1,127}$")


PrimarySearchClassification = Literal[
    "success",
    "valid_zero_result",
    "provider_unavailable",
    "insufficient_sequence_evidence",
    "malformed_provider_result",
    "untrusted_failure",
]


class SequenceSearchFallbackContractError(ValueError):
    """The installed fallback declaration is malformed or ambiguous."""


class SequenceSearchFallbackEvidenceError(ValueError):
    """A recovery attempt or its produced artifact failed closed."""


def _nonempty_string(value: Any) -> str:
    text = str(value or "").strip()
    return text if text and not any(char in text for char in "\r\n\x00") else ""


def _string_list(value: Any, *, field: str) -> list[str]:
    if not isinstance(value, list):
        raise SequenceSearchFallbackContractError(f"{field} must be an array")
    normalized = [_nonempty_string(item) for item in value]
    if any(not item for item in normalized) or len(normalized) != len(set(normalized)):
        raise SequenceSearchFallbackContractError(
            f"{field} must contain unique non-empty strings"
        )
    return normalized


def _mapping(value: Any, *, field: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise SequenceSearchFallbackContractError(f"{field} must be an object")
    return dict(value)


def validate_agent_code_fallback_contract(value: Any) -> dict[str, Any]:
    """Validate and normalize one Skill-owned Phase 01 fallback declaration."""

    raw = _mapping(value, field="agent_code_fallback")
    required = {
        "schema_version",
        "activation",
        "tool_name",
        "max_attempts",
        "trigger_classifications",
        "provider_unavailable_error_types",
        "malformed_provider_error_types",
        "resolver_source_outcomes",
        "result_schema_version",
        "receipt_schema_version",
        "terminal_statuses",
        "output_path_template",
        "resolver_entrypoint",
        "resolver_option",
        "resolver_path_context_field",
        "resolver_sha256_context_field",
        "allowed_url_schemes",
        "forbid_private_networks",
        "required_provenance_fields",
        "required_record_fields",
    }
    if set(raw) != required:
        raise SequenceSearchFallbackContractError(
            "agent_code_fallback must contain exactly the declared v1 fields"
        )
    if raw.get("schema_version") != _CONTRACT_SCHEMA:
        raise SequenceSearchFallbackContractError(
            "agent_code_fallback.schema_version is unsupported"
        )

    activation = _mapping(raw.get("activation"), field="agent_code_fallback.activation")
    activation_fields = {
        "workflow",
        "phase_id",
        "stage_skill",
        "sequence_source_route",
        "boundary",
    }
    if set(activation) != activation_fields or any(
        not _nonempty_string(activation.get(field)) for field in activation_fields
    ):
        raise SequenceSearchFallbackContractError(
            "agent_code_fallback.activation is malformed"
        )
    if activation["boundary"] != "after_canonical_sources_or_agent_owned_resolver":
        raise SequenceSearchFallbackContractError(
            "agent_code_fallback.activation.boundary is unsupported"
        )
    if raw.get("tool_name") != "run_code":
        raise SequenceSearchFallbackContractError(
            "agent_code_fallback.tool_name must be run_code"
        )
    max_attempts = raw.get("max_attempts")
    if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or not 1 <= max_attempts <= 3:
        raise SequenceSearchFallbackContractError(
            "agent_code_fallback.max_attempts must be between 1 and 3"
        )

    trigger_classifications = _string_list(
        raw.get("trigger_classifications"),
        field="agent_code_fallback.trigger_classifications",
    )
    allowed_triggers = {
        "valid_zero_result",
        "provider_unavailable",
        "insufficient_sequence_evidence",
        "malformed_provider_result",
    }
    if set(trigger_classifications) - allowed_triggers:
        raise SequenceSearchFallbackContractError(
            "agent_code_fallback.trigger_classifications contains an unsupported value"
        )

    unavailable_types = _string_list(
        raw.get("provider_unavailable_error_types"),
        field="agent_code_fallback.provider_unavailable_error_types",
    )
    malformed_types = _string_list(
        raw.get("malformed_provider_error_types"),
        field="agent_code_fallback.malformed_provider_error_types",
    )
    if set(unavailable_types) & set(malformed_types):
        raise SequenceSearchFallbackContractError(
            "provider-unavailable and malformed error types must not overlap"
        )

    resolver_source_outcomes = _string_list(
        raw.get("resolver_source_outcomes"),
        field="agent_code_fallback.resolver_source_outcomes",
    )
    terminal_statuses = _string_list(
        raw.get("terminal_statuses"),
        field="agent_code_fallback.terminal_statuses",
    )
    if set(terminal_statuses) != {
        "success",
        "zero_result",
        "provider_unavailable",
        "malformed_result",
    }:
        raise SequenceSearchFallbackContractError(
            "agent_code_fallback.terminal_statuses is not the v1 status set"
        )
    if raw.get("result_schema_version") != _RESULT_SCHEMA:
        raise SequenceSearchFallbackContractError(
            "agent_code_fallback.result_schema_version is unsupported"
        )
    if raw.get("receipt_schema_version") != _RECEIPT_SCHEMA:
        raise SequenceSearchFallbackContractError(
            "agent_code_fallback.receipt_schema_version is unsupported"
        )

    output_path_template = _nonempty_string(raw.get("output_path_template"))
    if (
        not output_path_template.startswith("/home/user/bucket/")
        or output_path_template.count("{target_slug}") != 1
        or output_path_template.count("{attempt}") != 1
        or not output_path_template.endswith(".json")
    ):
        raise SequenceSearchFallbackContractError(
            "agent_code_fallback.output_path_template must be a target/attempt-bound bucket JSON path"
        )
    resolver_entrypoint = _nonempty_string(raw.get("resolver_entrypoint"))
    if PurePosixPath(resolver_entrypoint).name != "resolve_multisource_identity.py":
        raise SequenceSearchFallbackContractError(
            "agent_code_fallback.resolver_entrypoint must be the canonical identity resolver"
        )
    if raw.get("resolver_option") != "--ncbi-nucleotide-results":
        raise SequenceSearchFallbackContractError(
            "agent_code_fallback.resolver_option must preserve generic nucleotide provenance"
        )
    if raw.get("resolver_path_context_field") != "agent_fallback_result_path":
        raise SequenceSearchFallbackContractError(
            "agent_code_fallback.resolver_path_context_field is unsupported"
        )
    if raw.get("resolver_sha256_context_field") != "agent_fallback_result_sha256":
        raise SequenceSearchFallbackContractError(
            "agent_code_fallback.resolver_sha256_context_field is unsupported"
        )
    allowed_url_schemes = _string_list(
        raw.get("allowed_url_schemes"),
        field="agent_code_fallback.allowed_url_schemes",
    )
    if set(allowed_url_schemes) != {"https"}:
        raise SequenceSearchFallbackContractError(
            "agent_code_fallback allows only public HTTPS provenance"
        )
    if raw.get("forbid_private_networks") is not True:
        raise SequenceSearchFallbackContractError(
            "agent_code_fallback must forbid private network provenance"
        )

    required_provenance_fields = _string_list(
        raw.get("required_provenance_fields"),
        field="agent_code_fallback.required_provenance_fields",
    )
    if set(required_provenance_fields) != {
        "provider",
        "database",
        "query",
        "requested_accessions",
        "url",
        "status",
        "http_status",
        "retrieved_at",
        "response_sha256",
    }:
        raise SequenceSearchFallbackContractError(
            "agent_code_fallback.required_provenance_fields is not the v1 field set"
        )
    required_record_fields = _string_list(
        raw.get("required_record_fields"),
        field="agent_code_fallback.required_record_fields",
    )
    if set(required_record_fields) != {
        "accession",
        "source_database",
        "source_sequence_type",
        "record_role",
        "title",
        "organism",
        "sequence",
        "sequence_sha256",
        "cds_features",
    }:
        raise SequenceSearchFallbackContractError(
            "agent_code_fallback.required_record_fields is not the v1 field set"
        )

    return {
        **raw,
        "activation": activation,
        "max_attempts": max_attempts,
        "trigger_classifications": trigger_classifications,
        "provider_unavailable_error_types": unavailable_types,
        "malformed_provider_error_types": malformed_types,
        "resolver_source_outcomes": resolver_source_outcomes,
        "terminal_statuses": terminal_statuses,
        "allowed_url_schemes": allowed_url_schemes,
        "required_provenance_fields": required_provenance_fields,
        "required_record_fields": required_record_fields,
        "output_path_template": output_path_template,
        "resolver_entrypoint": resolver_entrypoint,
    }


def load_agent_code_fallback_contract(
    skill_name: str = "multi-source-sequence-search",
) -> dict[str, Any] | None:
    """Load the fallback declaration from the hash-bound Skill contract."""

    contract = load_skill_execution_contract(skill_name)
    if contract is None or contract.get("agent_code_fallback") is None:
        return None
    fallback = validate_agent_code_fallback_contract(
        contract.get("agent_code_fallback")
    )
    fallback["contract_ref"] = dict(contract.get("contract_ref") or {})
    return fallback


def _todo_value(todo: Mapping[str, Any], field: str) -> str:
    context = todo.get("context")
    context = context if isinstance(context, Mapping) else {}
    values = [
        _nonempty_string(value)
        for value in (todo.get(field), context.get(field))
        if _nonempty_string(value)
    ]
    unique = list(dict.fromkeys(values))
    return unique[0] if len(unique) == 1 else ""


def _todo_requested_accessions(todo: Mapping[str, Any]) -> tuple[str, ...]:
    context = todo.get("context")
    context = context if isinstance(context, Mapping) else {}
    values: list[str] = []
    for source in (todo, context):
        scalar = _nonempty_string(source.get("requested_sequence_accession"))
        if scalar and scalar not in values:
            values.append(scalar)
        plural = source.get("requested_sequence_accessions")
        if isinstance(plural, (list, tuple, set)):
            for raw in plural:
                value = _nonempty_string(raw)
                if value and value not in values:
                    values.append(value)
    return tuple(values)


def _todo_target_raw_is_compatible(
    todo: Mapping[str, Any],
    *,
    target: str,
    requested_accessions: tuple[str, ...],
) -> bool:
    """Validate a richer raw target without losing its immutable provenance.

    Planner state intentionally keeps ``requested_target`` as the lexical
    biological identity and ``requested_target_raw`` as the original phrase
    (which may carry an exact CDS accession or assembly wrapper).  Requiring
    byte equality here would disable the bounded public fallback for valid
    exact-accession requests.  Compare the parsed identity and declared
    accession set instead; any unrelated raw phrase remains fail-closed.
    """

    raw = _todo_value(todo, "requested_target_raw") or target
    if raw == target:
        return True
    try:
        raw_intent = derive_target_intent(raw)
        target_intent = derive_target_intent(target)
    except (TypeError, ValueError):
        return False
    if (
        raw_intent.identity_term.casefold().strip()
        != target_intent.identity_term.casefold().strip()
    ):
        return False
    # The recovery artifact binds the canonical target, not an independently
    # carried source-organism field. A conflict or one-sided qualification must
    # therefore stay closed rather than silently dropping that constraint.
    raw_organism = str(raw_intent.organism_term or "").casefold().strip()
    target_organism = str(target_intent.organism_term or "").casefold().strip()
    if raw_organism != target_organism:
        return False
    raw_accessions = {
        value.casefold().strip() for value in raw_intent.accession_terms if value.strip()
    }
    expected_accessions = {
        value.casefold().strip() for value in requested_accessions if value.strip()
    }
    # A bare assembly wrapper has no accession on either side. It is a valid
    # target-preserving request; explicit accessions still require exact sets.
    return raw_accessions == expected_accessions


def agent_code_fallback_is_active(
    todo: Mapping[str, Any],
    contract: Mapping[str, Any],
) -> bool:
    """Require the exact public-provider Phase 01 route and one explicit target."""

    activation = contract.get("activation")
    if not isinstance(activation, Mapping):
        return False
    if any(
        _todo_value(todo, field) != _nonempty_string(activation.get(field))
        for field in ("workflow", "phase_id", "stage_skill")
    ):
        return False
    if _todo_value(todo, "sequence_source_route") != activation.get(
        "sequence_source_route"
    ):
        return False
    target = _todo_value(todo, "requested_target")
    target_slug = _todo_value(todo, "target_slug")
    if (
        not target
        or not target_slug
        or len(_todo_requested_accessions(todo)) > 1
    ):
        return False
    requested_accessions = _todo_requested_accessions(todo)
    if not _todo_target_raw_is_compatible(
        todo,
        target=target,
        requested_accessions=requested_accessions,
    ):
        return False
    context = todo.get("context")
    context = context if isinstance(context, Mapping) else {}
    return not any(
        context.get(flag) is True
        for flag in ("uploaded_inventory", "has_uploaded_inputs", "upload_route")
    )


def _json_object(value: Any) -> dict[str, Any] | None:
    if isinstance(value, Mapping):
        return dict(value)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text.startswith("{"):
        return None
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return None
    return dict(parsed) if isinstance(parsed, Mapping) else None


def _provider_payload(run_output: Any) -> dict[str, Any] | None:
    """Extract one unambiguous provider object from a sandbox observation."""

    direct = _json_object(run_output)
    if direct is None:
        return None
    candidates: list[dict[str, Any]] = []
    if all(field in direct for field in ("status", "provider", "database")):
        candidates.append(direct)
    stdout = direct.get("stdout")
    stdout_payload = _json_object(stdout)
    if stdout_payload is not None and all(
        field in stdout_payload for field in ("status", "provider", "database")
    ):
        candidates.append(stdout_payload)
    unique = {
        json.dumps(candidate, sort_keys=True, separators=(",", ":"), default=str)
        for candidate in candidates
    }
    if len(unique) != 1:
        return None
    return candidates[0]


def _schema_payload(value: Any, schema_version: str) -> dict[str, Any] | None:
    direct = _json_object(value)
    candidates: list[dict[str, Any]] = []
    if direct is not None and direct.get("schema_version") == schema_version:
        candidates.append(direct)
    if direct is not None:
        stdout_payload = _json_object(direct.get("stdout"))
        if (
            stdout_payload is not None
            and stdout_payload.get("schema_version") == schema_version
        ):
            candidates.append(stdout_payload)
    unique = {
        json.dumps(candidate, sort_keys=True, separators=(",", ":"), default=str)
        for candidate in candidates
    }
    return candidates[0] if len(unique) == 1 else None


def _payload_query(payload: Mapping[str, Any]) -> str:
    return _nonempty_string(
        payload.get("query") or payload.get("requested_target_raw")
    )


def _sequence_bearing_records(records: Iterable[Any]) -> bool:
    for item in records:
        if not isinstance(item, Mapping):
            continue
        sequence = "".join(str(item.get("sequence") or "").split())
        if sequence and re.fullmatch(r"[A-Za-z*.-]+", sequence):
            return True
    return False


def classify_canonical_search_run(
    run: Mapping[str, Any],
    *,
    requested_target: str,
    contract: Mapping[str, Any],
    requested_accessions: tuple[str, ...] = (),
    requested_target_raw: str | None = None,
) -> PrimarySearchClassification:
    """Classify a canonical producer outcome without trusting prose flags.

    An exact nucleotide accession is a constraint on the ENA fallback call,
    not on the preceding UniProt evidence probe.  The latter is intentionally
    still a normal protein-name search and may validly return zero records;
    treating the accession as if it had to be present in that UniProt command
    incorrectly rejects the only route that can continue to ENA.  Keep the
    stricter accession/metadata checks for the ENA entrypoint itself.
    """

    run_input = run.get("input")
    command = (
        _nonempty_string(run_input.get("command"))
        if isinstance(run_input, Mapping)
        else ""
    )
    try:
        tokens = shlex.split(command, posix=True)
    except ValueError:
        return "untrusted_failure"
    entrypoint = next(
        (
            PurePosixPath(token).name
            for token in tokens
            if token.endswith(".py")
        ),
        "",
    )
    if entrypoint not in {"search_uniprot.py", "search_ena_nucleotide.py"}:
        return "untrusted_failure"
    supplied_queries = [
        tokens[index + 1]
        for index, token in enumerate(tokens[:-1])
        if token == "--query"
    ]
    allowed_queries = {requested_target}
    raw_target = _nonempty_string(requested_target_raw)
    if raw_target:
        allowed_queries.add(raw_target)
    if len(supplied_queries) != 1 or supplied_queries[0] not in allowed_queries:
        return "untrusted_failure"

    if requested_accessions:
        # An explicit nucleotide accession has a materially different provider
        # contract from a free-text search.  In particular, ENA returns a valid
        # empty metadata result for ``--query M62653.1`` while
        # ``--accession M62653.1`` resolves the record.  Treating the former as
        # biological zero and opening run_code would hide a canonical argv bug.
        if entrypoint == "search_ena_nucleotide.py":
            if len(requested_accessions) != 1:
                return "untrusted_failure"
            supplied_accessions = [
                tokens[index + 1]
                for index, token in enumerate(tokens[:-1])
                if token == "--accession"
            ]
            if supplied_accessions != [requested_accessions[0]]:
                return "untrusted_failure"
        elif entrypoint == "search_uniprot.py":
            # UniProt is evidence for the requested protein identity and does
            # not accept the nucleotide accession as a selector.  It is valid
            # (and expected for engineered reporters) for this probe to return
            # zero records before the exact ENA lookup.
            if any(token == "--accession" for token in tokens):
                return "untrusted_failure"
        else:
            return "untrusted_failure"
    elif any(token == "--accession" for token in tokens):
        return "untrusted_failure"

    payload = _provider_payload(run.get("output"))
    if payload is None:
        return "malformed_provider_result"
    if (
        not _nonempty_string(payload.get("provider"))
        or not _nonempty_string(payload.get("database"))
        or _payload_query(payload) not in allowed_queries
    ):
        return "malformed_provider_result"
    if requested_accessions and entrypoint == "search_ena_nucleotide.py":
        observed_accessions = payload.get("requested_accessions")
        if not isinstance(observed_accessions, list) or [
            _nonempty_string(value) for value in observed_accessions
        ] != list(requested_accessions):
            return "malformed_provider_result"
    records = payload.get("records")
    if not isinstance(records, list):
        records = payload.get("results")
    if not isinstance(records, list):
        # UniProt's canonical search envelope names its compact candidate
        # collection ``results_brief``.  Treat that declared collection exactly
        # like the ``records``/``results`` forms used by nucleotide providers;
        # otherwise a valid zero-result UniProt response is misclassified as a
        # malformed provider payload and the ENA fallback branch never opens.
        records = payload.get("results_brief")
    status = _nonempty_string(payload.get("status")).lower()
    error_type = _nonempty_string(payload.get("error_type"))
    unavailable_types = set(contract.get("provider_unavailable_error_types") or [])
    malformed_types = set(contract.get("malformed_provider_error_types") or [])

    if status in {"error", "unavailable", "sources_unavailable"}:
        if error_type in unavailable_types:
            return "provider_unavailable"
        if error_type in malformed_types:
            return "malformed_provider_result"
        return "untrusted_failure"
    if status not in {"success", "partial"} or not isinstance(records, list):
        return "malformed_provider_result"

    total_found = payload.get("total_found")
    if isinstance(total_found, bool) or not isinstance(total_found, int) or total_found < 0:
        return "malformed_provider_result"
    if total_found == 0:
        if records == [] and payload.get("error") in (None, ""):
            return "valid_zero_result"
        return "malformed_provider_result"
    if not records:
        return "malformed_provider_result"
    if _sequence_bearing_records(records):
        return "success"
    return "insufficient_sequence_evidence"


def resolver_requests_agent_recovery(
    resolver_output: Any,
    *,
    requested_target: str,
    contract: Mapping[str, Any],
) -> bool:
    """Accept only a target-bound resolver-owned recovery outcome."""

    payload = _json_object(resolver_output)
    if isinstance(payload, Mapping) and "decision_owner" not in payload:
        payload = _json_object(payload.get("stdout"))
    if payload is None:
        return False
    return bool(
        payload.get("status") == "requires_input"
        and payload.get("decision_owner") == "agent"
        and _nonempty_string(payload.get("requested_target")) == requested_target
        and _nonempty_string(payload.get("source_outcome"))
        in set(contract.get("resolver_source_outcomes") or [])
    )


def fallback_attempt_count(steps: Iterable[Any], *, todo_id: str) -> int:
    """Count every run_code attempt in this Todo, including malformed attempts."""

    count = 0
    for step in steps:
        if not isinstance(step, Mapping) or str(step.get("todo_id") or "") != todo_id:
            continue
        for run in step.get("tool_runs") or []:
            if isinstance(run, Mapping) and run.get("name") == "run_code":
                count += 1
    return count


def latest_validated_fallback(
    state: Mapping[str, Any],
    todo: Mapping[str, Any],
    *,
    contract: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Return the latest run_code marker only when that exact attempt validated."""

    todo_id = str(todo.get("id") or state.get("current_todo") or "")
    latest_run: Mapping[str, Any] | None = None
    for step in state.get("steps") or []:
        if not isinstance(step, Mapping) or str(step.get("todo_id") or "") != todo_id:
            continue
        for run in step.get("tool_runs") or []:
            if isinstance(run, Mapping) and run.get("name") == "run_code":
                latest_run = run
    if latest_run is None or latest_run.get("status") != "done" or latest_run.get(
        "error"
    ) not in (None, ""):
        return None
    output = _json_object(latest_run.get("output"))
    marker = (
        output.get("phase01_agent_code_fallback")
        if isinstance(output, Mapping)
        else None
    )
    if not isinstance(marker, Mapping):
        return None
    marker = dict(marker)
    target = _todo_value(todo, "requested_target")
    requested_accessions = _todo_requested_accessions(todo)
    attempt = marker.get("attempt")
    if (
        isinstance(attempt, bool)
        or not isinstance(attempt, int)
        or not 1 <= attempt <= int(contract.get("max_attempts") or 0)
        or marker.get("requested_target") != target
        or marker.get("requested_accessions") != list(requested_accessions)
    ):
        return None
    expected_path = fallback_output_path(
        todo,
        attempt=attempt,
        contract=contract,
    )
    digest = str(marker.get("output_sha256") or "").strip().lower()
    if marker.get("output_path") != expected_path or _SHA256_RE.fullmatch(digest) is None:
        return None
    binding = marker.get("resolver_binding")
    if marker.get("status") == "success":
        if (
            not isinstance(binding, Mapping)
            or binding.get("entrypoint") != contract.get("resolver_entrypoint")
            or binding.get("option") != contract.get("resolver_option")
            or binding.get("path") != expected_path
            or str(binding.get("sha256") or "").strip().lower()
            != _canonical_sha256(digest, field="output_sha256")
        ):
            return None
    elif binding is not None:
        return None
    return marker


def latest_validated_fallback_ordinal(
    state: Mapping[str, Any],
    todo: Mapping[str, Any],
    *,
    contract: Mapping[str, Any],
) -> int | None:
    """Return the global run ordinal of the latest validated fallback marker."""

    todo_id = str(todo.get("id") or state.get("current_todo") or "")
    latest_ordinal: int | None = None
    ordinal = 0
    for step in state.get("steps") or []:
        if not isinstance(step, Mapping) or str(step.get("todo_id") or "") != todo_id:
            continue
        for run in step.get("tool_runs") or []:
            ordinal += 1
            if not isinstance(run, Mapping) or run.get("name") != "run_code":
                continue
            probe_state = {
                **dict(state),
                "steps": [
                    {
                        "todo_id": todo_id,
                        "tool_runs": [run],
                    }
                ],
            }
            if latest_validated_fallback(
                probe_state,
                todo,
                contract=contract,
            ) is not None:
                latest_ordinal = ordinal
    return latest_ordinal


def next_fallback_attempt(
    steps: Iterable[Any],
    *,
    todo_id: str,
    contract: Mapping[str, Any],
) -> int | None:
    used = fallback_attempt_count(steps, todo_id=todo_id)
    maximum = int(contract.get("max_attempts") or 0)
    return used + 1 if used < maximum else None


def phase01_fallback_trigger(
    state: Mapping[str, Any],
    todo: Mapping[str, Any],
    *,
    contract: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Return the latest typed recovery trigger for the active Phase 01 Todo.

    A valid empty UniProt result is not terminal because the declared ENA
    producer has not run yet.  A valid empty/metadata-only ENA result is the
    end of the canonical provider chain and may open bounded alternate public
    retrieval.  Provider outages and canonical malformed outputs may open it
    immediately because the normal ordered route cannot validate a missing
    producer artifact.  Exact-accession argv mismatches remain untrusted and
    never appear here.
    """

    if not agent_code_fallback_is_active(todo, contract):
        return None
    todo_id = str(todo.get("id") or state.get("current_todo") or "")
    target = _todo_value(todo, "requested_target")
    requested_accessions = _todo_requested_accessions(todo)
    allowed = set(contract.get("trigger_classifications") or [])
    latest: dict[str, Any] | None = None
    ordinal = 0
    for step in state.get("steps") or []:
        if not isinstance(step, Mapping) or str(step.get("todo_id") or "") != todo_id:
            continue
        for run in step.get("tool_runs") or []:
            ordinal += 1
            if not isinstance(run, Mapping) or run.get("name") != "run_command":
                continue
            run_input = run.get("input")
            command = (
                _nonempty_string(run_input.get("command"))
                if isinstance(run_input, Mapping)
                else ""
            )
            try:
                tokens = shlex.split(command, posix=True)
            except ValueError:
                continue
            entrypoint = next(
                (
                    PurePosixPath(token).name
                    for token in tokens
                    if token.endswith(".py")
                ),
                "",
            )
            if entrypoint == "resolve_multisource_identity.py":
                if resolver_requests_agent_recovery(
                    run.get("output"),
                    requested_target=target,
                    contract=contract,
                ):
                    latest = {
                        "classification": "resolver_agent_recovery",
                        "entrypoint": entrypoint,
                        "ordinal": ordinal,
                    }
                continue
            if entrypoint not in {
                "search_uniprot.py",
                "search_ena_nucleotide.py",
            }:
                continue
            classification = classify_canonical_search_run(
                run,
                requested_target=target,
                requested_accessions=requested_accessions,
                requested_target_raw=(
                    _todo_value(todo, "requested_target_raw") or target
                ),
                contract=contract,
            )
            if classification not in allowed:
                continue
            if (
                classification
                in {"valid_zero_result", "insufficient_sequence_evidence"}
                and entrypoint != "search_ena_nucleotide.py"
            ):
                continue
            latest = {
                "classification": classification,
                "entrypoint": entrypoint,
                "ordinal": ordinal,
            }
    if latest is None:
        return None
    return {
        **latest,
        "requested_target": target,
        "requested_accessions": list(requested_accessions),
        "contract_ref": dict(contract.get("contract_ref") or {}),
    }


def fallback_run_code_request_error(
    state: Mapping[str, Any],
    todo: Mapping[str, Any],
    tool_input: Any,
    *,
    contract: Mapping[str, Any],
) -> str | None:
    """Validate that one run_code request is an activated bounded attempt."""

    trigger = phase01_fallback_trigger(state, todo, contract=contract)
    if trigger is None:
        return "phase01_agent_code_fallback_not_activated"
    todo_id = str(todo.get("id") or state.get("current_todo") or "")
    runs = [
        run
        for step in state.get("steps") or []
        if isinstance(step, Mapping)
        and str(step.get("todo_id") or "") == todo_id
        for run in step.get("tool_runs") or []
        if isinstance(run, Mapping) and run.get("name") == "run_code"
    ]
    pending_count = sum(
        str(run.get("status") or "") == "running" for run in runs
    )
    if pending_count > 1:
        return "phase01_agent_code_fallback_parallel_attempts_forbidden"
    has_pending = pending_count == 1
    attempt = len(runs) if has_pending else len(runs) + 1
    if attempt < 1 or attempt > int(contract.get("max_attempts") or 0):
        return "phase01_agent_code_fallback_attempt_budget_exhausted"
    if not isinstance(tool_input, Mapping):
        return "phase01_agent_code_fallback_input_invalid"
    code = tool_input.get("code")
    language = _nonempty_string(tool_input.get("language") or "python")
    if (
        not isinstance(code, str)
        or not code.strip()
        or len(code) > 50000
        or language != "python"
    ):
        return "phase01_agent_code_fallback_input_invalid"
    expected_path = fallback_output_path(
        todo,
        attempt=attempt,
        contract=contract,
    )
    required_literals = {
        expected_path,
        _todo_value(todo, "requested_target"),
        str(contract.get("result_schema_version") or ""),
        str(contract.get("receipt_schema_version") or ""),
        *_todo_requested_accessions(todo),
    }
    if any(literal not in code for literal in required_literals):
        return "phase01_agent_code_fallback_binding_missing"
    return None


def fallback_artifact_requirements(
    todo: Mapping[str, Any],
    *,
    attempt: int,
    contract: Mapping[str, Any],
) -> dict[str, Any]:
    """Expose existing artifact constraints without granting recovery authority.

    Both executor guidance and validation feedback use this projection of the
    installed contract.  In the legacy artifact schema, ``requested_target_raw``
    binds the canonical identity, not the original user sentence carried by the
    Todo.  Provider-specific query syntax belongs in the actual request URL,
    never in the semantic query binding.  Validation remains authoritative.
    """

    if not agent_code_fallback_is_active(todo, contract):
        raise SequenceSearchFallbackEvidenceError("fallback_route_not_active")
    target = _todo_value(todo, "requested_target")
    requested_accessions = list(_todo_requested_accessions(todo))
    return {
        "expected_attempt": attempt,
        "expected_output_path": fallback_output_path(
            todo, attempt=attempt, contract=contract
        ),
        "expected_requested_target": target,
        "expected_target_raw": target,
        "expected_query": requested_accessions[0] if requested_accessions else target,
        "expected_requested_accessions": requested_accessions,
        "result_schema_version": contract["result_schema_version"],
        "receipt_schema_version": contract["receipt_schema_version"],
        "allowed_statuses": list(contract["terminal_statuses"]),
        "required_provenance_fields": list(contract["required_provenance_fields"]),
        "required_record_fields": list(contract["required_record_fields"]),
        "required_cds_fields": ["feature_type", "feature_id", "location"],
        "allowed_url_schemes": list(contract["allowed_url_schemes"]),
        "forbid_private_networks": contract["forbid_private_networks"],
    }


def fallback_executor_instruction(
    state: Mapping[str, Any],
    todo: Mapping[str, Any],
    *,
    contract: Mapping[str, Any],
) -> str | None:
    """Build the compact contract instruction for the one executor code turn."""

    trigger = phase01_fallback_trigger(state, todo, contract=contract)
    if trigger is None:
        return None
    validated = latest_validated_fallback(state, todo, contract=contract)
    if validated is not None and validated.get("status") == "success":
        validated_ordinal = latest_validated_fallback_ordinal(
            state,
            todo,
            contract=contract,
        )
        trigger_ordinal = trigger.get("ordinal")
        if (
            validated_ordinal is not None
            and isinstance(trigger_ordinal, int)
            and trigger_ordinal <= validated_ordinal
        ):
            return None
    todo_id = str(todo.get("id") or state.get("current_todo") or "")
    attempt = next_fallback_attempt(
        state.get("steps") or [],
        todo_id=todo_id,
        contract=contract,
    )
    if attempt is None:
        return None
    target = _todo_value(todo, "requested_target")
    requested_accessions = _todo_requested_accessions(todo)
    requirements = fallback_artifact_requirements(
        todo, attempt=attempt, contract=contract
    )
    output_path = requirements["expected_output_path"]
    return (
        "[phase01_agent_code_fallback]\n"
        f"Typed trigger: {trigger['classification']} from "
        f"{trigger['entrypoint']}. This authorizes exactly fallback attempt "
        f"{attempt}/{contract['max_attempts']} for immutable target "
        f"{json.dumps(target, ensure_ascii=False)}. Use run_code with Python to "
        "query a public HTTPS nucleotide provider; do not retry the same failed "
        "Skill endpoint, do not select an identity, and do not create FASTA or "
        "identity/review artifacts. Write one JSON artifact to exactly "
        f"{output_path} with schema_version={contract['result_schema_version']}, "
        "status in success|zero_result|provider_unavailable|malformed_result, "
        "provider/database/query/requested_target_raw/requested_accessions/"
        "total_found/records and a non-empty provenance array. "
        "Artifact requirements (from installed contract): "
        f"{json.dumps(requirements, ensure_ascii=False, separators=(',', ':'))}\n"
        "Set artifact query and each provenance query exactly to expected_query, "
        "and artifact requested_target_raw exactly to expected_target_raw (the "
        "canonical requested_target, NOT the original assembly sentence). "
        "Provider-specific query expressions belong in the actual request URL; "
        "do not replace the semantic query or add unrequested organism/taxonomy "
        "filters. Every provenance row must include ALL required_provenance_fields, "
        "even on failure: provider/database/query must match the artifact; url "
        "must be the actual public HTTPS request URL without credentials or "
        "private/local hosts; status must describe the actual outcome; http_status "
        "must be the actual response integer, or null only when no HTTP response "
        "was received; retrieved_at must be the actual timezone-aware observation "
        "timestamp; response_sha256 must be SHA-256 of the actual response bytes. "
        "Hash empty bytes only when an explicitly observed request received no "
        "response, and retain a safe diagnostic exception category. Never reuse "
        "the earlier provider's URL, timestamp, or digest as recovery evidence. "
        "Do not catch every exception and silently label it provider_unavailable: "
        "transport timeout/connection, valid empty results, and malformed content "
        "are distinct; an invalid-query HTTP 400 is not a network/provider outage. "
        "Retain actual HTTP status and a safe diagnostic category, never raw "
        "exception text, credentials, private paths, or sensitive response bodies. "
        "For every status "
        "including provider_unavailable, zero_result, and malformed_result, write "
        f"requested_accessions={json.dumps(list(requested_accessions), ensure_ascii=False)} "
        "at the artifact top level and in every provenance row; a non-success "
        "outage result must use total_found=0 and records=[]. Success records "
        "must contain ALL required_record_fields, including accession, source_database, "
        "source_sequence_type, record_role=whole_record, title, organism, "
        "nucleotide sequence, SHA-256 of its whitespace-stripped uppercase ASCII "
        "bytes, and authoritative CDS features. Each "
        "CDS feature must contain feature_type=CDS, a non-empty feature_id, a "
        "non-empty location, and partial=false/pseudo=false (do not infer or "
        "manufacture a CDS feature). Finally print one JSON receipt and no other stdout with "
        f"schema_version={contract['receipt_schema_version']}, attempt={attempt}, "
        f"requested_target={json.dumps(target, ensure_ascii=False)}, status, "
        f"requested_accessions={json.dumps(list(requested_accessions), ensure_ascii=False)}, "
        "output_path, and byte-derived output_sha256. "
        + (
            "This is an exact-accession recovery: query exactly "
            f"{json.dumps(requested_accessions[0], ensure_ascii=False)}, record the "
            "same one-item requested_accessions list in the artifact, receipt, "
            "and every provenance row, and accept success only when a returned "
            "record accession exactly equals that versioned accession. Do not "
            "broaden back to a name search. "
            if len(requested_accessions) == 1
            else "Record requested_accessions=[] in the artifact, receipt, and every provenance row. "
        )
        + "The runtime validates the "
        "file bytes and only then passes success to the canonical resolver."
    )


def fallback_output_path(
    todo: Mapping[str, Any],
    *,
    attempt: int,
    contract: Mapping[str, Any],
) -> str:
    slug = _todo_value(todo, "target_slug")
    if not slug or isinstance(attempt, bool) or not 1 <= attempt <= int(
        contract.get("max_attempts") or 0
    ):
        raise SequenceSearchFallbackEvidenceError(
            "fallback_output_path_binding_invalid"
        )
    return str(contract["output_path_template"]).format(
        target_slug=slug,
        attempt=attempt,
    )


def _canonical_sha256(value: Any, *, field: str) -> str:
    match = _SHA256_RE.fullmatch(str(value or "").strip())
    if match is None:
        raise SequenceSearchFallbackEvidenceError(f"{field}_invalid")
    return match.group(1).lower()


def _valid_public_https_url(
    value: Any,
    *,
    allowed_schemes: set[str],
    forbid_private_networks: bool,
) -> bool:
    text = _nonempty_string(value)
    if not text:
        return False
    parsed = urlsplit(text)
    if (
        parsed.scheme.lower() not in allowed_schemes
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return False
    host = parsed.hostname.rstrip(".").lower()
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        return False
    if forbid_private_networks:
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            if not address.is_global:
                return False
    return True


def _valid_timestamp(value: Any) -> bool:
    text = _nonempty_string(value)
    if not text:
        return False
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None


def _validate_provenance(
    rows: Any,
    *,
    payload: Mapping[str, Any],
    contract: Mapping[str, Any],
) -> list[dict[str, Any]]:
    if not isinstance(rows, list) or not rows:
        raise SequenceSearchFallbackEvidenceError("fallback_provenance_missing")
    required = set(contract.get("required_provenance_fields") or [])
    allowed_statuses = set(contract.get("terminal_statuses") or [])
    allowed_schemes = set(contract.get("allowed_url_schemes") or [])
    result: list[dict[str, Any]] = []
    for raw in rows:
        if not isinstance(raw, Mapping) or not required.issubset(raw):
            raise SequenceSearchFallbackEvidenceError(
                "fallback_provenance_fields_missing"
            )
        row = dict(raw)
        if any(
            _nonempty_string(row.get(field)) != _nonempty_string(payload.get(field))
            for field in ("provider", "database", "query")
        ):
            raise SequenceSearchFallbackEvidenceError(
                "fallback_provenance_binding_mismatch"
            )
        if row.get("requested_accessions") != payload.get("requested_accessions"):
            raise SequenceSearchFallbackEvidenceError(
                "fallback_provenance_accessions_mismatch"
            )
        if row.get("status") not in allowed_statuses:
            raise SequenceSearchFallbackEvidenceError(
                "fallback_provenance_status_invalid"
            )
        http_status = row.get("http_status")
        if http_status is not None and (
            isinstance(http_status, bool)
            or not isinstance(http_status, int)
            or not 100 <= http_status <= 599
        ):
            raise SequenceSearchFallbackEvidenceError(
                "fallback_provenance_http_status_invalid"
            )
        if not _valid_public_https_url(
            row.get("url"),
            allowed_schemes=allowed_schemes,
            forbid_private_networks=contract.get("forbid_private_networks") is True,
        ):
            raise SequenceSearchFallbackEvidenceError(
                "fallback_provenance_url_invalid"
            )
        if not _valid_timestamp(row.get("retrieved_at")):
            raise SequenceSearchFallbackEvidenceError(
                "fallback_provenance_timestamp_invalid"
            )
        _canonical_sha256(row.get("response_sha256"), field="response_sha256")
        result.append(row)
    return result


def _validate_records(
    rows: Any,
    *,
    contract: Mapping[str, Any],
    requested_accessions: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    if not isinstance(rows, list):
        raise SequenceSearchFallbackEvidenceError("fallback_records_invalid")
    required = set(contract.get("required_record_fields") or [])
    result: list[dict[str, Any]] = []
    seen: dict[str, str] = {}
    for raw in rows:
        if not isinstance(raw, Mapping) or not required.issubset(raw):
            raise SequenceSearchFallbackEvidenceError(
                "fallback_record_fields_missing"
            )
        row = dict(raw)
        accession = _nonempty_string(row.get("accession"))
        if _ACCESSION_RE.fullmatch(accession) is None:
            raise SequenceSearchFallbackEvidenceError(
                "fallback_record_accession_invalid"
            )
        if any(
            not _nonempty_string(row.get(field))
            for field in (
                "source_database",
                "source_sequence_type",
                "record_role",
                "title",
                "organism",
            )
        ):
            raise SequenceSearchFallbackEvidenceError(
                "fallback_record_identity_invalid"
            )
        if row.get("record_role") != "whole_record":
            raise SequenceSearchFallbackEvidenceError(
                "fallback_record_role_invalid"
            )
        sequence = "".join(str(row.get("sequence") or "").split()).upper()
        if not sequence or _DNA_RE.fullmatch(sequence) is None:
            raise SequenceSearchFallbackEvidenceError(
                "fallback_record_sequence_invalid"
            )
        digest = hashlib.sha256(sequence.encode("ascii")).hexdigest()
        if _canonical_sha256(
            row.get("sequence_sha256"), field="sequence_sha256"
        ) != digest:
            raise SequenceSearchFallbackEvidenceError(
                "fallback_record_sequence_sha256_mismatch"
            )
        features = row.get("cds_features")
        if not isinstance(features, list) or not features:
            raise SequenceSearchFallbackEvidenceError(
                "fallback_record_cds_features_missing"
            )
        for feature in features:
            if (
                not isinstance(feature, Mapping)
                or feature.get("feature_type") != "CDS"
                or not _nonempty_string(feature.get("feature_id"))
                or not _nonempty_string(feature.get("location"))
                or feature.get("partial") is True
                or feature.get("pseudo") is True
            ):
                raise SequenceSearchFallbackEvidenceError(
                    "fallback_record_cds_feature_invalid"
                )
        stable_accession = accession.upper().split(".", 1)[0]
        previous = seen.get(stable_accession)
        if previous is not None and previous != digest:
            raise SequenceSearchFallbackEvidenceError(
                "fallback_record_conflicting_bytes"
            )
        seen[stable_accession] = digest
        result.append(row)
    if requested_accessions:
        if len(requested_accessions) != 1 or not any(
            _nonempty_string(row.get("accession")) == requested_accessions[0]
            or _nonempty_string(row.get("accession_version"))
            == requested_accessions[0]
            for row in result
        ):
            raise SequenceSearchFallbackEvidenceError(
                "fallback_exact_accession_not_returned"
            )
    return result


def validate_fallback_artifact(
    *,
    todo: Mapping[str, Any],
    receipt_value: Any,
    artifact_bytes: bytes,
    contract: Mapping[str, Any],
    expected_attempt: int,
) -> dict[str, Any]:
    """Validate one run_code receipt and the exact artifact bytes it names."""

    if not agent_code_fallback_is_active(todo, contract):
        raise SequenceSearchFallbackEvidenceError("fallback_route_not_active")
    receipt = _schema_payload(
        receipt_value,
        str(contract.get("receipt_schema_version") or ""),
    )
    if receipt is None:
        raise SequenceSearchFallbackEvidenceError("fallback_receipt_invalid")
    if receipt.get("attempt") != expected_attempt:
        raise SequenceSearchFallbackEvidenceError("fallback_attempt_mismatch")
    target = _todo_value(todo, "requested_target")
    requested_accessions = _todo_requested_accessions(todo)
    if _nonempty_string(receipt.get("requested_target")) != target:
        raise SequenceSearchFallbackEvidenceError("fallback_target_mismatch")
    if receipt.get("requested_accessions") != list(requested_accessions):
        raise SequenceSearchFallbackEvidenceError(
            "fallback_receipt_accessions_mismatch"
        )
    expected_path = fallback_output_path(
        todo,
        attempt=expected_attempt,
        contract=contract,
    )
    if _nonempty_string(receipt.get("output_path")) != expected_path:
        raise SequenceSearchFallbackEvidenceError("fallback_output_path_mismatch")
    observed_sha256 = hashlib.sha256(artifact_bytes).hexdigest()
    if _canonical_sha256(
        receipt.get("output_sha256"), field="output_sha256"
    ) != observed_sha256:
        raise SequenceSearchFallbackEvidenceError("fallback_output_sha256_mismatch")

    try:
        decoded = json.loads(artifact_bytes.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise SequenceSearchFallbackEvidenceError(
            "fallback_artifact_malformed"
        ) from exc
    if not isinstance(decoded, Mapping):
        raise SequenceSearchFallbackEvidenceError("fallback_artifact_malformed")
    payload = dict(decoded)
    if payload.get("schema_version") != contract.get("result_schema_version"):
        raise SequenceSearchFallbackEvidenceError(
            "fallback_artifact_schema_invalid"
        )
    status = _nonempty_string(payload.get("status"))
    if status not in set(contract.get("terminal_statuses") or []):
        raise SequenceSearchFallbackEvidenceError("fallback_status_invalid")
    if receipt.get("status") != status:
        raise SequenceSearchFallbackEvidenceError("fallback_receipt_status_mismatch")
    if _nonempty_string(payload.get("requested_target_raw")) != target:
        raise SequenceSearchFallbackEvidenceError("fallback_target_mismatch")
    if payload.get("requested_accessions") != list(requested_accessions):
        raise SequenceSearchFallbackEvidenceError(
            "fallback_artifact_accessions_mismatch"
        )
    if any(
        not _nonempty_string(payload.get(field))
        for field in ("provider", "database", "query")
    ):
        raise SequenceSearchFallbackEvidenceError(
            "fallback_provider_binding_missing"
        )
    expected_query = requested_accessions[0] if requested_accessions else target
    if _nonempty_string(payload.get("query")) != expected_query:
        raise SequenceSearchFallbackEvidenceError("fallback_query_mismatch")
    provenance = _validate_provenance(
        payload.get("provenance"),
        payload=payload,
        contract=contract,
    )
    # A non-success recovery result is an outage/empty-evidence observation, not
    # a sequence candidate.  It must still be bound to the exact requested
    # accession in its envelope and provenance, but it cannot be required to
    # return that accession as a record.  Successful evidence retains the
    # strict versioned-accession and CDS-feature checks below.
    records = _validate_records(
        payload.get("records"),
        contract=contract,
        requested_accessions=requested_accessions if status == "success" else (),
    )
    total_found = payload.get("total_found")
    if isinstance(total_found, bool) or not isinstance(total_found, int) or total_found < 0:
        raise SequenceSearchFallbackEvidenceError("fallback_total_found_invalid")

    if status == "success":
        if total_found <= 0 or not records:
            raise SequenceSearchFallbackEvidenceError(
                "fallback_success_without_records"
            )
        if not any(row.get("status") == "success" for row in provenance):
            raise SequenceSearchFallbackEvidenceError(
                "fallback_success_without_success_provenance"
            )
    else:
        if total_found != 0 or records:
            raise SequenceSearchFallbackEvidenceError(
                "fallback_terminal_status_has_records"
            )
        if not any(row.get("status") == status for row in provenance):
            raise SequenceSearchFallbackEvidenceError(
                "fallback_terminal_status_provenance_mismatch"
            )

    return {
        "status": status,
        "attempt": expected_attempt,
        "requested_target": target,
        "requested_accessions": list(requested_accessions),
        "output_path": expected_path,
        "output_sha256": observed_sha256,
        "provider": payload["provider"],
        "database": payload["database"],
        "query": payload["query"],
        "total_found": total_found,
        "records": records,
        "provenance": provenance,
        "resolver_binding": (
            {
                "entrypoint": contract["resolver_entrypoint"],
                "option": contract["resolver_option"],
                "path": expected_path,
                "sha256": observed_sha256,
            }
            if status == "success"
            else None
        ),
        "contract_ref": dict(contract.get("contract_ref") or {}),
    }


__all__ = [
    "PrimarySearchClassification",
    "SequenceSearchFallbackContractError",
    "SequenceSearchFallbackEvidenceError",
    "agent_code_fallback_is_active",
    "classify_canonical_search_run",
    "fallback_attempt_count",
    "fallback_artifact_requirements",
    "fallback_executor_instruction",
    "fallback_output_path",
    "fallback_run_code_request_error",
    "load_agent_code_fallback_contract",
    "latest_validated_fallback",
    "latest_validated_fallback_ordinal",
    "next_fallback_attempt",
    "phase01_fallback_trigger",
    "resolver_requests_agent_recovery",
    "validate_agent_code_fallback_contract",
    "validate_fallback_artifact",
]
