#!/usr/bin/env python3
"""Build one deterministic, hash-bound final vector/frame review payload.

This script is the only machine producer for the final
``vector_frame_review`` input.  It consumes the five successful machine JSON
artifacts plus the physical PCA-target FASTA, validates their cross-artifact
identity bindings, and emits the exact ``request_expert_review`` arguments.
The vector authority must be exactly one autonomous recommendation or one
explicit-upload source decision.  It never selects a vector, invents bases, or
repairs an inconsistent artifact.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Mapping


SCHEMA_VERSION = "vector_frame_review_payload.v1"
SOURCE_DECISION_SCHEMA_VERSION = "vector_source_decision.v1"
JUNCTION_DECISION_SCHEMA_VERSION = "vector_junction_decision.v1"
READY_RECOMMENDATION_SELECTION_MODES = {
    "auto_selected_unique_automation_ready",
    "explicit_catalog_selection",
    "explicit_requested_vector",
}
COMMON_JSON_INPUTS = (
    ("resolved_vector", "resolved_vector.v1"),
    ("vector_junction_proposal", "vector_junction_proposal.v1"),
    ("insert_frame_validation", "insert_frame_validation.v2"),
    ("vector_assembly_design", "vector_assembly_design.v4"),
)
_REVIEW_CONTRACT_PATH = (
    Path(__file__).resolve().parent.parent
    / "contracts"
    / "vector_interactions.v1.json"
)
_REVIEW_CONTRACT_RELATIVE_PATH = (
    "skills/vector-assembly-design/contracts/vector_interactions.v1.json"
)
_REVIEW_CONTRACT_ID = "vector-assembly-design.interactions.v1"


class ReviewPayloadError(ValueError):
    """Raised when an input chain cannot be represented as an approvable card."""


def _review_contract() -> tuple[dict[str, Any], dict[str, str]]:
    content = _REVIEW_CONTRACT_PATH.read_bytes()
    try:
        payload = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReviewPayloadError("vector_review_contract_invalid") from exc
    interaction = (
        (payload.get("interactions") or {}).get("final_design_approval")
        if isinstance(payload, dict)
        else None
    )
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != "skill_interaction_contract.v1"
        or payload.get("contract_id") != _REVIEW_CONTRACT_ID
        or payload.get("owner_skill") != "vector-assembly-design"
        or not isinstance(interaction, dict)
        or interaction.get("kind") != "review"
        or interaction.get("review_type") != "vector_frame_review"
        or not str(interaction.get("summary") or "").strip()
        or not str(interaction.get("reasoning") or "").strip()
        or not isinstance(interaction.get("actions"), list)
        or not interaction["actions"]
    ):
        raise ReviewPayloadError("vector_review_contract_invalid")
    binding = {
        "schema_version": "skill_interaction_binding.v1",
        "contract_id": _REVIEW_CONTRACT_ID,
        "interaction_id": "final_design_approval",
        "owner_skill": "vector-assembly-design",
        "path": _REVIEW_CONTRACT_RELATIVE_PATH,
        "sha256": "sha256:" + hashlib.sha256(content).hexdigest(),
    }
    return copy.deepcopy(interaction), binding


def _canonical_json(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _sha256_bytes(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _sequence_sha256(sequence: str) -> str:
    return _sha256_bytes(sequence.encode("ascii"))


def _normalized_vector_name(value: Any) -> str:
    return " ".join(str(value or "").strip().casefold().split())


def _semantic_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    stable = copy.deepcopy(dict(payload))
    stable.pop("artifact", None)
    stable.pop("output_artifacts", None)
    return stable


def _payload_sha256(payload: Mapping[str, Any]) -> str:
    return _sha256_bytes(_canonical_json(_semantic_payload(payload)))


def _require_mapping(value: Any, code: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ReviewPayloadError(code)
    return value


def _require_equal(actual: Any, expected: Any, code: str) -> None:
    if actual != expected:
        raise ReviewPayloadError(code)


def _resolved_path(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise ReviewPayloadError(f"input_file_missing:{resolved}")
    return resolved


def _load_json(path: Path, role: str, schema_version: str) -> tuple[Path, dict[str, Any]]:
    resolved = _resolved_path(path)
    try:
        payload = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ReviewPayloadError(f"{role}_json_invalid:{exc}") from exc
    if not isinstance(payload, dict):
        raise ReviewPayloadError(f"{role}_root_invalid")
    _require_equal(
        payload.get("schema_version"),
        schema_version,
        f"{role}_schema_invalid",
    )
    return resolved, _semantic_payload(payload)


def _json_artifact(
    *, path: Path, role: str, schema_version: str, payload: Mapping[str, Any]
) -> dict[str, Any]:
    return {
        "role": role,
        "schema_version": schema_version,
        "path": str(path),
        "sha256": _sha256_file(path),
        "payload_sha256": _payload_sha256(payload),
    }


def _with_artifact(
    payload: Mapping[str, Any], artifact: Mapping[str, Any]
) -> dict[str, Any]:
    bound = _semantic_payload(payload)
    bound["artifact"] = dict(artifact)
    return bound


def _compact_candidate(candidate: Any) -> dict[str, Any]:
    candidate = _require_mapping(candidate, "vector_recommendation_candidate_invalid")
    return {
        key: copy.deepcopy(candidate.get(key))
        for key in (
            "candidate_id",
            "name",
            "aliases",
            "eligible",
            "exclusion_reasons",
            "score",
            "automation_ready",
            "auto_selection_eligible",
            "automation_blockers",
            "capabilities",
            "matched_requirements",
            "summary",
            "tradeoffs",
            "junction_profile_id",
            "sequence_resolution_handoff",
        )
        if key in candidate
    }


def _compact_recommendation(payload: Mapping[str, Any]) -> dict[str, Any]:
    result = {
        key: copy.deepcopy(payload.get(key))
        for key in (
            "schema_version",
            "status",
            "query",
            "catalog",
            "selection_mode",
            "selection_required",
            "auto_selection_eligible",
            "decision_owner",
            "automation_ready",
            "automation_blockers",
            "recommended_candidate_id",
            "recommendation_reason",
            "selected_candidate_id",
            "sequence_resolution_handoff",
        )
        if key in payload
    }
    result["selected_candidate"] = _compact_candidate(
        payload.get("selected_candidate")
    )
    result["candidates"] = [
        _compact_candidate(candidate)
        for candidate in payload.get("candidates") or []
        if isinstance(candidate, Mapping)
    ]
    return result


def _compact_source_decision(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Return the complete sequence-free explicit-source authority object."""

    return {
        key: copy.deepcopy(payload.get(key))
        for key in (
            "schema_version",
            "status",
            "source_route",
            "recommendation_used",
            "selection_required",
            "decision_owner",
            "query",
            "declared_artifact",
            "resolved_vector_binding",
            "selected_source",
            "label_binding",
        )
        if key in payload
    }


