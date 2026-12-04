"""Trusted Phase 01 receipt boundary for initial sequence candidate sets.

The initial public-search review is set-valued: every selected row becomes an
independent workflow identity.  This module deliberately mints authority from
the validated typed payload plus the exact current-Run producer artifact bytes;
free-form feedback, target names, or digest-shaped strings are not sufficient.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path, PurePosixPath
from typing import Any, Mapping

from agent_worker.skill_interaction_contract import (
    SkillInteractionContractError,
    load_skill_interaction,
    validate_skill_selection_response,
)


CANDIDATE_SET_REVIEW_TYPE = "sequence_selection"
CANDIDATE_SET_DECISION = "candidate_set_selected"
CANDIDATE_SET_INTERACTION_OWNER = "uniprot-search"
CANDIDATE_SET_INTERACTION_CONTRACT_ID = (
    "uniprot-search.sequence-identity-review.v1"
)
CANDIDATE_SET_INTERACTION_ID = "candidate_set_selection"
CANDIDATE_SET_INTERACTION_PATH = (
    "skills/uniprot-search/contracts/sequence_identity_review.v1.json"
)
CANDIDATE_SET_ARTIFACT_BINDING_SCHEMA = (
    "sequence_candidate_set_artifacts.v1"
)
CANDIDATE_SET_RECEIPT_SCHEMA = "sequence_candidate_set_receipt.v1"
CANDIDATE_DISCOVERY_RECORD_SCHEMA = "sequence_candidate_discovery_ready.v1"
CANDIDATE_COHORT_ARTIFACT_SCHEMA = "sequence_candidate_cohort_artifacts.v1"

_REPO_ROOT = Path(__file__).resolve().parents[1]
_STRICT_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_HEX_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ARTIFACT_ROLES = {
    "candidates": "sequence_candidates",
    "review_payload": "sequence_candidate_review_payload",
}


def _context(todo: Mapping[str, Any]) -> Mapping[str, Any]:
    value = todo.get("context")
    return value if isinstance(value, Mapping) else {}


def _consistent_text(todo: Mapping[str, Any], field: str) -> str | None:
    values = [
        str(value).strip()
        for value in (todo.get(field), _context(todo).get(field))
        if value not in (None, "", [], {})
    ]
    if not values or len(set(values)) != 1:
        return None
    value = values[0]
    if not value or any(character in value for character in "\r\n\x00"):
        return None
    return value


def _todo_targets(todo: Mapping[str, Any]) -> list[str]:
    context = _context(todo)
    plural_values: list[Any] = []
    for source in (todo, context):
        for field in (
            "requested_targets",
            "sequence_candidate_requested_targets",
        ):
            value = source.get(field)
            if isinstance(value, list) and value:
                plural_values.append(value)
    normalized_plural = [
        [str(item or "").strip() for item in values]
        for values in plural_values
    ]
    if normalized_plural:
        if (
            any(not item for values in normalized_plural for item in values)
            or any(values != normalized_plural[0] for values in normalized_plural[1:])
            or len(set(normalized_plural[0])) != len(normalized_plural[0])
        ):
            return []
        return normalized_plural[0]
    scalar = _consistent_text(todo, "requested_target")
    if scalar is None:
        scalar = _consistent_text(todo, "target")
    return [scalar] if scalar else []


def _strict_sha256(value: Any) -> str | None:
    digest = str(value or "").strip().lower()
    return digest if _STRICT_SHA256_RE.fullmatch(digest) else None


def _hex_sha256(value: Any) -> str | None:
    digest = str(value or "").strip().lower().removeprefix("sha256:")
    return digest if _HEX_SHA256_RE.fullmatch(digest) else None


def _artifact_path(value: Any) -> str | None:
    raw = str(value or "").strip()
    if not raw or any(character in raw for character in "\r\n\x00"):
        return None
    path = PurePosixPath(raw)
    if ".." in path.parts or raw.endswith("/"):
        return None
    if path.is_absolute() and not raw.startswith("/home/user/bucket/"):
        return None
    return path.as_posix()


def _artifact_aliases(path: str) -> set[str]:
    aliases = {PurePosixPath(path).as_posix()}
    prefix = "/home/user/bucket/"
    if path.startswith(prefix):
        aliases.add(path[len(prefix) :])
    else:
        aliases.add(prefix + path.lstrip("/"))
    return aliases


def _canonical_artifact_evidence_for_digest(value: Any) -> dict[str, Any] | None:
    """Return the path-stable artifact evidence used by receipt digests.

    The worker signs evidence while it is still inside the sandbox, where the
    workspace may be spelled ``/home/user/bucket/<relative>``.  Public event
    projection intentionally removes that private prefix before the same
    receipt is persisted/replayed.  Hashing the spelling would therefore make
    an otherwise byte-identical receipt unverifiable from history.  Normalize
    only the two already-validated artifact references to one canonical
    *internal* workspace spelling for digest input; retain the original
    evidence object in the receipt and keep the existing path boundary (only
    the sandbox bucket absolute prefix is accepted).

    This helper is deliberately strict.  It does not accept arbitrary
    absolute paths, repair malformed references, or omit any evidence fields.
    """

    if not isinstance(value, Mapping):
        return None
    canonical = copy.deepcopy(dict(value))
    prefix = "/home/user/bucket/"
    for key in ("candidates_artifact", "review_artifact"):
        artifact = canonical.get(key)
        if not isinstance(artifact, Mapping):
            return None
        normalized_path = _artifact_path(artifact.get("path"))
        if normalized_path is None:
            return None
        if normalized_path.startswith(prefix):
            relative_path = normalized_path[len(prefix) :]
        else:
            relative_path = normalized_path
        if not relative_path or relative_path.startswith("/"):
            return None
        artifact_copy = dict(artifact)
        artifact_copy["path"] = prefix + relative_path
        canonical[key] = artifact_copy
    return canonical


def _receipt_digest_payload(receipt: Mapping[str, Any]) -> dict[str, Any] | None:
    """Project one receipt into the exact path-stable digest payload."""

    if not isinstance(receipt, Mapping):
        return None
    payload = copy.deepcopy(dict(receipt))
    artifact_evidence = _canonical_artifact_evidence_for_digest(
        payload.get("artifact_byte_evidence")
    )
    if artifact_evidence is None:
        return None
    payload["artifact_byte_evidence"] = artifact_evidence
    payload.pop("receipt_sha256", None)
    return payload


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _canonical_sha256(value: Any) -> str:
    return "sha256:" + hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _loaded_object(raw: bytes) -> dict[str, Any] | None:
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return copy.deepcopy(dict(value)) if isinstance(value, Mapping) else None


def _review_data(review_input: Any) -> Mapping[str, Any] | None:
    if not isinstance(review_input, Mapping):
        return None
    data = review_input.get("data")
    return data if isinstance(data, Mapping) else None


def sequence_candidate_set_interaction_binding_matches(binding: Any) -> bool:
    """Verify the exact installed candidate-set interaction and file digest."""

    if not isinstance(binding, Mapping):
        return False
    try:
        _manifest, interaction, reference = load_skill_interaction(
            binding,
            expected_kind="selection",
        )
    except SkillInteractionContractError:
        return False
    return bool(
        reference
        == {
            "schema_version": "skill_interaction_binding.v1",
            "contract_id": CANDIDATE_SET_INTERACTION_CONTRACT_ID,
            "interaction_id": CANDIDATE_SET_INTERACTION_ID,
            "owner_skill": CANDIDATE_SET_INTERACTION_OWNER,
            "path": CANDIDATE_SET_INTERACTION_PATH,
            "sha256": str(binding.get("sha256") or "").strip().lower(),
        }
        and interaction.get("review_type") == CANDIDATE_SET_REVIEW_TYPE
    )


def sequence_candidate_set_artifact_binding(
    producer_result: Any,
    *,
    workflow_run_id: str,
    workflow_instance_id: str,
) -> dict[str, Any] | None:
    """Project one canonical resolver result into hidden current-Run card data."""

    if not isinstance(producer_result, Mapping):
        return None
    review = producer_result.get("review")
    interaction = (
        review.get("interaction_contract")
        if isinstance(review, Mapping)
        else None
    )
    if (
        producer_result.get("status") != "requires_review"
        or not sequence_candidate_set_interaction_binding_matches(interaction)
        or not workflow_run_id
        or not workflow_instance_id
    ):
        return None
    output_files = producer_result.get("output_files")
    output_artifacts = producer_result.get("output_artifacts")
    if not isinstance(output_files, Mapping) or not isinstance(
        output_artifacts, list
    ):
        return None
    by_role: dict[str, Mapping[str, Any]] = {}
    for artifact in output_artifacts:
        if not isinstance(artifact, Mapping):
            return None
        role = str(artifact.get("role") or "").strip()
        if role in by_role:
            return None
        by_role[role] = artifact
    if set(by_role) != set(_ARTIFACT_ROLES.values()):
        return None
    result: dict[str, Any] = {
        "schema_version": CANDIDATE_SET_ARTIFACT_BINDING_SCHEMA,
        "workflow_run_id": workflow_run_id,
        "workflow_instance_id": workflow_instance_id,
    }
    for output_key, role in _ARTIFACT_ROLES.items():
        artifact = by_role[role]
        path = _artifact_path(artifact.get("path"))
        output_path = _artifact_path(output_files.get(output_key))
        digest = _strict_sha256(artifact.get("sha256"))
        if (
            path is None
            or output_path is None
            or digest is None
            or not (_artifact_aliases(path) & _artifact_aliases(output_path))
        ):
            return None
        result[output_key] = {
            "role": role,
            "path": path,
            "sha256": digest,
        }
    if result["candidates"]["path"] == result["review_payload"]["path"]:
        return None
    return result


def validated_sequence_candidate_discovery(
    *,
    todo: Any,
    producer_result: Any,
    artifact_bytes: Any,
) -> dict[str, Any] | None:
    """Validate one discovery-only resolver result against its real bytes."""

    if not isinstance(todo, Mapping) or not isinstance(producer_result, Mapping):
        return None
    todo_id = str(todo.get("id") or "").strip()
    workflow_run_id = _consistent_text(todo, "workflow_run_id")
    workflow_instance_id = _consistent_text(todo, "workflow_instance_id")
    targets = _todo_targets(todo)
    if (
        not todo_id
        or workflow_run_id is None
        or workflow_instance_id is None
        or len(targets) != 1
    ):
        return None
    target = targets[0]
    binding = sequence_candidate_set_artifact_binding(
        producer_result,
        workflow_run_id=workflow_run_id,
        workflow_instance_id=workflow_instance_id,
    )
    review = producer_result.get("review")
    if binding is None or not isinstance(review, Mapping):
        return None
    data = {
        **copy.deepcopy(dict(review)),
        "workflow_run_id": workflow_run_id,
        "workflow_instance_id": workflow_instance_id,
        "candidate_set_artifacts": binding,
    }
    interaction_contract = review.get("interaction_contract")
    byte_evidence = _artifact_byte_evidence(
        data=data,
        artifact_binding=binding,
        artifact_bytes=artifact_bytes,
        interaction_contract=(
            interaction_contract
            if isinstance(interaction_contract, Mapping)
            else {}
        ),
    )
    if byte_evidence is None:
        return None
    artifact_evidence, candidates_payload, review_payload = byte_evidence
    if (
        review_payload.get("resolution_mode") != "discovery_candidates"
        or review_payload.get("requested_target") != target
        or candidates_payload.get("requested_target") != target
        or review_payload.get("selection_mode") != "multiple"
        or review_payload.get("selection_subject") != "source_record"
    ):
        return None
    reviewed_rows = review_payload.get("candidates")
    source_rows = candidates_payload.get("candidates")
    if not isinstance(reviewed_rows, list) or not isinstance(source_rows, list):
        return None
    reviewed_display_keys = [
        _candidate_display_key(row)
        for row in reviewed_rows
        if isinstance(row, Mapping)
    ]
    source_display_keys = [
        _candidate_display_key(row, fallback_target=target)
        for row in source_rows
        if isinstance(row, Mapping)
    ]
    source_display_key_set = {
        key for key in source_display_keys if key is not None
    }
    eligible_reviewed_keys = [
        _candidate_evidence_key(row)
        for row in reviewed_rows
        if isinstance(row, Mapping)
        and row.get("eligible") is True
        and not row.get("disqualification_reason")
    ]
    source_evidence_keys = [
        _candidate_evidence_key(row, fallback_target=target)
        for row in source_rows
        if isinstance(row, Mapping)
    ]
    source_evidence_key_set = {
        key for key in source_evidence_keys if key is not None
    }
    if (
        len(reviewed_display_keys) != len(reviewed_rows)
        or any(
            key is None or key not in source_display_key_set
            for key in reviewed_display_keys
        )
        or any(
            key is None or key not in source_evidence_key_set
            for key in eligible_reviewed_keys
        )
        or not any(
            isinstance(row, Mapping)
            and row.get("eligible") is True
            and not row.get("disqualification_reason")
            for row in reviewed_rows
        )
    ):
        return None
    normalized_rows: list[dict[str, Any]] = []
    for raw_row in reviewed_rows:
        if not isinstance(raw_row, Mapping):
            return None
        row = copy.deepcopy(dict(raw_row))
        expected_row_id = (
            _candidate_row_id(row)
            if row.get("eligible") is True
            and not row.get("disqualification_reason")
            else _candidate_display_row_id(row, fallback_target=target)
        )
        existing_row_id = str(row.get("candidate_row_id") or "").strip()
        if existing_row_id and not (
            row.get("eligible") is True and not row.get("disqualification_reason")
        ):
            # Legacy/resolver display rows may already use a sequence-derived
            # ID even though the row is now excluded. Preserve that immutable
            # display identity; only selectable rows require the canonical ID.
            expected_row_id = existing_row_id
        if expected_row_id is None:
            return None
        if existing_row_id and existing_row_id != expected_row_id:
            return None
        row["candidate_row_id"] = expected_row_id
        normalized_rows.append(row)
    record: dict[str, Any] = {
        "schema_version": CANDIDATE_DISCOVERY_RECORD_SCHEMA,
        "source_todo_id": todo_id,
        "workflow_run_id": workflow_run_id,
        "workflow_instance_id": workflow_instance_id,
        "requested_target": target,
        "interaction_contract": copy.deepcopy(dict(interaction_contract)),
        "candidate_set_artifacts": copy.deepcopy(binding),
        "artifact_byte_evidence": artifact_evidence,
        "provider_statuses": copy.deepcopy(
            list(candidates_payload.get("provider_statuses") or [])
        ),
        "candidates": normalized_rows,
    }
    record["record_sha256"] = _canonical_sha256(record)
    return record


def build_sequence_candidate_cohort_artifacts(
    *,
    discovery_records: Any,
    workflow_run_id: str,
    workflow_instance_id: str,
    candidates_path: str,
    review_path: str,
) -> dict[str, Any] | None:
    """Build one canonical global card from validated discovery records."""

    if (
        not isinstance(discovery_records, list)
        or not discovery_records
        or not workflow_run_id
        or not workflow_instance_id
    ):
        return None
    normalized_candidates_path = _artifact_path(candidates_path)
    normalized_review_path = _artifact_path(review_path)
    if (
        normalized_candidates_path is None
        or normalized_review_path is None
        or normalized_candidates_path == normalized_review_path
    ):
        return None
    targets: list[str] = []
    source_todo_ids: set[str] = set()
    candidate_row_ids: set[str] = set()
    rows: list[dict[str, Any]] = []
    provider_statuses: list[dict[str, Any]] = []
    source_discoveries: list[dict[str, Any]] = []
    interaction_contract: dict[str, Any] | None = None
    for raw_record in discovery_records:
        if not isinstance(raw_record, Mapping):
            return None
        record = copy.deepcopy(dict(raw_record))
        record_sha256 = record.pop("record_sha256", None)
        if (
            record_sha256 != _canonical_sha256(record)
            or record.get("schema_version") != CANDIDATE_DISCOVERY_RECORD_SCHEMA
            or record.get("workflow_run_id") != workflow_run_id
        ):
            return None
        source_todo_id = str(record.get("source_todo_id") or "").strip()
        target = str(record.get("requested_target") or "").strip()
        binding = record.get("interaction_contract")
        candidates = record.get("candidates")
        if (
            not source_todo_id
            or source_todo_id in source_todo_ids
            or not target
            or target in targets
            or not sequence_candidate_set_interaction_binding_matches(binding)
            or not isinstance(candidates, list)
            or not candidates
        ):
            return None
        if interaction_contract is None:
            interaction_contract = copy.deepcopy(dict(binding))
        elif interaction_contract != dict(binding):
            return None
        source_todo_ids.add(source_todo_id)
        targets.append(target)
        for raw_row in candidates:
            if not isinstance(raw_row, Mapping):
                return None
            row = copy.deepcopy(dict(raw_row))
            candidate_id = str(row.get("candidate_id") or "").strip()
            display_key = _candidate_display_key(row, fallback_target=target)
            evidence_key = _candidate_evidence_key(row)
            candidate_row_id = str(row.get("candidate_row_id") or "").strip()
            if row.get("eligible") is True and not row.get("disqualification_reason"):
                expected_row_id = _candidate_row_id(row)
                if evidence_key is None or expected_row_id is None:
                    return None
            else:
                expected_row_id = _candidate_display_row_id(
                    row, fallback_target=target
                )
            if expected_row_id is None:
                return None
            if (
                candidate_row_id
                and row.get("eligible") is True
                and not row.get("disqualification_reason")
                and candidate_row_id != expected_row_id
            ):
                return None
            candidate_row_id = candidate_row_id or expected_row_id
            if (
                display_key is None
                or display_key[1] != target
                or not candidate_id
                or not candidate_row_id
                or candidate_row_id in candidate_row_ids
            ):
                return None
            candidate_row_ids.add(candidate_row_id)
            row["resolver_candidate_id"] = candidate_id
            row["candidate_row_id"] = candidate_row_id
            if row.get("eligible") is True and not _row_is_sequence_bearing_dna(row):
                row["eligible"] = False
                row["disqualification_reason"] = (
                    "public_candidate_not_sequence_bearing_dna_or_cds"
                )
            rows.append(row)
        for raw_status in record.get("provider_statuses") or []:
            if not isinstance(raw_status, Mapping):
                return None
            provider_statuses.append(
                {
                    "requested_target": target,
                    **copy.deepcopy(dict(raw_status)),
                }
            )
        source_discoveries.append(
            {
                "source_todo_id": source_todo_id,
                "workflow_instance_id": record.get("workflow_instance_id"),
                "requested_target": target,
                "record_sha256": record_sha256,
                "artifact_byte_evidence": copy.deepcopy(
                    record.get("artifact_byte_evidence")
                ),
            }
        )
    if interaction_contract is None or not rows:
        return None
    candidates_payload = {
        "schema_version": "sequence_candidates.v1",
        "requested_targets": targets,
        "workflow_run_id": workflow_run_id,
        "source_discoveries": source_discoveries,
        "provider_statuses": provider_statuses,
        "candidates": rows,
    }
    candidates_bytes = (
        json.dumps(candidates_payload, ensure_ascii=False, indent=2) + "\n"
    ).encode("utf-8")
    review_payload = {
        "decision": "requires_review",
        "review_type": CANDIDATE_SET_REVIEW_TYPE,
        "resolution_mode": "discovery_candidates",
        "requested_targets": targets,
        "selection_mode": "multiple",
        "selection_subject": "source_record",
        "eligible_count": sum(
            1
            for row in rows
            if row.get("eligible") is True
            and not row.get("disqualification_reason")
        ),
        "candidates": rows,
        "provider_statuses": provider_statuses,
        "source_discoveries": source_discoveries,
        "artifacts": {"candidates": normalized_candidates_path},
        "review_contract_required": True,
        "review_contract_id": interaction_contract["contract_id"],
        "review_contract": interaction_contract,
        "interaction_contract": interaction_contract,
    }
    if review_payload["eligible_count"] < 1:
        return None
    if any(
        not any(
            row.get("requested_target") == target
            and row.get("eligible") is True
            and not row.get("disqualification_reason")
            for row in rows
        )
        for target in targets
    ):
        return None
    review_bytes = (
        json.dumps(review_payload, ensure_ascii=False, indent=2) + "\n"
    ).encode("utf-8")
    producer_result = {
        "status": "requires_review",
        "review": review_payload,
        "output_files": {
            "candidates": normalized_candidates_path,
            "review_payload": normalized_review_path,
        },
        "output_artifacts": [
            {
                "role": "sequence_candidates",
                "path": normalized_candidates_path,
                "sha256": "sha256:"
                + hashlib.sha256(candidates_bytes).hexdigest(),
            },
            {
                "role": "sequence_candidate_review_payload",
                "path": normalized_review_path,
                "sha256": "sha256:" + hashlib.sha256(review_bytes).hexdigest(),
            },
        ],
    }
    artifact_binding = sequence_candidate_set_artifact_binding(
        producer_result,
        workflow_run_id=workflow_run_id,
        workflow_instance_id=workflow_instance_id,
    )
    if artifact_binding is None:
        return None
    review_data = {
        **copy.deepcopy(review_payload),
        "workflow_run_id": workflow_run_id,
        "workflow_instance_id": workflow_instance_id,
        "candidate_set_artifacts": artifact_binding,
    }
    return {
        "schema_version": CANDIDATE_COHORT_ARTIFACT_SCHEMA,
        "workflow_run_id": workflow_run_id,
        "workflow_instance_id": workflow_instance_id,
        "requested_targets": targets,
        "producer_result": producer_result,
        "review_input": {
            "review_type": CANDIDATE_SET_REVIEW_TYPE,
            "data": review_data,
        },
        "artifact_bytes": {
            normalized_candidates_path: candidates_bytes,
            normalized_review_path: review_bytes,
        },
        "candidate_set_artifacts": artifact_binding,
    }


def _validated_artifact_binding(
    data: Mapping[str, Any],
    *,
    workflow_run_id: str,
    workflow_instance_id: str,
) -> dict[str, Any] | None:
    binding = data.get("candidate_set_artifacts")
    if not isinstance(binding, Mapping) or binding.get("schema_version") != (
        CANDIDATE_SET_ARTIFACT_BINDING_SCHEMA
    ):
        return None
    if (
        binding.get("workflow_run_id") != workflow_run_id
        or binding.get("workflow_instance_id") != workflow_instance_id
    ):
        return None
    result: dict[str, Any] = {
        "schema_version": CANDIDATE_SET_ARTIFACT_BINDING_SCHEMA,
        "workflow_run_id": workflow_run_id,
        "workflow_instance_id": workflow_instance_id,
    }
    seen_paths: set[str] = set()
    for key, role in _ARTIFACT_ROLES.items():
        raw = binding.get(key)
        if not isinstance(raw, Mapping):
            return None
        path = _artifact_path(raw.get("path"))
        digest = _strict_sha256(raw.get("sha256"))
        if (
            raw.get("role") != role
            or path is None
            or digest is None
            or path in seen_paths
        ):
            return None
        seen_paths.add(path)
        result[key] = {"role": role, "path": path, "sha256": digest}
    return result


def _artifact_raw_bytes(
    artifact_bytes: Any,
    path: str,
) -> bytes | None:
    if not isinstance(artifact_bytes, Mapping):
        return None
    matches: list[bytes] = []
    expected_aliases = _artifact_aliases(path)
    for raw_path, raw in artifact_bytes.items():
        normalized_path = _artifact_path(raw_path)
        if (
            normalized_path is not None
            and isinstance(raw, bytes)
            and expected_aliases & _artifact_aliases(normalized_path)
        ):
            matches.append(raw)
    if not matches or any(raw != matches[0] for raw in matches[1:]):
        return None
    return matches[0]


def _review_artifacts_match_runtime_projection(
    persisted: Any,
    runtime: Any,
) -> bool:
    """Compare resolver review artifact paths after workspace normalization.

    A resolver may be invoked with a workspace-relative output argument while
    the sandbox materializes that same path as ``/home/user/bucket/<name>`` in
    the JSON file.  The stdout projection remains relative.  These are two
    spellings of one sandbox object, not competing provenance.  Limit the
    equivalence to the only discovery review artifact and retain the later
    byte/digest binding as the authority check.
    """

    if not isinstance(persisted, Mapping) or not isinstance(runtime, Mapping):
        return False
    if set(persisted) != {"candidates"} or set(runtime) != {"candidates"}:
        return False
    persisted_path = _artifact_path(persisted.get("candidates"))
    runtime_path = _artifact_path(runtime.get("candidates"))
    return bool(
        persisted_path
        and runtime_path
        and (_artifact_aliases(persisted_path) & _artifact_aliases(runtime_path))
    )


def _review_projection_matches_runtime_bytes(
    persisted: Any,
    runtime: Any,
    *,
    field_name: str = "",
) -> bool:
    """Compare a review projection without mistaking sandbox path aliases.

    The resolver writes nested provenance into the immutable review artifact.
    Its stdout, however, can retain the relative spelling of the same
    ``/home/user/bucket`` file.  The top-level ``artifacts`` object already
    has a constrained alias check; provenance includes the same kind of
    ``path`` field one level deeper.  Treat only those path fields as aliases.
    Every other scalar, key, list position, and object shape remains exact.
    """

    if isinstance(persisted, Mapping) and isinstance(runtime, Mapping):
        if set(persisted) != set(runtime):
            return False
        return all(
            _review_projection_matches_runtime_bytes(
                persisted[key],
                runtime[key],
                field_name=str(key),
            )
            for key in persisted
        )
    if isinstance(persisted, list) and isinstance(runtime, list):
        return len(persisted) == len(runtime) and all(
            _review_projection_matches_runtime_bytes(
                persisted_item,
                runtime_item,
                field_name=field_name,
            )
            for persisted_item, runtime_item in zip(persisted, runtime)
        )
    if field_name == "path" and isinstance(persisted, str) and isinstance(
        runtime, str
    ):
        persisted_path = _artifact_path(persisted)
        runtime_path = _artifact_path(runtime)
        return bool(
            persisted_path
            and runtime_path
            and (_artifact_aliases(persisted_path) & _artifact_aliases(runtime_path))
        )
    return persisted == runtime


def _candidate_accession(row: Mapping[str, Any]) -> str:
    return str(
        row.get("accession")
        or row.get("source_accession")
        or row.get("id")
        or ""
    ).strip()


def _candidate_evidence_key(
    row: Mapping[str, Any],
    *,
    fallback_target: str = "",
) -> tuple[str, str, str, str] | None:
    candidate_id = str(row.get("candidate_id") or "").strip()
    requested_target = str(
        row.get("requested_target") or fallback_target or ""
    ).strip()
    accession = _candidate_accession(row)
    sequence_sha256 = _hex_sha256(row.get("sequence_sha256"))
    if not candidate_id or not requested_target or not accession or not sequence_sha256:
        return None
    return candidate_id, requested_target, accession, sequence_sha256


def _candidate_display_key(
    row: Mapping[str, Any],
    *,
    fallback_target: str = "",
) -> tuple[str, str, str] | None:
    """Return a source binding for a displayed candidate row.

    A discovery card keeps excluded provider records to make their exclusion
    auditable.  Those records can lack fetched sequence bytes and thus a
    sequence SHA-256; they remain source-bound but are never selectable.
    """

    candidate_id = str(row.get("candidate_id") or "").strip()
    requested_target = str(
        row.get("requested_target") or fallback_target or ""
    ).strip()
    accession = _candidate_accession(row)
    if not candidate_id or not requested_target or not accession:
        return None
    return candidate_id, requested_target, accession


def _candidate_display_row_id(
    row: Mapping[str, Any],
    *,
    fallback_target: str = "",
) -> str | None:
    """Mint a stable non-selectable row ID when sequence bytes are absent."""

    key = _candidate_display_key(row, fallback_target=fallback_target)
    if key is None:
        return None
    candidate_id, requested_target, accession = key
    digest = hashlib.sha256(
        _canonical_bytes(
            {
                "resolver_candidate_id": candidate_id,
                "requested_target": requested_target,
                "accession": accession,
                "sequence_sha256": None,
            }
        )
    ).hexdigest()
    return f"sequence-candidate-row:{digest}"


def _candidate_row_id(row: Mapping[str, Any], *, fallback_target: str = "") -> str | None:
    """Return a target-scoped UI row identity for one immutable evidence row."""

    key = _candidate_evidence_key(row, fallback_target=fallback_target)
    if key is None:
        return None
    candidate_id, requested_target, accession, sequence_sha256 = key
    digest = hashlib.sha256(
        _canonical_bytes(
            {
                "resolver_candidate_id": candidate_id,
                "requested_target": requested_target,
                "accession": accession,
                "sequence_sha256": sequence_sha256,
            }
        )
    ).hexdigest()
    return f"sequence-candidate-row:{digest}"


def _row_is_sequence_bearing_dna(row: Mapping[str, Any]) -> bool:
    """Independently enforce the public DNA/CDS eligibility boundary."""

    if row.get("evidence_role") != "sequence_bearing":
        return False
    if row.get("has_sequence") is False:
        return False
    type_values = {
        str(row.get(field) or "").strip().lower()
        for field in (
            "source_sequence_type",
            "resolved_sequence_type",
            "sequence_kind",
            "feature_role",
        )
    }
    if any("protein" in value for value in type_values if value):
        return False
    return any(
        value in {"dna", "nucleotide", "cds"} or "cds" in value
        for value in type_values
        if value
    )


def _candidate_workflow_instance_id(
    *,
    parent_workflow_instance_id: str,
    workflow_run_id: str,
    candidate_id: str,
    requested_target: str,
    accession: str,
    sequence_sha256: str,
) -> str:
    digest = hashlib.sha256(
        _canonical_bytes(
            {
                "workflow_run_id": workflow_run_id,
                "candidate_id": candidate_id,
                "requested_target": requested_target,
                "accession": accession,
                "sequence_sha256": sequence_sha256,
            }
        )
    ).hexdigest()
    return f"{parent_workflow_instance_id}:sequence:{digest[:20]}"


def _artifact_byte_evidence(
    *,
    data: Mapping[str, Any],
    artifact_binding: Mapping[str, Any],
    artifact_bytes: Any,
    interaction_contract: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None:
    candidates_ref = artifact_binding["candidates"]
    review_ref = artifact_binding["review_payload"]
    candidates_raw = _artifact_raw_bytes(artifact_bytes, candidates_ref["path"])
    review_raw = _artifact_raw_bytes(artifact_bytes, review_ref["path"])
    if candidates_raw is None or review_raw is None or candidates_raw == review_raw:
        return None
    candidates_sha = "sha256:" + hashlib.sha256(candidates_raw).hexdigest()
    review_sha = "sha256:" + hashlib.sha256(review_raw).hexdigest()
    if (
        candidates_sha != candidates_ref["sha256"]
        or review_sha != review_ref["sha256"]
    ):
        return None
    candidates_payload = _loaded_object(candidates_raw)
    review_payload = _loaded_object(review_raw)
    if (
        candidates_payload is None
        or candidates_payload.get("schema_version") != "sequence_candidates.v1"
        or review_payload is None
        or review_payload.get("decision") != "requires_review"
        or review_payload.get("review_type") != CANDIDATE_SET_REVIEW_TYPE
        or review_payload.get("interaction_contract") != dict(interaction_contract)
        or review_payload.get("review_contract") != dict(interaction_contract)
        or not isinstance(review_payload.get("candidates"), list)
        or review_payload.get("candidates") != data.get("candidates")
        or not _review_artifacts_match_runtime_projection(
            review_payload.get("artifacts"), data.get("artifacts")
        )
    ):
        return None
    for key, value in review_payload.items():
        # The sandbox may normalize a relative output argument to its absolute
        # workspace path in the persisted JSON while stdout retains the input
        # spelling.  Accept that alias only for explicit ``path`` fields; all
        # provenance content and every other review value must still match the
        # immutable artifact byte-for-byte semantically.
        if key == "artifacts":
            continue
        if key not in data or not _review_projection_matches_runtime_bytes(
            value,
            data.get(key),
            field_name=str(key),
        ):
            return None
    declared_candidates_path = _artifact_path(
        (review_payload.get("artifacts") or {}).get("candidates")
        if isinstance(review_payload.get("artifacts"), Mapping)
        else None
    )
    if (
        declared_candidates_path is None
        or not (
            _artifact_aliases(declared_candidates_path)
            & _artifact_aliases(candidates_ref["path"])
        )
    ):
        return None
    evidence = {
        "candidates_artifact": {
            **copy.deepcopy(dict(candidates_ref)),
            "size_bytes": len(candidates_raw),
        },
        "review_artifact": {
            **copy.deepcopy(dict(review_ref)),
            "size_bytes": len(review_raw),
        },
    }
    return evidence, candidates_payload, review_payload


def build_sequence_candidate_set_receipt(
    *,
    todo: Any,
    review_input: Any,
    review_response: Any,
    validated_selection: Any,
    review_tool_call_id: str,
    artifact_bytes: Any,
) -> dict[str, Any] | None:
    """Mint one same-Run, byte-bound receipt for a typed candidate-set choice."""

    if not isinstance(todo, Mapping) or not isinstance(validated_selection, Mapping):
        return None
    todo_id = str(todo.get("id") or "").strip()
    workflow_run_id = _consistent_text(todo, "workflow_run_id")
    workflow_instance_id = _consistent_text(todo, "workflow_instance_id")
    targets = _todo_targets(todo)
    data = _review_data(review_input)
    payload = validated_selection.get("payload")
    interaction_contract = validated_selection.get("interaction_contract")
    if (
        not todo_id
        or workflow_run_id is None
        or workflow_instance_id is None
        or not targets
        or data is None
        or data.get("workflow_run_id") != workflow_run_id
        or data.get("workflow_instance_id") != workflow_instance_id
        or not isinstance(payload, Mapping)
        or payload.get("decision") != CANDIDATE_SET_DECISION
        or payload.get("review_type") != CANDIDATE_SET_REVIEW_TYPE
        or not sequence_candidate_set_interaction_binding_matches(
            interaction_contract
        )
    ):
        return None
    try:
        trusted_validation = validate_skill_selection_response(
            interaction_contract,
            data,
            payload,
        )
    except SkillInteractionContractError:
        return None
    if (
        trusted_validation.get("payload") != dict(payload)
        or trusted_validation.get("selected_rows")
        != validated_selection.get("selected_rows")
        or trusted_validation.get("interaction_contract")
        != dict(interaction_contract)
    ):
        return None
    artifact_binding = _validated_artifact_binding(
        data,
        workflow_run_id=workflow_run_id,
        workflow_instance_id=workflow_instance_id,
    )
    if artifact_binding is None:
        return None
    byte_evidence = _artifact_byte_evidence(
        data=data,
        artifact_binding=artifact_binding,
        artifact_bytes=artifact_bytes,
        interaction_contract=interaction_contract,
    )
    if byte_evidence is None:
        return None
    artifact_evidence, candidates_payload, _review_payload = byte_evidence
    allowed_targets = set(targets)
    reviewed_rows = data.get("candidates")
    source_rows = candidates_payload.get("candidates")
    if not isinstance(reviewed_rows, list) or not isinstance(source_rows, list):
        return None
    # The review card intentionally includes excluded provider records for
    # auditability.  Such rows may not have fetched sequence bytes (and thus
    # no sequence_sha256), so they cannot satisfy the sequence-bearing
    # evidence key.  Bind every displayed row by its stable source identity;
    # require the stronger byte-bearing key only for eligible rows.  Selected
    # rows remain subject to the strict checks below.
    reviewed_display_keys = [
        _candidate_display_key(row)
        for row in reviewed_rows
        if isinstance(row, Mapping)
    ]
    if (
        len(reviewed_display_keys) != len(reviewed_rows)
        or any(key is None for key in reviewed_display_keys)
        or any(
            key[1] not in allowed_targets
            for key in reviewed_display_keys
            if key
        )
    ):
        return None
    source_fallback_target = str(
        candidates_payload.get("requested_target") or ""
    ).strip()
    source_keys = [
        _candidate_evidence_key(row, fallback_target=source_fallback_target)
        for row in source_rows
        if isinstance(row, Mapping)
    ]
    source_key_set = {key for key in source_keys if key is not None}
    source_display_keys = [
        _candidate_display_key(row, fallback_target=source_fallback_target)
        for row in source_rows
        if isinstance(row, Mapping)
    ]
    source_display_set = {key for key in source_display_keys if key is not None}
    if (
        len(source_display_keys) != len(source_rows)
        or any(key is None for key in source_display_keys)
        or any(key not in source_display_set for key in reviewed_display_keys)
    ):
        return None
    for raw_row, display_key in zip(reviewed_rows, reviewed_display_keys):
        if not isinstance(raw_row, Mapping) or display_key is None:
            return None
        if raw_row.get("eligible") is True:
            evidence_key = _candidate_evidence_key(raw_row)
            if evidence_key is None or evidence_key not in source_key_set:
                return None
    selected_rows = trusted_validation.get("selected_rows")
    if not isinstance(selected_rows, list) or not selected_rows:
        return None
    selected_target_identity_set: list[dict[str, str]] = []
    for raw_row in selected_rows:
        if not isinstance(raw_row, Mapping):
            return None
        key = _candidate_evidence_key(raw_row)
        candidate_row_id = str(raw_row.get("candidate_row_id") or "").strip()
        if (
            key is None
            or key not in source_key_set
            or candidate_row_id != _candidate_row_id(raw_row)
            or not _row_is_sequence_bearing_dna(raw_row)
        ):
            return None
        candidate_id, requested_target, accession, sequence_sha256 = key
        selected_target_identity_set.append(
            {
                "candidate_row_id": candidate_row_id,
                "candidate_id": candidate_id,
                "workflow_run_id": workflow_run_id,
                "workflow_instance_id": _candidate_workflow_instance_id(
                    parent_workflow_instance_id=workflow_instance_id,
                    workflow_run_id=workflow_run_id,
                    candidate_id=candidate_id,
                    requested_target=requested_target,
                    accession=accession,
                    sequence_sha256=sequence_sha256,
                ),
                "requested_target": requested_target,
                "accession": accession,
                "sequence_sha256": "sha256:" + sequence_sha256,
            }
        )
    identity_keys = [
        (
            item["candidate_row_id"],
            item["candidate_id"],
            item["requested_target"],
            item["accession"],
            item["sequence_sha256"],
        )
        for item in selected_target_identity_set
    ]
    workflow_ids = [
        item["workflow_instance_id"] for item in selected_target_identity_set
    ]
    if len(identity_keys) != len(set(identity_keys)) or len(workflow_ids) != len(
        set(workflow_ids)
    ):
        return None
    if {item["requested_target"] for item in selected_target_identity_set} != set(
        targets
    ):
        return None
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
    validated_payload = copy.deepcopy(dict(payload))
    validated_payload_sha256 = _canonical_sha256(validated_payload)
    interaction_file_sha256 = str(interaction_contract["sha256"])
    digest_artifact_evidence = _canonical_artifact_evidence_for_digest(
        artifact_evidence
    )
    if digest_artifact_evidence is None:
        return None
    idempotency_key = _canonical_sha256(
        {
            "workflow_run_id": workflow_run_id,
            "workflow_instance_id": workflow_instance_id,
            "validated_payload_sha256": validated_payload_sha256,
            "interaction_contract_file_sha256": interaction_file_sha256,
            "artifact_byte_evidence": digest_artifact_evidence,
        }
    )
    receipt: dict[str, Any] = {
        "schema_version": CANDIDATE_SET_RECEIPT_SCHEMA,
        "status": "selection_recorded",
        "decision": CANDIDATE_SET_DECISION,
        "review_type": CANDIDATE_SET_REVIEW_TYPE,
        "source_todo_id": todo_id,
        "workflow_run_id": workflow_run_id,
        "parent_workflow_instance_id": workflow_instance_id,
        "validated_selection": validated_payload,
        "validated_payload_sha256": validated_payload_sha256,
        "typed_review_response": copy.deepcopy(review_response),
        "interaction_contract": copy.deepcopy(dict(interaction_contract)),
        "interaction_contract_file_sha256": interaction_file_sha256,
        "selected_target_identity_set": selected_target_identity_set,
        "selected_target_groups": selected_groups,
        "artifact_byte_evidence": artifact_evidence,
        "review_tool_call_id": str(review_tool_call_id or "").strip(),
        "selection_idempotency_key": idempotency_key,
    }
    digest_payload = _receipt_digest_payload(receipt)
    if digest_payload is None:
        return None
    receipt["receipt_sha256"] = _canonical_sha256(digest_payload)
    return receipt


def valid_persisted_sequence_candidate_set_receipt(
    todo: Any,
    receipt: Any = None,
) -> dict[str, Any] | None:
    """Validate persisted authority without reconstructing a user submission."""

    if not isinstance(todo, Mapping):
        return None
    context = _context(todo)
    if receipt is None:
        receipt = context.get("sequence_candidate_set_receipt")
        if receipt is None:
            receipt = context.get("selection_receipt")
    if not isinstance(receipt, Mapping):
        return None
    value = copy.deepcopy(dict(receipt))
    workflow_run_id = _consistent_text(todo, "workflow_run_id")
    workflow_instance_id = _consistent_text(todo, "workflow_instance_id")
    targets = set(_todo_targets(todo))
    interaction_contract = value.get("interaction_contract")
    selected = value.get("selected_target_identity_set")
    groups = value.get("selected_target_groups")
    artifact_evidence = value.get("artifact_byte_evidence")
    validated_payload = value.get("validated_selection")
    if (
        value.get("schema_version") != CANDIDATE_SET_RECEIPT_SCHEMA
        or value.get("status") != "selection_recorded"
        or value.get("decision") != CANDIDATE_SET_DECISION
        or value.get("review_type") != CANDIDATE_SET_REVIEW_TYPE
        or value.get("source_todo_id") != str(todo.get("id") or "").strip()
        or not workflow_run_id
        or value.get("workflow_run_id") != workflow_run_id
        or not workflow_instance_id
        or value.get("parent_workflow_instance_id") != workflow_instance_id
        or not targets
        or not isinstance(validated_payload, Mapping)
        or _canonical_sha256(validated_payload)
        != value.get("validated_payload_sha256")
        or not sequence_candidate_set_interaction_binding_matches(
            interaction_contract
        )
        or value.get("interaction_contract_file_sha256")
        != interaction_contract.get("sha256")
        or not isinstance(selected, list)
        or not selected
        or not isinstance(groups, list)
        or not isinstance(artifact_evidence, Mapping)
    ):
        return None
    artifact_binding = _validated_artifact_binding(
        {
            "candidate_set_artifacts": {
                "schema_version": CANDIDATE_SET_ARTIFACT_BINDING_SCHEMA,
                "workflow_run_id": workflow_run_id,
                "workflow_instance_id": workflow_instance_id,
                "candidates": artifact_evidence.get("candidates_artifact"),
                "review_payload": artifact_evidence.get("review_artifact"),
            }
        },
        workflow_run_id=workflow_run_id,
        workflow_instance_id=workflow_instance_id,
    )
    if artifact_binding is None:
        return None
    expected_context_binding = context.get("candidate_set_artifacts")
    if isinstance(expected_context_binding, Mapping):
        normalized_context_binding = _validated_artifact_binding(
            {"candidate_set_artifacts": expected_context_binding},
            workflow_run_id=workflow_run_id,
            workflow_instance_id=workflow_instance_id,
        )
        if normalized_context_binding != artifact_binding:
            return None
    normalized_selected: list[dict[str, str]] = []
    for item in selected:
        if not isinstance(item, Mapping):
            return None
        candidate_row_id = str(item.get("candidate_row_id") or "").strip()
        candidate_id = str(item.get("candidate_id") or "").strip()
        requested_target = str(item.get("requested_target") or "").strip()
        accession = str(item.get("accession") or "").strip()
        sequence_sha256 = _strict_sha256(item.get("sequence_sha256"))
        if (
            not candidate_row_id
            or not candidate_id
            or requested_target not in targets
            or not accession
            or sequence_sha256 is None
            or item.get("workflow_run_id") != workflow_run_id
        ):
            return None
        expected_instance = _candidate_workflow_instance_id(
            parent_workflow_instance_id=workflow_instance_id,
            workflow_run_id=workflow_run_id,
            candidate_id=candidate_id,
            requested_target=requested_target,
            accession=accession,
            sequence_sha256=sequence_sha256.removeprefix("sha256:"),
        )
        normalized = {
            "candidate_row_id": candidate_row_id,
            "candidate_id": candidate_id,
            "workflow_run_id": workflow_run_id,
            "workflow_instance_id": expected_instance,
            "requested_target": requested_target,
            "accession": accession,
            "sequence_sha256": sequence_sha256,
        }
        if dict(item) != normalized:
            return None
        normalized_selected.append(normalized)
    if len(
        {
            (
                item["candidate_row_id"],
                item["candidate_id"],
                item["requested_target"],
                item["accession"],
                item["sequence_sha256"],
            )
            for item in normalized_selected
        }
    ) != len(normalized_selected):
        return None
    if {item["requested_target"] for item in normalized_selected} != targets:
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
    if groups != expected_groups:
        return None
    digest_artifact_evidence = _canonical_artifact_evidence_for_digest(
        artifact_evidence
    )
    if digest_artifact_evidence is None:
        return None
    expected_idempotency_key = _canonical_sha256(
        {
            "workflow_run_id": workflow_run_id,
            "workflow_instance_id": workflow_instance_id,
            "validated_payload_sha256": value["validated_payload_sha256"],
            "interaction_contract_file_sha256": value[
                "interaction_contract_file_sha256"
            ],
            "artifact_byte_evidence": digest_artifact_evidence,
        }
    )
    if value.get("selection_idempotency_key") != expected_idempotency_key:
        return None
    receipt_sha256 = value.pop("receipt_sha256", None)
    digest_payload = _receipt_digest_payload(value)
    if digest_payload is None or receipt_sha256 != _canonical_sha256(digest_payload):
        return None
    value["receipt_sha256"] = receipt_sha256
    return value


__all__ = [
    "CANDIDATE_SET_ARTIFACT_BINDING_SCHEMA",
    "CANDIDATE_COHORT_ARTIFACT_SCHEMA",
    "CANDIDATE_DISCOVERY_RECORD_SCHEMA",
    "CANDIDATE_SET_DECISION",
    "CANDIDATE_SET_INTERACTION_ID",
    "CANDIDATE_SET_RECEIPT_SCHEMA",
    "build_sequence_candidate_cohort_artifacts",
    "build_sequence_candidate_set_receipt",
    "sequence_candidate_set_artifact_binding",
    "sequence_candidate_set_interaction_binding_matches",
    "validated_sequence_candidate_discovery",
    "valid_persisted_sequence_candidate_set_receipt",
]