def _compact_resolved_vector(payload: Mapping[str, Any]) -> dict[str, Any]:
    selected = _require_mapping(
        payload.get("selected_record"), "resolved_vector_selected_record_missing"
    )
    provenance = _require_mapping(
        selected.get("provenance"), "resolved_vector_provenance_missing"
    )
    selected_summary = {
        key: copy.deepcopy(selected.get(key))
        for key in (
            "candidate_id",
            "id",
            "name",
            "accession",
            "length_bp",
            "topology",
            "source_format",
            "source_path",
            "source_file_sha256",
            "sequence_sha256",
            "canonical_circular_sha256",
            "full_record",
            "partial",
            "selection",
        )
        if key in selected
    }
    selected_summary["feature_count"] = len(
        [item for item in selected.get("feature_summary") or [] if isinstance(item, Mapping)]
    )
    selected_summary["provenance"] = {
        key: copy.deepcopy(provenance.get(key))
        for key in (
            "provider",
            "database",
            "provider_record_id",
            "provider_filename",
            "provider_file_sha256",
            "catalog_id",
            "catalog_version",
            "catalog_path",
            "catalog_record_id",
            "catalog_sha256",
            "junction_profile_id",
            "provider_binding_verified",
            "provider_binding_match_mode",
            "provider_binding_catalog_record_id",
            "provider_binding_catalog_path",
            "provider_binding_catalog_sha256",
            "provider_binding_expected_file_sha256",
            "provider_binding_expected_sequence_sha256",
            "provider_binding_expected_canonical_circular_sha256",
            "parser",
            "attribution",
        )
        if key in provenance
    }
    return {
        "schema_version": payload.get("schema_version"),
        "status": payload.get("status"),
        "resolution_state": payload.get("resolution_state"),
        "requested_vector": copy.deepcopy(payload.get("requested_vector")),
        "selected_record": selected_summary,
        "provider_attempts": [
            {
                key: copy.deepcopy(attempt.get(key))
                for key in (
                    "provider",
                    "database",
                    "request_kind",
                    "endpoint",
                    "status",
                    "response_sha256",
                    "record_count",
                )
                if key in attempt
            }
            for attempt in payload.get("provider_attempts") or []
            if isinstance(attempt, Mapping)
        ],
    }


def _compact_design(payload: Mapping[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(dict(payload))
    result.pop("expected_post_pcr_insert_seq", None)
    result.pop("junction_candidate", None)
    vector = result.get("vector")
    if isinstance(vector, dict):
        vector.pop("sequence", None)
        vector.pop("feature_summary", None)
        provenance = vector.get("provenance")
        if isinstance(provenance, dict):
            record_provenance = provenance.get("record_provenance")
            if isinstance(record_provenance, dict):
                provenance["record_provenance"] = {
                    key: copy.deepcopy(record_provenance.get(key))
                    for key in (
                        "provider",
                        "database",
                        "provider_record_id",
                        "provider_filename",
                        "provider_file_sha256",
                        "catalog_id",
                        "catalog_version",
                        "catalog_path",
                        "catalog_record_id",
                        "catalog_sha256",
                        "junction_profile_id",
                        "provider_binding_verified",
                        "provider_binding_match_mode",
                        "provider_binding_catalog_record_id",
                        "provider_binding_catalog_path",
                        "provider_binding_catalog_sha256",
                        "provider_binding_expected_file_sha256",
                        "provider_binding_expected_sequence_sha256",
                        "provider_binding_expected_canonical_circular_sha256",
                        "parser",
                        "attribution",
                    )
                    if key in record_provenance
                }
    target = result.get("assembly_target")
    if isinstance(target, dict):
        target.pop("sequence", None)
    insertion_region = result.get("insertion_region")
    if isinstance(insertion_region, dict):
        insertion_region.pop("removed_fragment", None)
    return result


def _compact_junction_candidate(
    design: Mapping[str, Any],
) -> dict[str, Any]:
    candidate = design.get("junction_candidate")
    candidate = copy.deepcopy(dict(candidate)) if isinstance(candidate, Mapping) else {}
    candidate.pop("expected_post_pcr_insert_seq", None)
    target = candidate.get("assembly_target")
    if isinstance(target, dict):
        target.pop("sequence", None)
    vector = candidate.get("vector")
    if isinstance(vector, dict):
        vector.pop("sequence", None)
        vector.pop("feature_summary", None)
    insertion_region = candidate.get("insertion_region")
    if isinstance(insertion_region, dict):
        insertion_region.pop("removed_fragment", None)
    return candidate


def _read_one_fasta(path: Path) -> tuple[str, str]:
    resolved = _resolved_path(path)
    records: list[tuple[str, list[str]]] = []
    header = ""
    chunks: list[str] = []
    for raw_line in resolved.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(">"):
            if header or chunks:
                records.append((header, chunks))
            header = line[1:].strip()
            chunks = []
        else:
            chunks.append(line)
    if header or chunks:
        records.append((header, chunks))
    if len(records) != 1 or not records[0][0]:
        raise ReviewPayloadError("pca_assembly_target_fasta_record_count_invalid")
    sequence = re.sub(r"\s+", "", "".join(records[0][1])).upper()
    invalid = sorted(set(sequence) - set("ACGT"))
    if not sequence or invalid:
        raise ReviewPayloadError("pca_assembly_target_fasta_sequence_invalid")
    return records[0][0], sequence


def _validate_source_decision_authority(
    *,
    decision: Mapping[str, Any],
    resolved: Mapping[str, Any],
    resolved_path: Path,
    selected_record: Mapping[str, Any],
    provenance: Mapping[str, Any],
) -> dict[str, Any]:
    """Validate the user-upload authority against both JSON and source bytes."""

    if (
        decision.get("status") != "ready_for_design"
        or decision.get("source_route") != "explicit_exact_artifact"
        or decision.get("recommendation_used") is not False
        or decision.get("selection_required") is not False
        or decision.get("decision_owner") != "user"
    ):
        raise ReviewPayloadError("vector_source_decision_not_ready")

    query = _require_mapping(
        decision.get("query"), "vector_source_decision_query_missing"
    )
    expression_host = str(query.get("expression_host") or "").strip()
    use_case = str(query.get("use_case") or "").strip()
    requested_value = query.get("requested_vector")
    requested_vector = str(requested_value or "").strip()
    declared_label = requested_vector or None
    if not expression_host or not use_case:
        raise ReviewPayloadError("vector_source_decision_query_incomplete")

    declared = _require_mapping(
        decision.get("declared_artifact"),
        "vector_source_decision_declared_artifact_missing",
    )
    if declared.get("source_kind") != "user_upload":
        raise ReviewPayloadError("vector_source_decision_source_kind_invalid")
    declared_path_value = str(declared.get("path") or "").strip()
    declared_sha256 = str(declared.get("sha256") or "").strip()
    if not declared_path_value or not declared_sha256:
        raise ReviewPayloadError("vector_source_decision_declared_artifact_incomplete")
    declared_path = _resolved_path(Path(declared_path_value))
    _require_equal(
        declared_sha256,
        _sha256_file(declared_path),
        "vector_source_decision_uploaded_file_sha256_conflict",
    )

    resolved_binding = _require_mapping(
        decision.get("resolved_vector_binding"),
        "vector_source_decision_resolved_binding_missing",
    )
    for actual, expected, code in (
        (
            resolved_binding.get("schema_version"),
            "resolved_vector.v1",
            "vector_source_decision_resolved_schema_conflict",
        ),
        (
            os.path.abspath(str(resolved_binding.get("path") or "")),
            str(resolved_path),
            "vector_source_decision_resolved_path_conflict",
        ),
        (
            resolved_binding.get("sha256"),
            _sha256_file(resolved_path),
            "vector_source_decision_resolved_sha256_conflict",
        ),
        (
            resolved_binding.get("payload_sha256"),
            _payload_sha256(resolved),
            "vector_source_decision_resolved_payload_sha256_conflict",
        ),
    ):
        _require_equal(actual, expected, code)

    selection = _require_mapping(
        selected_record.get("selection"), "resolved_vector_selection_missing"
    )
    selection_method = str(selection.get("method") or "").strip()
    if selection_method != "explicit_vector_file" or selection.get("explicit") is not True:
        raise ReviewPayloadError("vector_source_decision_selection_method_invalid")
    if provenance.get("provider") != "uploaded_file":
        raise ReviewPayloadError("vector_source_decision_provider_invalid")
    if (
        selected_record.get("topology") != "circular"
        or selected_record.get("full_record") is not True
        or selected_record.get("partial") is not False
    ):
        raise ReviewPayloadError("vector_source_decision_record_not_exact_circular")

    source_path = _resolved_path(Path(str(selected_record.get("source_path") or "")))
    for actual, expected, code in (
        (
            str(source_path),
            str(declared_path),
            "vector_source_decision_uploaded_path_conflict",
        ),
        (
            selected_record.get("source_file_sha256"),
            declared_sha256,
            "vector_source_decision_selected_file_sha256_conflict",
        ),
        (
            selected_record.get("source_file_sha256"),
            _sha256_file(source_path),
            "resolved_vector_uploaded_file_sha256_conflict",
        ),
    ):
        _require_equal(actual, expected, code)

    resolved_request = _require_mapping(
        resolved.get("requested_vector"), "resolved_vector_request_binding_missing"
    )
    _require_equal(
        str(resolved_request.get("name") or "").strip(),
        requested_vector,
        "vector_source_decision_requested_name_conflict",
    )

    selected_source = _require_mapping(
        decision.get("selected_source"),
        "vector_source_decision_selected_source_missing",
    )
    selected_pairs = (
        ("candidate_id", selected_record.get("candidate_id")),
        ("id", selected_record.get("id")),
        ("name", selected_record.get("name")),
        ("accession", selected_record.get("accession")),
        ("length_bp", selected_record.get("length_bp")),
        ("topology", selected_record.get("topology")),
        ("source_format", selected_record.get("source_format")),
        ("source_path", str(source_path)),
        ("source_file_sha256", selected_record.get("source_file_sha256")),
        ("sequence_sha256", selected_record.get("sequence_sha256")),
        (
            "canonical_circular_sha256",
            selected_record.get("canonical_circular_sha256"),
        ),
        ("full_record", True),
        ("partial", False),
        ("selection_method", selection_method),
        ("provenance_provider", provenance.get("provider")),
        ("provider_record_id", provenance.get("provider_record_id")),
    )
    for key, expected in selected_pairs:
        _require_equal(
            selected_source.get(key),
            expected,
            f"vector_source_decision_selected_{key}_conflict",
        )

    label_binding = _require_mapping(
        decision.get("label_binding"),
        "vector_source_decision_label_binding_missing",
    )
    for actual, expected, code in (
        (
            label_binding.get("declared_label"),
            declared_label,
            "vector_source_decision_declared_label_conflict",
        ),
        (
            label_binding.get("resolved_name"),
            selected_record.get("name"),
            "vector_source_decision_resolved_label_conflict",
        ),
        (
            label_binding.get("match_basis"),
            "explicit_uploaded_sequence_artifact",
            "vector_source_decision_label_basis_invalid",
        ),
    ):
        _require_equal(actual, expected, code)

    candidate_id = str(selected_record.get("candidate_id") or "").strip()
    if not candidate_id:
        raise ReviewPayloadError("resolved_vector_candidate_id_missing")
    return {
        "expression_host": expression_host,
        "use_case": use_case,
        "selected_candidate_id": candidate_id,
    }


def _validate_recommendation_authority(
    recommendation: Mapping[str, Any],
) -> dict[str, Any]:
    if (
        recommendation.get("status") != "ready_for_resolution"
        or recommendation.get("selection_mode")
        not in READY_RECOMMENDATION_SELECTION_MODES
        or recommendation.get("selection_required") is not False
    ):
        raise ReviewPayloadError("vector_recommendation_not_ready")
    query = _require_mapping(
        recommendation.get("query"), "vector_recommendation_query_missing"
    )
    expression_host = str(query.get("expression_host") or "").strip()
    use_case = str(query.get("use_case") or "").strip()
    if not expression_host or not use_case:
        raise ReviewPayloadError("vector_recommendation_query_incomplete")
    selected_candidate_id = str(
        recommendation.get("selected_candidate_id") or ""
    ).strip()
    selected_candidate = _require_mapping(
        recommendation.get("selected_candidate"),
        "vector_recommendation_selected_candidate_missing",
    )
    handoff = _require_mapping(
        recommendation.get("sequence_resolution_handoff"),
        "vector_recommendation_handoff_missing",
    )
    catalog = _require_mapping(
        recommendation.get("catalog"),
        "vector_recommendation_catalog_binding_missing",
    )
    resolver_arguments = _require_mapping(
        handoff.get("resolver_arguments"),
        "vector_recommendation_resolver_arguments_missing",
    )
    if (
        not selected_candidate_id
        or selected_candidate.get("candidate_id") != selected_candidate_id
        or selected_candidate.get("automation_ready") is not True
        or handoff.get("provider_catalog_record_id") != selected_candidate_id
    ):
        raise ReviewPayloadError("vector_recommendation_selection_conflict")
    frozen_handoff_fields = (
        (
            handoff.get("official_provider_catalog"),
            catalog.get("path"),
            "vector_recommendation_catalog_path_conflict",
        ),
        (
            handoff.get("expected_provider_catalog_sha256"),
            catalog.get("sha256"),
            "vector_recommendation_catalog_sha256_conflict",
        ),
        (
            resolver_arguments.get("official_provider_catalog"),
            handoff.get("official_provider_catalog"),
            "vector_recommendation_resolver_catalog_path_conflict",
        ),
        (
            resolver_arguments.get("provider_catalog_record_id"),
            selected_candidate_id,
            "vector_recommendation_resolver_record_conflict",
        ),
        (
            resolver_arguments.get("expected_provider_catalog_sha256"),
            handoff.get("expected_provider_catalog_sha256"),
            "vector_recommendation_resolver_catalog_sha256_conflict",
        ),
        (
            resolver_arguments.get("expected_file_sha256"),
            handoff.get("expected_file_sha256"),
            "vector_recommendation_resolver_file_sha256_conflict",
        ),
        (
            resolver_arguments.get("expected_sequence_sha256"),
            handoff.get("expected_sequence_sha256"),
            "vector_recommendation_resolver_sequence_sha256_conflict",
        ),
        (
            resolver_arguments.get("expected_canonical_circular_sha256"),
            handoff.get("expected_canonical_circular_sha256"),
            "vector_recommendation_resolver_canonical_sha256_conflict",
        ),
        (
            resolver_arguments.get("expected_junction_profile_id"),
            handoff.get("junction_profile_id"),
            "vector_recommendation_resolver_profile_conflict",
        ),
        (
            resolver_arguments.get("requested_vector"),
            handoff.get("requested_vector"),
            "vector_recommendation_resolver_name_conflict",
        ),
    )
    for actual, expected, code in frozen_handoff_fields:
        if not actual or not expected:
            raise ReviewPayloadError("vector_recommendation_handoff_incomplete")
        _require_equal(actual, expected, code)
    selection_mode = str(recommendation.get("selection_mode") or "")
    decision_owner = str(recommendation.get("decision_owner") or "")
    if selection_mode == "auto_selected_unique_automation_ready":
        if (
            decision_owner != "agent"
            or recommendation.get("auto_selection_eligible") is not True
            or selected_candidate.get("auto_selection_eligible") is not True
            or query.get("requested_vector") not in (None, "")
        ):
            raise ReviewPayloadError("vector_recommendation_selection_semantics_invalid")
    else:
        if (
            decision_owner != "user"
            or recommendation.get("auto_selection_eligible") is not False
            or selected_candidate.get("auto_selection_eligible") is not False
        ):
            raise ReviewPayloadError("vector_recommendation_selection_semantics_invalid")
        if selection_mode == "explicit_requested_vector":
            requested_name = _normalized_vector_name(query.get("requested_vector"))
            supported_names = {
                _normalized_vector_name(value)
                for value in (
                    selected_candidate.get("name"),
                    *(selected_candidate.get("aliases") or []),
                )
                if _normalized_vector_name(value)
            }
            if not requested_name or requested_name not in supported_names:
                raise ReviewPayloadError(
                    "vector_recommendation_requested_vector_conflict"
                )
    return {
        "expression_host": expression_host,
        "use_case": use_case,
        "selected_candidate_id": selected_candidate_id,
        "handoff": handoff,
    }


def _validate_recommendation_resolved_binding(
    *,
    resolved: Mapping[str, Any],
    selected_record: Mapping[str, Any],
    provenance: Mapping[str, Any],
    selected_candidate_id: str,
    handoff: Mapping[str, Any],
) -> None:
    resolved_request = _require_mapping(
        resolved.get("requested_vector"), "resolved_vector_request_binding_missing"
    )
    for actual, expected, code in (
        (resolved_request.get("name"), handoff.get("requested_vector"), "resolved_vector_requested_name_conflict"),
        (resolved_request.get("provider_catalog_record_id"), selected_candidate_id, "resolved_vector_requested_record_conflict"),
        (resolved_request.get("expected_provider_catalog_sha256"), handoff.get("expected_provider_catalog_sha256"), "resolved_vector_requested_catalog_sha256_conflict"),
        (resolved_request.get("expected_file_sha256"), handoff.get("expected_file_sha256"), "resolved_vector_requested_file_sha256_conflict"),
        (resolved_request.get("expected_sequence_sha256"), handoff.get("expected_sequence_sha256"), "resolved_vector_requested_sequence_sha256_conflict"),
        (resolved_request.get("expected_canonical_circular_sha256"), handoff.get("expected_canonical_circular_sha256"), "resolved_vector_requested_canonical_sha256_conflict"),
        (resolved_request.get("expected_junction_profile_id"), handoff.get("junction_profile_id"), "resolved_vector_requested_profile_conflict"),
        (provenance.get("provider_binding_catalog_record_id"), selected_candidate_id, "resolved_vector_provider_record_binding_conflict"),
        (provenance.get("provider_binding_catalog_path"), handoff.get("official_provider_catalog"), "resolved_vector_provider_catalog_path_conflict"),
        (provenance.get("provider_binding_catalog_sha256"), handoff.get("expected_provider_catalog_sha256"), "resolved_vector_provider_catalog_sha256_conflict"),
        (provenance.get("provider_binding_expected_file_sha256"), handoff.get("expected_file_sha256"), "resolved_vector_provider_file_sha256_conflict"),
        (provenance.get("catalog_record_id"), selected_candidate_id, "resolved_vector_catalog_record_conflict"),
        (provenance.get("junction_profile_id"), handoff.get("junction_profile_id"), "resolved_vector_profile_conflict"),
        (selected_record.get("canonical_circular_sha256"), handoff.get("expected_canonical_circular_sha256"), "resolved_vector_canonical_sha256_conflict"),
    ):
        _require_equal(actual, expected, code)
    raw_sequence_matches = (
        selected_record.get("sequence_sha256")
        == handoff.get("expected_sequence_sha256")
    )
    canonical_provider_binding_matches = bool(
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
    if not (raw_sequence_matches or canonical_provider_binding_matches):
        raise ReviewPayloadError("resolved_vector_sequence_sha256_conflict")


def _circular_slice(sequence: str, start: int, end: int) -> str:
    if not sequence:
        return ""
    size = len(sequence)
    start %= size
    end %= size
    if start == end:
        return ""
    if start < end:
        return sequence[start:end]
    return sequence[start:] + sequence[:end]


def _validate_explicit_junction_decision(
    *,
    proposal: Mapping[str, Any],
    resolved: Mapping[str, Any],
    resolved_path: Path,
    selected_record: Mapping[str, Any],
    expression_host: str,
    use_case: str,
) -> dict[str, Any] | None:
    """Validate the machine-produced receipt for a private-vector junction."""

    source = str(proposal.get("proposal_source") or "versioned_junction_profile")
    explicit_binding = proposal.get("explicit_junction_decision")
    if source == "versioned_junction_profile":
        if explicit_binding is not None:
            raise ReviewPayloadError("profile_junction_decision_authority_conflict")
        return None
    if source != "explicit_reviewed_configuration":
        raise ReviewPayloadError("vector_junction_proposal_source_invalid")
    binding = _require_mapping(
        explicit_binding,
        "explicit_junction_decision_binding_missing",
    )
    if (
        binding.get("role") != "vector_junction_decision"
        or binding.get("schema_version") != JUNCTION_DECISION_SCHEMA_VERSION
    ):
        raise ReviewPayloadError("explicit_junction_decision_binding_invalid")
    path, decision = _load_json(
        Path(str(binding.get("path") or "")),
        "vector_junction_decision",
        JUNCTION_DECISION_SCHEMA_VERSION,
    )
    for actual, expected, code in (
        (
            binding.get("sha256"),
            _sha256_file(path),
            "explicit_junction_decision_sha256_conflict",
        ),
        (
            binding.get("payload_sha256"),
            _payload_sha256(decision),
            "explicit_junction_decision_payload_sha256_conflict",
        ),
    ):
        _require_equal(actual, expected, code)
    confirmation = _require_mapping(
        decision.get("confirmation"),
        "explicit_junction_decision_confirmation_missing",
    )
    if (
        decision.get("status") != "confirmed"
        or decision.get("decision_owner") != "user"
        or decision.get("source_route") != "explicit_reviewed_configuration"
        or decision.get("selection_required") is not False
        or confirmation.get("mode") != "structured_review_response"
        or confirmation.get("machine_json_authored_by")
        != "vector-assembly-design"
        or confirmation.get("free_text_json_accepted") is not False
    ):
        raise ReviewPayloadError("explicit_junction_decision_not_confirmed")

    decision_vector = _require_mapping(
        decision.get("resolved_vector"),
        "explicit_junction_decision_vector_binding_missing",
    )
    proposal_vector = _require_mapping(
        proposal.get("resolved_vector"),
        "vector_junction_proposal_binding_missing",
    )
    for actual, expected, code in (
        (
            os.path.abspath(str(decision_vector.get("path") or "")),
            str(resolved_path),
            "explicit_junction_decision_resolved_path_conflict",
        ),
        (
            decision_vector.get("sha256"),
            _sha256_file(resolved_path),
            "explicit_junction_decision_resolved_sha256_conflict",
        ),
        (
            decision_vector.get("payload_sha256"),
            _payload_sha256(resolved),
            "explicit_junction_decision_resolved_payload_conflict",
        ),
        (
            decision_vector.get("candidate_id"),
            selected_record.get("candidate_id"),
            "explicit_junction_decision_candidate_conflict",
        ),
        (
            decision_vector.get("source_sequence_sha256"),
            selected_record.get("sequence_sha256"),
            "explicit_junction_decision_sequence_conflict",
        ),
        (
            decision_vector.get("canonical_circular_sha256"),
            selected_record.get("canonical_circular_sha256"),
            "explicit_junction_decision_canonical_conflict",
        ),
        (
            decision_vector,
            proposal_vector,
            "explicit_junction_decision_proposal_vector_conflict",
        ),
    ):
        _require_equal(actual, expected, code)
    context = _require_mapping(
        decision.get("context"),
        "explicit_junction_decision_context_missing",
    )
    if (
        context.get("expression_host") != expression_host
        or context.get("use_case") != use_case
    ):
        raise ReviewPayloadError("explicit_junction_decision_context_conflict")
    for key, code in (
        ("junction", "explicit_junction_decision_proposal_junction_conflict"),
        ("frame_assumptions", "explicit_junction_decision_proposal_frame_conflict"),
        ("selection", "explicit_junction_decision_proposal_selection_conflict"),
    ):
        _require_equal(decision.get(key), proposal.get(key), code)
    immutable = {
        "resolved_vector": decision_vector,
        "context": context,
        "junction": decision.get("junction"),
        "frame_assumptions": decision.get("frame_assumptions"),
        "selection": decision.get("selection"),
    }
    configuration_sha = _sha256_bytes(_canonical_json(immutable))
    expected_id = "explicit_config_" + configuration_sha.split(":", 1)[1][:16]
    if (
        decision.get("configuration_sha256") != configuration_sha
        or decision.get("decision_id") != expected_id
        or proposal.get("profile_id") != expected_id
    ):
        raise ReviewPayloadError("explicit_junction_decision_configuration_hash_conflict")

    sequence = re.sub(
        r"\s+", "", str(selected_record.get("sequence") or "")
    ).upper()
    if not sequence or set(sequence) - set("ACGT"):
        raise ReviewPayloadError("resolved_vector_sequence_invalid")
    junction = _require_mapping(
        decision.get("junction"),
        "explicit_junction_decision_junction_missing",
    )
    start = junction.get("interval_start_0_based")
    end = junction.get("interval_end_0_based")
    arm_length = junction.get("arm_length_bp")
    if (
        isinstance(start, bool)
        or isinstance(end, bool)
        or not isinstance(start, int)
        or not isinstance(end, int)
        or not 0 <= start < len(sequence)
        or not 0 <= end < len(sequence)
        or isinstance(arm_length, bool)
        or not isinstance(arm_length, int)
        or not 15 <= arm_length <= 20
    ):
        raise ReviewPayloadError("explicit_junction_decision_coordinates_invalid")
    removed = "" if start == end else _circular_slice(sequence, start, end)
    left = _circular_slice(sequence, start - arm_length, start)
    right = _circular_slice(sequence, end, end + arm_length)
    arms = _require_mapping(
        junction.get("homology_arms"),
        "explicit_junction_decision_homology_arms_missing",
    )
    left_binding = _require_mapping(
        arms.get("left"), "explicit_junction_decision_left_arm_missing"
    )
    right_binding = _require_mapping(
        arms.get("right"), "explicit_junction_decision_right_arm_missing"
    )
    for actual, expected, code in (
        (
            junction.get("removed_length_bp"),
            len(removed),
            "explicit_junction_decision_removed_length_conflict",
        ),
        (
            junction.get("removed_sequence_sha256"),
            _sequence_sha256(removed),
            "explicit_junction_decision_removed_sequence_conflict",
        ),
        (
            left_binding.get("sequence"),
            left,
            "explicit_junction_decision_left_arm_conflict",
        ),
        (
            left_binding.get("sequence_sha256"),
            _sequence_sha256(left),
            "explicit_junction_decision_left_arm_sha256_conflict",
        ),
        (
            right_binding.get("sequence"),
            right,
            "explicit_junction_decision_right_arm_conflict",
        ),
        (
            right_binding.get("sequence_sha256"),
            _sequence_sha256(right),
            "explicit_junction_decision_right_arm_sha256_conflict",
        ),
    ):
        _require_equal(actual, expected, code)
    return {
        "role": "vector_junction_decision",
        "path": str(path),
        "sha256": _sha256_file(path),
        "payload_sha256": _payload_sha256(decision),
        "schema_version": JUNCTION_DECISION_SCHEMA_VERSION,
    }


def _validate_chain(
    *,
    recommendation: Mapping[str, Any] | None,
    source_decision: Mapping[str, Any] | None,
    resolved: Mapping[str, Any],
    resolved_path: Path,
    proposal: Mapping[str, Any],
    proposal_path: Path,
    frame: Mapping[str, Any],
    frame_path: Path,
    design: Mapping[str, Any],
    target_fasta_path: Path,
    target_sequence: str,
) -> dict[str, Any]:
    if (recommendation is None) == (source_decision is None):
        raise ReviewPayloadError("vector_authority_exactly_one_required")
    recommendation_context = (
        _validate_recommendation_authority(recommendation)
        if recommendation is not None
        else None
    )

    if (
        resolved.get("status") != "success"
        or resolved.get("resolution_state") != "resolved"
    ):
        raise ReviewPayloadError("resolved_vector_not_ready")
    selected_record = _require_mapping(
        resolved.get("selected_record"), "resolved_vector_selected_record_missing"
    )
    provenance = _require_mapping(
        selected_record.get("provenance"), "resolved_vector_provenance_missing"
    )
    if recommendation_context is not None:
        selected_candidate_id = recommendation_context["selected_candidate_id"]
        expression_host = recommendation_context["expression_host"]
        use_case = recommendation_context["use_case"]
        handoff = recommendation_context["handoff"]
        _validate_recommendation_resolved_binding(
            resolved=resolved,
            selected_record=selected_record,
            provenance=provenance,
            selected_candidate_id=selected_candidate_id,
            handoff=handoff,
        )
    else:
        assert source_decision is not None
        source_context = _validate_source_decision_authority(
            decision=source_decision,
            resolved=resolved,
            resolved_path=resolved_path,
            selected_record=selected_record,
            provenance=provenance,
        )
        selected_candidate_id = source_context["selected_candidate_id"]
        expression_host = source_context["expression_host"]
        use_case = source_context["use_case"]
    if selected_record.get("topology") != "circular":
        raise ReviewPayloadError("resolved_vector_not_circular")

    if proposal.get("status") != "success":
        raise ReviewPayloadError("vector_junction_proposal_not_ready")
    proposal_vector = _require_mapping(
        proposal.get("resolved_vector"), "vector_junction_proposal_binding_missing"
    )
    profile_id = str(proposal.get("profile_id") or "")
    if not profile_id:
        raise ReviewPayloadError("vector_junction_proposal_profile_missing")
    if recommendation_context is not None:
        if (
            str(
                proposal.get("proposal_source")
                or "versioned_junction_profile"
            )
            != "versioned_junction_profile"
        ):
            raise ReviewPayloadError(
                "vector_recommendation_requires_versioned_junction_profile"
            )
        _require_equal(
            profile_id,
            recommendation_context["handoff"].get("junction_profile_id"),
            "vector_junction_proposal_profile_conflict",
        )
        explicit_junction_artifact = None
    else:
        explicit_junction_artifact = _validate_explicit_junction_decision(
            proposal=proposal,
            resolved=resolved,
            resolved_path=resolved_path,
            selected_record=selected_record,
            expression_host=expression_host,
            use_case=use_case,
        )
    _require_equal(
        os.path.abspath(str(proposal_vector.get("path") or "")),
        str(resolved_path),
        "vector_junction_proposal_resolved_path_conflict",
    )
    _require_equal(
        proposal_vector.get("sha256"),
        _sha256_file(resolved_path),
        "vector_junction_proposal_resolved_sha256_conflict",
    )
    _require_equal(
        proposal_vector.get("source_sequence_sha256"),
        selected_record.get("sequence_sha256"),
        "vector_junction_proposal_sequence_conflict",
    )
    _require_equal(
        proposal_vector.get("canonical_circular_sha256"),
        selected_record.get("canonical_circular_sha256"),
        "vector_junction_proposal_canonical_conflict",
    )
    frame_assumptions = _require_mapping(
        proposal.get("frame_assumptions"),
        "vector_junction_proposal_frame_assumptions_missing",
    )
    _require_equal(
        frame_assumptions.get("frame_offset_bp"),
        0,
        "vector_junction_proposal_nonzero_frame",
    )
    applicability = _require_mapping(
        proposal.get("applicability"),
        "vector_junction_proposal_applicability_missing",
    )
    if expression_host not in (applicability.get("expression_hosts") or []):
        raise ReviewPayloadError("vector_junction_proposal_host_conflict")
    if use_case not in (applicability.get("use_cases") or []):
        raise ReviewPayloadError("vector_junction_proposal_use_case_conflict")

    if frame.get("status") not in {"pass", "warn"} or frame.get("errors"):
        raise ReviewPayloadError("insert_frame_validation_not_ready")
    frame_proposal = _require_mapping(
        frame.get("junction_proposal"),
        "insert_frame_validation_proposal_binding_missing",
    )
    _require_equal(
        os.path.abspath(str(frame_proposal.get("path") or "")),
        str(proposal_path),
        "insert_frame_validation_proposal_path_conflict",
    )
    _require_equal(
        frame_proposal.get("sha256"),
        _sha256_file(proposal_path),
        "insert_frame_validation_proposal_sha256_conflict",
    )
    _require_equal(
        frame_proposal.get("profile_id"),
        profile_id,
        "insert_frame_validation_profile_conflict",
    )
    metrics = _require_mapping(
        frame.get("metrics"), "insert_frame_validation_metrics_missing"
    )
    _require_equal(
        metrics.get("fusion_frame_offset_bp"),
        0,
        "insert_frame_validation_nonzero_frame",
    )
    vector_context = _require_mapping(
        frame.get("vector_context"),
        "insert_frame_validation_vector_context_missing",
    )
    _require_equal(
        vector_context.get("assumption_source"),
        "verified_vector_junction_proposal",
        "insert_frame_validation_assumption_source_invalid",
    )

    if design.get("status") != "success":
        raise ReviewPayloadError("vector_assembly_design_not_ready")
    design_proposal = _require_mapping(
        design.get("junction_proposal"),
        "vector_assembly_design_proposal_binding_missing",
    )
    _require_equal(
        os.path.abspath(str(design_proposal.get("path") or "")),
        str(proposal_path),
        "vector_assembly_design_proposal_path_conflict",
    )
    _require_equal(
        design_proposal.get("sha256"),
        _sha256_file(proposal_path),
        "vector_assembly_design_proposal_sha256_conflict",
    )
    _require_equal(
        design_proposal.get("profile_id"),
        profile_id,
        "vector_assembly_design_profile_conflict",
    )
    design_frame = _require_mapping(
        design.get("frame_validation"),
        "vector_assembly_design_frame_binding_missing",
    )
    _require_equal(
        os.path.abspath(str(design_frame.get("path") or "")),
        str(frame_path),
        "vector_assembly_design_frame_path_conflict",
    )
    _require_equal(
        design_frame.get("sha256"),
        _sha256_file(frame_path),
        "vector_assembly_design_frame_sha256_conflict",
    )
    design_vector = _require_mapping(
        design.get("vector"), "vector_assembly_design_vector_missing"
    )
    for actual, expected, code in (
        (
            design_vector.get("name"),
            selected_record.get("name"),
            "vector_assembly_design_name_conflict",
        ),
        (
            design_vector.get("resolved_candidate_id"),
            selected_record.get("candidate_id"),
            "vector_assembly_design_candidate_conflict",
        ),
        (
            design_vector.get("canonical_circular_sha256"),
            selected_record.get("canonical_circular_sha256"),
            "vector_assembly_design_canonical_conflict",
        ),
        (
            design_vector.get("topology"),
            selected_record.get("topology"),
            "vector_assembly_design_topology_conflict",
        ),
    ):
        _require_equal(actual, expected, code)

    frame_source = _require_mapping(
        frame.get("source_sequence"), "insert_frame_validation_source_missing"
    )
    core_insert = _require_mapping(
        design.get("core_insert"), "vector_assembly_design_core_insert_missing"
    )
    _require_equal(
        core_insert.get("sequence_sha256"),
        frame_source.get("sequence_sha256"),
        "vector_assembly_design_core_insert_conflict",
    )
    _require_equal(
        core_insert.get("length_bp"),
        frame_source.get("length_bp"),
        "vector_assembly_design_core_length_conflict",
    )

    assembly_target = _require_mapping(
        design.get("assembly_target"), "vector_assembly_design_target_missing"
    )
    expected_sequence_sha256 = _sequence_sha256(target_sequence)
    for actual, expected, code in (
        (
            assembly_target.get("sequence"),
            target_sequence,
            "pca_assembly_target_fasta_sequence_conflict",
        ),
        (
            assembly_target.get("length_bp"),
            len(target_sequence),
            "pca_assembly_target_fasta_length_conflict",
        ),
        (
            assembly_target.get("sequence_sha256"),
            expected_sequence_sha256,
            "pca_assembly_target_fasta_sequence_sha256_conflict",
        ),
        (
            os.path.abspath(str(assembly_target.get("fasta_path") or "")),
            str(target_fasta_path),
            "pca_assembly_target_fasta_path_conflict",
        ),
        (
            assembly_target.get("fasta_sha256"),
            _sha256_file(target_fasta_path),
            "pca_assembly_target_fasta_file_sha256_conflict",
        ),
    ):
        _require_equal(actual, expected, code)
    return {
        "expression_host": expression_host,
        "use_case": use_case,
        "selected_candidate_id": selected_candidate_id,
        "profile_id": profile_id,
        "selected_record": selected_record,
        "assembly_target": assembly_target,
        "authority_role": (
            "vector_recommendation"
            if recommendation is not None
            else "vector_source_decision"
        ),
        "explicit_junction_artifact": explicit_junction_artifact,
    }


def build_review_payload(
    *,
    vector_recommendation: Path | None = None,
    vector_source_decision: Path | None = None,
    resolved_vector: Path,
    vector_junction_proposal: Path,
    frame_validation: Path,
    vector_design: Path,
    assembly_target_fasta: Path,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if (vector_recommendation is None) == (vector_source_decision is None):
        raise ReviewPayloadError("vector_authority_exactly_one_required")
    authority_role = (
        "vector_recommendation"
        if vector_recommendation is not None
        else "vector_source_decision"
    )
    authority_schema = (
        "vector_recommendation.v1"
        if authority_role == "vector_recommendation"
        else SOURCE_DECISION_SCHEMA_VERSION
    )
    authority_path = vector_recommendation or vector_source_decision
    assert authority_path is not None
    supplied = {
        authority_role: authority_path,
        "resolved_vector": resolved_vector,
        "vector_junction_proposal": vector_junction_proposal,
        "insert_frame_validation": frame_validation,
        "vector_assembly_design": vector_design,
    }
    loaded: dict[str, dict[str, Any]] = {}
    paths: dict[str, Path] = {}
    bindings: list[dict[str, Any]] = []
    for role, schema_version in (
        (authority_role, authority_schema),
        *COMMON_JSON_INPUTS,
    ):
        path, payload = _load_json(supplied[role], role, schema_version)
        artifact = _json_artifact(
            path=path,
            role=role,
            schema_version=schema_version,
            payload=payload,
        )
        paths[role] = path
        loaded[role] = _with_artifact(payload, artifact)
        bindings.append(artifact)

    target_path = _resolved_path(assembly_target_fasta)
    fasta_header, target_sequence = _read_one_fasta(target_path)
    target_binding = {
        "role": "pca_assembly_target_fasta",
        "schema_version": "assembly_target_fasta.v1",
        "path": str(target_path),
        "sha256": _sha256_file(target_path),
        "sequence_sha256": _sequence_sha256(target_sequence),
    }
    bindings.append(target_binding)
    validated = _validate_chain(
        recommendation=loaded.get("vector_recommendation"),
        source_decision=loaded.get("vector_source_decision"),
        resolved=loaded["resolved_vector"],
        resolved_path=paths["resolved_vector"],
        proposal=loaded["vector_junction_proposal"],
        proposal_path=paths["vector_junction_proposal"],
        frame=loaded["insert_frame_validation"],
        frame_path=paths["insert_frame_validation"],
        design=loaded["vector_assembly_design"],
        target_fasta_path=target_path,
        target_sequence=target_sequence,
    )
    explicit_junction_artifact = validated.get("explicit_junction_artifact")
    if isinstance(explicit_junction_artifact, Mapping):
        bindings.append(dict(explicit_junction_artifact))
    selected_record = validated["selected_record"]
    assembly_target = validated["assembly_target"]
    vector_name = str(selected_record.get("name") or "").strip()
    if not vector_name:
        raise ReviewPayloadError("resolved_vector_name_missing")

    authority_review = (
        _compact_recommendation(loaded["vector_recommendation"])
        if authority_role == "vector_recommendation"
        else _compact_source_decision(loaded["vector_source_decision"])
    )
    resolved_review = _compact_resolved_vector(loaded["resolved_vector"])
    proposal_review = _semantic_payload(loaded["vector_junction_proposal"])
    frame_review = _semantic_payload(loaded["insert_frame_validation"])
    design_review = _compact_design(loaded["vector_assembly_design"])
    for role, compact in (
        (authority_role, authority_review),
        ("resolved_vector", resolved_review),
        ("vector_junction_proposal", proposal_review),
        ("insert_frame_validation", frame_review),
        ("vector_assembly_design", design_review),
    ):
        compact["artifact"] = copy.deepcopy(
            next(binding for binding in bindings if binding["role"] == role)
        )

    review_contract, review_contract_binding = _review_contract()

    data = {
        "schema_version": SCHEMA_VERSION,
        "status": "requires_review",
        "requires_expert_review": True,
        "decision_owner": "user",
        "reviewed_target_vector": vector_name,
        "vector": {
            "name": vector_name,
            "candidate_id": validated["selected_candidate_id"],
            "length_bp": selected_record.get("length_bp"),
            "topology": selected_record.get("topology"),
            "sequence_sha256": selected_record.get("sequence_sha256"),
            "canonical_circular_sha256": selected_record.get(
                "canonical_circular_sha256"
            ),
            "host_hint": validated["expression_host"],
        },
        "expression_host": validated["expression_host"],
        "vector_use_case": validated["use_case"],
        "reasons": [
            (
                str(
                    loaded["vector_recommendation"].get(
                        "recommendation_reason"
                    )
                    or (
                        "The vector is the unique automation-ready candidate for "
                        "the confirmed host and use case."
                    )
                )
                if authority_role == "vector_recommendation"
                else (
                    "The exact uploaded circular-vector bytes were explicitly "
                    "selected and independently bound to the resolved record."
                )
            )
        ],
        authority_role: authority_review,
        "source_vector_evidence": resolved_review,
        "vector_junction_proposal": proposal_review,
        "frame_validation": frame_review,
        "vector_design": design_review,
        "linearization_primers": loaded["vector_assembly_design"].get(
            "linearization_primers"
        ),
        "reaction_mix": loaded["vector_assembly_design"].get("reaction_mix"),
        "junction_source": loaded["vector_assembly_design"].get(
            "junction_source"
        ),
        "left_arm": loaded["vector_assembly_design"].get("left_arm"),
        "right_arm": loaded["vector_assembly_design"].get("right_arm"),
        "expected_post_pcr_reference": {
            **target_binding,
            "record_id": fasta_header,
            "length_bp": len(target_sequence),
        },
        "vector_homology_junction_candidate": _compact_junction_candidate(
            loaded["vector_assembly_design"]
        ),
        "selection": loaded["vector_assembly_design"].get("selection"),
        "artifact_bindings": bindings,
        "review_contract_id": review_contract_binding["contract_id"],
        "review_contract": review_contract_binding,
        "interaction_contract": review_contract_binding,
    }
    actions: list[dict[str, Any]] = []
    for declared_action in review_contract["actions"]:
        if not isinstance(declared_action, Mapping):
            raise ReviewPayloadError("vector_review_contract_action_invalid")
        action_id = str(declared_action.get("id") or "").strip()
        label = str(declared_action.get("label") or "").strip()
        if not action_id or not label:
            raise ReviewPayloadError("vector_review_contract_action_invalid")
        action = copy.deepcopy(dict(declared_action))
        action["id"] = action_id
        action["value"] = action_id
        actions.append(action)
    review = {
        "review_type": review_contract["review_type"],
        "review_contract_id": review_contract_binding["contract_id"],
        "review_contract": review_contract_binding,
        "summary": review_contract["summary"],
        "reasoning": review_contract["reasoning"],
        "data": data,
        "options": actions,
    }
    return review, bindings


def _atomic_json(path: Path, payload: Mapping[str, Any]) -> None:
    resolved = path.expanduser().resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{resolved.name}.", suffix=".tmp", dir=str(resolved.parent)
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, indent=2))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, resolved)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    authority = parser.add_mutually_exclusive_group(required=True)
    authority.add_argument("--vector-recommendation")
    authority.add_argument("--vector-source-decision")
    parser.add_argument("--resolved-vector", required=True)
    parser.add_argument("--junction-proposal", required=True)
    parser.add_argument("--frame-validation", required=True)
    parser.add_argument("--vector-design", required=True)
    parser.add_argument("--assembly-target-fasta", required=True)
    parser.add_argument("--output", required=True)
    return parser


def main() -> int:
    args = _parser().parse_args()
    output = Path(args.output).expanduser().resolve()
    try:
        review, bindings = build_review_payload(
            vector_recommendation=(
                Path(args.vector_recommendation)
                if args.vector_recommendation
                else None
            ),
            vector_source_decision=(
                Path(args.vector_source_decision)
                if args.vector_source_decision
                else None
            ),
            resolved_vector=Path(args.resolved_vector),
            vector_junction_proposal=Path(args.junction_proposal),
            frame_validation=Path(args.frame_validation),
            vector_design=Path(args.vector_design),
            assembly_target_fasta=Path(args.assembly_target_fasta),
        )
        _atomic_json(output, review)
        review_artifact = {
            "role": "vector_frame_review_payload",
            "schema_version": SCHEMA_VERSION,
            "path": str(output),
            "sha256": _sha256_file(output),
            "payload_sha256": _payload_sha256(review),
        }
        print(
            json.dumps(
                {
                    "status": "requires_review",
                    "summary": review["summary"],
                    "review_payload": review,
                    "output_files": {"review_payload": str(output)},
                    "output_artifacts": [*bindings, review_artifact],
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        return 0
    except Exception as exc:
        failure = {
            "status": "error",
            "schema_version": SCHEMA_VERSION,
            "error": str(exc),
            "error_type": "vector_frame_review_payload_validation_failed",
            "decision_owner": "agent",
            "retryable": False,
            "fallback_allowed": False,
        }
        _atomic_json(output, failure)
        print(json.dumps(failure, ensure_ascii=False, sort_keys=True))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
