#!/usr/bin/env python3
"""Generate oligo order files (CSV/Excel) from assembly design results.

Usage:
    python generate_order.py --input oligo_design.json --output order.csv --format csv
    python generate_order.py --input oligo_design.json --output order.csv --format csv \
        --workspace /home/user/bucket/uid/session

Output: JSON summary to stdout.
"""

import argparse
import csv
import glob
import hashlib
import importlib.util
import json
import math
import os
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path


# ---------------------------------------------------------------------------
# Oligo reading helpers
# ---------------------------------------------------------------------------

def read_oligos_from_json(filepath: str) -> list:
    """Read oligos from a JSON file (output of run_omega.py or run_primerize.py)."""
    with open(filepath, "r") as f:
        data = json.load(f)

    if isinstance(data, list):
        return data

    oligos = data.get("oligos") or data.get("primers") or []
    return oligos


def read_oligos_from_csv(filepath: str) -> list:
    """Read oligos from a CSV file."""
    oligos = []
    with open(filepath, "r", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            oligo = {
                "name": row.get("name", row.get("Name", "")),
                "sequence": row.get("sequence", row.get("Sequence", "")),
            }
            for key in ["length", "Length"]:
                if key in row and row[key]:
                    try:
                        oligo["length"] = int(row[key])
                    except ValueError:
                        pass
            for key in ["tm", "Tm"]:
                if key in row and row[key]:
                    try:
                        oligo["tm"] = float(row[key])
                    except ValueError:
                        pass
            for key in ["gc", "GC", "GC%"]:
                if key in row and row[key]:
                    try:
                        oligo["gc"] = float(row[key])
                    except ValueError:
                        pass

            seq = oligo.get("sequence", "")
            if "length" not in oligo and seq:
                oligo["length"] = len(seq)
            if "gc" not in oligo and seq:
                gc_count = seq.upper().count("G") + seq.upper().count("C")
                oligo["gc"] = round(gc_count / len(seq), 4) if seq else 0
            if "tm" not in oligo:
                oligo["tm"] = 0.0

            oligos.append(oligo)
    return oligos


def read_oligos(filepath: str) -> list:
    """Read oligos from JSON or CSV based on file extension."""
    ext = os.path.splitext(filepath)[1].lower()
    if ext == ".json":
        return read_oligos_from_json(filepath)
    elif ext == ".csv":
        return read_oligos_from_csv(filepath)
    else:
        try:
            return read_oligos_from_json(filepath)
        except (json.JSONDecodeError, KeyError):
            return read_oligos_from_csv(filepath)


def _normalize_sequence(value: object) -> str:
    return re.sub(r"\s+", "", str(value or "")).upper()


def _normalize_checksum(value: object) -> str:
    digest = str(value or "").strip().lower()
    if digest.startswith("sha256:"):
        digest = digest.split(":", 1)[1]
    return digest


def _sequence_checksum(sequence: str) -> str:
    return "sha256:" + hashlib.sha256(
        _normalize_sequence(sequence).encode("ascii")
    ).hexdigest()


def _file_checksum(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _reverse_complement(sequence: str) -> str:
    table = str.maketrans("ACGTRYKMSWBDHVN", "TGCAYRMKSWVHDBN")
    return _normalize_sequence(sequence).translate(table)[::-1]


def _oligo_direction(oligo: dict) -> str:
    explicit = str(oligo.get("direction") or "").strip().upper()
    if explicit in {"F", "FORWARD"}:
        return "F"
    if explicit in {"R", "REVERSE"}:
        return "R"
    name = str(oligo.get("name") or "").strip().upper()
    match = re.search(r"(?:^|[-_])(\d+)([FR])$", name)
    return match.group(2) if match else ""


def _oligo_set_checksum(oligos: list[dict]) -> str:
    canonical = "".join(
        "\t".join(
            [
                str(index),
                str(oligo.get("name") or ""),
                _oligo_direction(oligo),
                _normalize_sequence(oligo.get("sequence") or ""),
            ]
        )
        + "\n"
        for index, oligo in enumerate(oligos, start=1)
    )
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _order_sequence_list_checksum(oligos: list[dict]) -> str:
    """Hash the ordered Name/Sequence rows independently of file encoding."""

    canonical = "".join(
        "\t".join(
            [
                str(index),
                str(oligo.get("name") or ""),
                _normalize_sequence(oligo.get("sequence") or ""),
            ]
        )
        + "\n"
        for index, oligo in enumerate(oligos, start=1)
    )
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _largest_overlap(left: str, right: str, minimum: int = 8) -> int:
    for length in range(min(len(left), len(right)), minimum - 1, -1):
        if left[-length:] == right[:length]:
            return length
    return 0


def _reconstruct_target(oligos: list[dict], expected_length: int = 0) -> dict:
    directions = [_oligo_direction(oligo) for oligo in oligos]
    if any(not direction for direction in directions):
        return {"status": "insufficient", "reason": "oligo_direction_missing", "sequence": ""}
    oriented = [
        _normalize_sequence(oligo.get("sequence") or "")
        if direction == "F"
        else _reverse_complement(oligo.get("sequence") or "")
        for oligo, direction in zip(oligos, directions, strict=True)
    ]
    has_coordinates = all(
        isinstance(oligo.get("target_start"), int)
        and isinstance(oligo.get("target_end"), int)
        for oligo in oligos
    )
    if has_coordinates:
        canvas_length = expected_length or max(int(o["target_end"]) for o in oligos)
        canvas: list[str | None] = [None] * canvas_length
        for oligo, segment in zip(oligos, oriented, strict=True):
            start = int(oligo["target_start"])
            end = int(oligo["target_end"])
            if start < 0 or end > canvas_length or end - start != len(segment):
                return {"status": "conflict", "reason": "oligo_coordinate_length_conflict", "sequence": ""}
            for offset, base in enumerate(segment, start=start):
                if canvas[offset] not in (None, base):
                    return {"status": "conflict", "reason": f"oligo_base_conflict_at_{offset}", "sequence": ""}
                canvas[offset] = base
        if any(base is None for base in canvas):
            return {"status": "conflict", "reason": "oligo_coverage_gap", "sequence": ""}
        sequence = "".join(str(base) for base in canvas)
    else:
        sequence = oriented[0]
        for segment in oriented[1:]:
            overlap = _largest_overlap(sequence, segment)
            if not overlap:
                return {"status": "conflict", "reason": "adjacent_oriented_oligos_do_not_overlap", "sequence": ""}
            sequence += segment[overlap:]
    if expected_length and len(sequence) != expected_length:
        return {
            "status": "conflict",
            "reason": f"reconstructed_length_{len(sequence)}_does_not_match_expected_{expected_length}",
            "sequence": sequence,
        }
    return {"status": "verified", "reason": "ordered_oligos_reconstruct_target", "sequence": sequence}


def _strict_json_load(path: str) -> dict:
    """Load one provenance artifact and reject ambiguous duplicate keys."""

    def reject_duplicates(pairs: list[tuple[str, object]]) -> dict:
        result: dict = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate_json_key:{key}")
            result[key] = value
        return result

    with open(path, encoding="utf-8") as handle:
        payload = json.load(handle, object_pairs_hook=reject_duplicates)
    if not isinstance(payload, dict):
        raise ValueError("provenance_artifact_must_be_json_object")
    return payload


def _resolve_provenance_artifact(
    pointer: object,
    *,
    workspace_root: str,
    role: str,
) -> dict | None:
    """Resolve and hash-check an explicit primer-design provenance pointer."""

    if pointer in (None, {}):
        return None
    if not isinstance(pointer, dict):
        raise ValueError(f"{role}_provenance_pointer_must_be_object")
    declared_path = str(pointer.get("path") or "").strip()
    declared_sha256 = _normalize_checksum(pointer.get("sha256"))
    if not declared_path or not declared_sha256:
        raise ValueError(f"{role}_provenance_requires_path_and_sha256")
    if not re.fullmatch(r"[0-9a-f]{64}", declared_sha256):
        raise ValueError(f"{role}_provenance_sha256_invalid")

    root_real = os.path.realpath(os.path.abspath(workspace_root))
    candidate = (
        declared_path
        if os.path.isabs(declared_path)
        else os.path.join(root_real, declared_path)
    )
    candidate_real = os.path.realpath(os.path.abspath(candidate))
    try:
        inside_workspace = os.path.commonpath([candidate_real, root_real]) == root_real
    except ValueError:
        inside_workspace = False
    if not inside_workspace:
        raise ValueError(f"{role}_provenance_path_escape")
    if not os.path.isfile(candidate_real):
        raise ValueError(f"{role}_provenance_file_missing:{declared_path}")

    observed_sha256 = _normalize_checksum(_file_checksum(candidate_real))
    if observed_sha256 != declared_sha256:
        raise ValueError(
            f"{role}_provenance_sha256_conflict:"
            f"expected_{declared_sha256}:observed_{observed_sha256}"
        )
    return {
        "path": os.path.relpath(candidate_real, root_real),
        "absolute_path": candidate_real,
        "sha256": f"sha256:{observed_sha256}",
        "data": _strict_json_load(candidate_real),
    }


def _resolve_explicit_artifact_path(
    path: str,
    *,
    workspace_root: str,
    role: str,
) -> dict:
    """Resolve one CLI-selected artifact without searching the workspace."""

    declared_path = str(path or "").strip()
    if not declared_path:
        raise ValueError(f"{role}_path_missing")
    root_real = os.path.realpath(os.path.abspath(workspace_root))
    candidate = (
        declared_path
        if os.path.isabs(declared_path)
        else os.path.join(root_real, declared_path)
    )
    candidate_real = os.path.realpath(os.path.abspath(candidate))
    try:
        inside_workspace = os.path.commonpath([candidate_real, root_real]) == root_real
    except ValueError:
        inside_workspace = False
    if not inside_workspace:
        raise ValueError(f"{role}_path_escape")
    if not os.path.isfile(candidate_real):
        raise ValueError(f"{role}_file_missing:{declared_path}")
    artifact = _resolve_provenance_artifact(
        {
            "path": candidate_real,
            "sha256": _file_checksum(candidate_real),
        },
        workspace_root=root_real,
        role=role,
    )
    if artifact is None:  # pragma: no cover - a non-empty path always resolves
        raise ValueError(f"{role}_file_missing:{declared_path}")
    return artifact


def _normalize_assembly_mode(value: object) -> str | None:
    """Normalize only an explicit construct-intent mode."""

    if _is_placeholder(value):
        return None
    key = re.sub(r"[^a-z0-9]+", "_", str(value).strip().lower()).strip("_")
    if key not in {"gene_only_pca", "vector_cloning"}:
        raise ValueError(f"unsupported_assembly_mode:{value}")
    return key


def _is_productized_one_round_correction_protocol(protocol: object) -> bool:
    """Recognize only the reviewed one-round T7E1 parameter contract."""

    if not isinstance(protocol, dict):
        return False
    expected = {
        "protocol_schema": "t7e1_correction_protocol.v1",
        "rounds": 1,
        "repeat_cycle_status": "not_required",
        "target_dna_ng": 600.0,
        "pca_product_concentration_measurement": "Qubit_or_equivalent_fluorometer",
        "pca_product_volume_formula": "min(600 / C_PCA, 23)",
        "max_pca_product_ul": 23.0,
        "insufficient_mass_policy": "use_all_available_up_to_23_ul_and_record_actual_mass",
        "slow_anneal_reaction_ul": 45.0,
        "slow_anneal_buffer_name": "T7 10x Reaction Buffer",
        "slow_anneal_buffer_ul": 4.5,
        "slow_anneal_initial_temperature_c": 95.0,
        "slow_anneal_initial_seconds": 300,
        "slow_anneal_cool_temperature_c": 4.0,
        "slow_anneal_cool_seconds": 300,
        "slow_anneal_reanneal_temperature_c": 37.0,
        "slow_anneal_reanneal_seconds": 300,
        "slow_anneal_hold_temperature_c": 4.0,
        "digest_reaction_ul": 25.0,
        "digest_buffer_name": "T7 10x Reaction Buffer",
        "digest_buffer_ul": 1.0,
        "digest_water_ul": 8.0,
        "digest_slow_anneal_product_ul": 15.0,
        "enzyme_name": "T7 Endonuclease I",
        "enzyme_concentration_u_per_ul": 10.0,
        "enzyme_ul": 1.0,
        "enzyme_addition_order": "last",
        "digest_temperature_c": 37.0,
        "digest_seconds": 1200,
        "inactivation_temperature_c": 85.0,
        "inactivation_seconds": 900,
        "digest_hold_temperature_c": 4.0,
        "post_pcr_template_source": "error_corrected_product",
    }
    for field, expected_value in expected.items():
        actual = protocol.get(field)
        if isinstance(expected_value, float):
            if (
                isinstance(actual, bool)
                or not isinstance(actual, (int, float))
                or not math.isclose(float(actual), expected_value, abs_tol=1e-9)
            ):
                return False
        elif actual != expected_value:
            return False
    return math.isclose(
        float(protocol["digest_buffer_ul"])
        + float(protocol["digest_water_ul"])
        + float(protocol["digest_slow_anneal_product_ul"])
        + float(protocol["enzyme_ul"]),
        float(protocol["digest_reaction_ul"]),
        abs_tol=1e-9,
    )


def _validated_round_assessment(
    payload: dict,
    *,
    recommended: bool,
    rounds: int,
) -> dict:
    """Validate the assessed-versus-executable round disclosure.

    Current v1 plans must carry this object. Older artifacts must be regenerated
    so an absent disclosure cannot be mistaken for a reviewed one-round plan.
    """

    raw = payload.get("round_assessment")
    if raw is None:
        raise ValueError("error_correction_round_assessment_missing")
    if not isinstance(raw, dict):
        raise ValueError("error_correction_round_assessment_invalid")
    required_fields = {
        "assessed_rounds",
        "executable_rounds",
        "productized_round_limit",
        "execution_cap_applied",
        "additional_rounds_not_executed",
        "residual_risk_review_required",
        "disposition",
    }
    if set(raw) != required_fields:
        raise ValueError("error_correction_round_assessment_invalid")
    integer_fields = (
        "assessed_rounds",
        "executable_rounds",
        "productized_round_limit",
        "additional_rounds_not_executed",
    )
    if any(
        isinstance(raw.get(field), bool) or not isinstance(raw.get(field), int)
        for field in integer_fields
    ):
        raise ValueError("error_correction_round_assessment_invalid")
    assessed = raw["assessed_rounds"]
    executable = raw["executable_rounds"]
    limit = raw["productized_round_limit"]
    additional = raw["additional_rounds_not_executed"]
    cap_applied = raw.get("execution_cap_applied")
    review_required = raw.get("residual_risk_review_required")
    disposition = raw.get("disposition")
    if (
        assessed < 0
        or executable < 0
        or limit != 1
        or executable != rounds
        or executable > assessed
        or additional != assessed - executable
        or not isinstance(cap_applied, bool)
        or cap_applied is not (additional > 0)
        or not isinstance(review_required, bool)
        or review_required is not cap_applied
        or disposition
        != (
            "additional_rounds_not_executed_requires_expert_review"
            if cap_applied
            else "none"
        )
        or (not recommended and (assessed != 0 or executable != 0))
        or (recommended and executable < 1)
    ):
        raise ValueError("error_correction_round_assessment_invalid")
    decision_provenance = payload.get("decision_provenance") or {}
    if cap_applied and (
        decision_provenance.get("basis") != "threshold_rule"
        or decision_provenance.get("assessed_rounds") != assessed
        or decision_provenance.get("productized_round_limit") != limit
        or decision_provenance.get("execution_cap_applied") is not True
        or executable != 1
        or assessed <= limit
        or payload.get("downstream_action")
        != "protocol_review_must_accept_residual_fidelity_risk"
    ):
        raise ValueError("error_correction_round_cap_provenance_invalid")
    return dict(raw)


def _bind_error_correction_plan(
    ctx: dict,
    design: dict,
    *,
    workspace_root: str,
    explicit_path: str = "",
) -> dict | None:
    """Verify one explicitly selected error-correction plan for this primer set."""

    provenance = design.get("provenance")
    provenance = provenance if isinstance(provenance, dict) else {}
    provenance_artifact = _resolve_provenance_artifact(
        provenance.get("error_correction_plan"),
        workspace_root=workspace_root,
        role="error_correction_plan",
    )
    explicit_artifact = (
        _resolve_explicit_artifact_path(
            explicit_path,
            workspace_root=workspace_root,
            role="error_correction_plan",
        )
        if str(explicit_path or "").strip()
        else None
    )
    if provenance_artifact and explicit_artifact:
        if (
            provenance_artifact["absolute_path"] != explicit_artifact["absolute_path"]
            or _normalize_checksum(provenance_artifact["sha256"])
            != _normalize_checksum(explicit_artifact["sha256"])
        ):
            raise ValueError("error_correction_plan_explicit_provenance_conflict")
    artifact = explicit_artifact or provenance_artifact
    if artifact is None:
        return None

    payload = artifact["data"]
    if payload.get("schema_version") != "error_correction_plan.v1":
        raise ValueError("error_correction_plan_schema_invalid")
    input_binding = payload.get("input_binding")
    inputs = payload.get("inputs")
    if not isinstance(input_binding, dict) or not isinstance(inputs, dict):
        raise ValueError("error_correction_plan_input_binding_missing")
    if (
        input_binding.get("binding_status") != "verified"
        or inputs.get("binding_status") != "verified"
    ):
        raise ValueError("error_correction_plan_input_binding_not_verified")

    expected_target = _normalize_checksum(ctx.get("target_sequence_sha256"))
    expected_primer_set = _normalize_checksum(ctx.get("primer_set_sha256"))
    expected_sequence_scope = str(ctx.get("sequence_scope") or "core_insert")
    if not re.fullmatch(r"[0-9a-f]{64}", expected_target):
        raise ValueError("error_correction_expected_target_sha256_invalid")
    if not re.fullmatch(r"[0-9a-f]{64}", expected_primer_set):
        raise ValueError("error_correction_expected_primer_set_sha256_invalid")
    for section_name, section in (("input_binding", input_binding), ("inputs", inputs)):
        if _normalize_checksum(section.get("sequence_sha256")) != expected_target:
            raise ValueError(
                f"error_correction_target_sha256_conflict:{section_name}"
            )
        if _normalize_checksum(section.get("primer_set_sha256")) != expected_primer_set:
            raise ValueError(
                f"error_correction_primer_set_sha256_conflict:{section_name}"
            )
        try:
            bound_length = int(section.get("length_bp"))
            bound_count = int(section.get("oligo_count"))
        except (TypeError, ValueError):
            raise ValueError(
                f"error_correction_length_or_count_invalid:{section_name}"
            ) from None
        if bound_length != int(ctx.get("design_sequence_length_bp") or 0):
            raise ValueError(f"error_correction_length_conflict:{section_name}")
        if bound_count != int(ctx.get("oligo_count") or 0):
            raise ValueError(f"error_correction_oligo_count_conflict:{section_name}")
        declared_scope = str(section.get("sequence_scope") or "").strip()
        if expected_sequence_scope == "physical_assembly_target":
            if declared_scope != expected_sequence_scope:
                raise ValueError(
                    f"error_correction_sequence_scope_conflict:{section_name}"
                )
        elif declared_scope and declared_scope != expected_sequence_scope:
            raise ValueError(
                f"error_correction_sequence_scope_conflict:{section_name}"
            )
        if expected_sequence_scope == "physical_assembly_target":
            for scope_name in ("assembly_target", "core_insert"):
                declared_scope_payload = section.get(scope_name)
                expected_scope_payload = ctx.get(scope_name)
                if not isinstance(declared_scope_payload, dict) or not isinstance(
                    expected_scope_payload, dict
                ):
                    raise ValueError(
                        f"error_correction_{scope_name}_binding_missing:{section_name}"
                    )
                try:
                    declared_scope_length = int(
                        declared_scope_payload.get("length_bp")
                    )
                    expected_scope_length = int(
                        expected_scope_payload.get("length_bp")
                    )
                except (TypeError, ValueError):
                    raise ValueError(
                        f"error_correction_{scope_name}_length_invalid:{section_name}"
                    ) from None
                if (
                    declared_scope_length != expected_scope_length
                    or _normalize_checksum(
                        declared_scope_payload.get("sequence_sha256")
                    )
                    != _normalize_checksum(
                        expected_scope_payload.get("sequence_sha256")
                    )
                ):
                    raise ValueError(
                        f"error_correction_{scope_name}_binding_conflict:{section_name}"
                    )

    decision = str(payload.get("decision") or "").strip().lower()
    recommended = payload.get("recommended")
    rounds = payload.get("rounds")
    if (
        not isinstance(recommended, bool)
        or not isinstance(rounds, int)
        or isinstance(rounds, bool)
    ):
        raise ValueError("error_correction_plan_decision_invalid")
    if rounds < 0:
        raise ValueError("error_correction_plan_rounds_invalid")
    decision_provenance = payload.get("decision_provenance")
    if (
        not isinstance(decision_provenance, dict)
        or decision_provenance.get("basis")
        not in {"threshold_rule", "forced_override"}
    ):
        raise ValueError("error_correction_plan_decision_provenance_invalid")
    if decision == "recommended":
        if not recommended or rounds < 1 or not isinstance(payload.get("protocol"), dict):
            raise ValueError("error_correction_plan_recommended_decision_inconsistent")
    elif decision == "not_required":
        if recommended or rounds != 0 or payload.get("protocol") is not None:
            raise ValueError("error_correction_plan_not_required_decision_inconsistent")
    else:
        raise ValueError("error_correction_plan_decision_invalid")
    round_assessment = _validated_round_assessment(
        payload,
        recommended=recommended,
        rounds=rounds,
    )

    binding = {
        "status": "verified",
        "assessed": True,
        "artifact": {
            "path": artifact["path"],
            "sha256": artifact["sha256"],
        },
        # Legacy design-to-protocol readers consume this list. Keep the exact
        # same single pointer while exposing the clearer singular field above.
        "correction_plan_artifacts": [
            {
                "path": artifact["path"],
                "sha256": artifact["sha256"],
            }
        ],
        "decision": decision,
        "recommended": recommended,
        "rounds": rounds,
        "round_assessment": round_assessment,
        "protocol_schema": (
            (payload.get("protocol") or {}).get("protocol_schema")
            if recommended
            else None
        ),
        "protocol_productized": bool(
            recommended
            and rounds == 1
            and _is_productized_one_round_correction_protocol(
                payload.get("protocol")
            )
        ),
        "reason": payload.get("reason"),
        "downstream_action": payload.get("downstream_action"),
        "decision_provenance": decision_provenance,
        "input_binding": {
            "target_sequence_sha256": f"sha256:{expected_target}",
            "primer_set_sha256": f"sha256:{expected_primer_set}",
            "length_bp": int(input_binding["length_bp"]),
            "oligo_count": int(input_binding["oligo_count"]),
            "sequence_scope": expected_sequence_scope,
            "assembly_target": ctx.get("assembly_target"),
            "core_insert": ctx.get("core_insert"),
            "binding_status": "verified",
        },
    }
    ctx["error_correction_plan"] = binding
    _set_identity_source(ctx, artifact["path"])
    return binding


def _selected_identity_facts(identity: dict) -> dict:
    if identity.get("schema_version") != "sequence_identity.v3":
        raise ValueError("sequence_identity_provenance_requires_v3")
    selected = identity.get("selected_sequence")
    source = identity.get("source")
    if not isinstance(selected, dict) or not isinstance(source, dict):
        raise ValueError("sequence_identity_v3_missing_selected_or_source")
    status = str(identity.get("selection_status") or "").strip().lower()
    if status not in {"approved", "not_required"}:
        raise ValueError(f"sequence_identity_not_approved:{status or 'missing'}")
    if identity.get("requires_sequence_confirmation") is not False:
        raise ValueError("sequence_identity_confirmation_still_required")
    selected_sha256 = _normalize_checksum(selected.get("sha256"))
    if not re.fullmatch(r"[0-9a-f]{64}", selected_sha256):
        raise ValueError("sequence_identity_selected_sha256_invalid")
    requested_target = str(identity.get("requested_target") or "").strip()
    if not requested_target:
        raise ValueError("sequence_identity_requested_target_missing")
    return {
        "selection_status": status,
        "requested_target": requested_target,
        "selected_sequence_sha256": f"sha256:{selected_sha256}",
        "source_accession": source.get("accession_version") or source.get("accession"),
        "source_database": source.get("database"),
    }


def _optimization_target_binding(data: dict, target_sha256: str) -> dict:
    """Bind the primer target to exactly one optimization output record."""

    if data.get("schema_version") != "dnachisel_optimization.v2":
        raise ValueError("optimization_provenance_requires_dnachisel_v2")
    expected = _normalize_checksum(target_sha256)
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError("primer_target_sha256_missing_or_invalid")

    lineage = data.get("sequence_lineage")
    lineage_records = [
        item for item in lineage if isinstance(item, dict)
    ] if isinstance(lineage, list) else []
    if len(lineage_records) != 1:
        raise ValueError("optimization_output_must_be_single_record")
    matches = [
        item
        for item in lineage_records
        if _normalize_checksum(item.get("output_sequence_sha256")) == expected
    ]
    if len(matches) != 1:
        raise ValueError(
            "optimization_target_output_"
            + ("missing" if not matches else "ambiguous")
        )
    lineage_record = matches[0]

    results = data.get("results")
    result_records = [
        item for item in results if isinstance(item, dict)
    ] if isinstance(results, list) else []
    if len(result_records) != 1:
        raise ValueError("optimization_result_must_be_single_record")
    for field, expected_count in (
        ("total_sequences", 1),
        ("optimized_count", 1),
        ("failed_count", 0),
    ):
        value = data.get(field)
        if value not in (None, ""):
            try:
                observed_count = int(value)
            except (TypeError, ValueError):
                raise ValueError(f"optimization_{field}_invalid") from None
            if observed_count != expected_count:
                raise ValueError(f"optimization_{field}_conflict")
    result_matches = [
        item
        for item in result_records
        if _normalize_checksum(item.get("output_sequence_sha256")) == expected
    ]
    if len(result_matches) != 1:
        raise ValueError(
            "optimization_result_output_"
            + ("missing" if not result_matches else "ambiguous")
        )
    result = result_matches[0]
    optimized_sequence = _normalize_sequence(result.get("optimized_sequence"))
    if not optimized_sequence:
        raise ValueError("optimization_result_sequence_missing")
    if _normalize_checksum(_sequence_checksum(optimized_sequence)) != expected:
        raise ValueError("optimization_result_sequence_sha256_conflict")
    if result.get("constraints_passed") is not True:
        raise ValueError("optimization_result_constraints_not_passed")
    for field in ("source_sequence_sha256", "input_sequence_sha256"):
        lineage_value = _normalize_checksum(lineage_record.get(field))
        result_value = _normalize_checksum(result.get(field))
        if not lineage_value or not result_value or lineage_value != result_value:
            raise ValueError(f"optimization_{field}_lineage_conflict")

    explicit_host = data.get("organism") or data.get("host")
    host_source = str(data.get("organism_source") or "").strip()
    return {
        "target_sequence_sha256": f"sha256:{expected}",
        "expression_host": (
            _normalize_host(str(explicit_host))
            if str(explicit_host or "").strip() and host_source == "explicit_cli"
            else None
        ),
        "expression_host_source": host_source or None,
        "lineage_record": lineage_record,
        "result": result,
        "identity_binding": data.get("identity_binding")
        if isinstance(data.get("identity_binding"), dict)
        else {},
    }


def _bind_vector_homology_provenance(
    ctx: dict,
    design: dict,
    *,
    workspace_root: str,
    oligos: list[dict],
    primer_set_sha256: str,
) -> dict | None:
    """Verify an optional vector-junction pointer against the actual order set."""

    provenance = design.get("provenance")
    provenance = provenance if isinstance(provenance, dict) else {}
    artifact = _resolve_provenance_artifact(
        provenance.get("vector_homology_junction"),
        workspace_root=workspace_root,
        role="vector_homology_junction",
    )
    if artifact is None:
        return None
    payload = artifact["data"]
    junction_schema = str(payload.get("schema_version") or "").strip()
    if junction_schema not in {
        "vector_homology_junction.v1",
        "vector_homology_junction.v2",
    }:
        raise ValueError("vector_homology_junction_schema_invalid")
    vector = payload.get("vector")
    arms = payload.get("homology_arms")
    primer_binding = payload.get("primer_binding")
    if not all(isinstance(value, dict) for value in (vector, arms, primer_binding)):
        raise ValueError("vector_homology_junction_required_sections_missing")
    vector_name = str(vector.get("name") or "").strip()
    try:
        vector_length = int(vector.get("length_bp"))
    except (TypeError, ValueError):
        raise ValueError("vector_homology_junction_vector_length_invalid") from None
    if not vector_name or vector_length <= 0:
        raise ValueError("vector_homology_junction_vector_identity_invalid")
    vector_sequence = _normalize_sequence(vector.get("sequence"))
    if len(vector_sequence) != vector_length:
        raise ValueError("vector_homology_junction_vector_length_conflict")
    if _normalize_checksum(vector.get("sequence_sha256")) != _normalize_checksum(
        _sequence_checksum(vector_sequence)
    ):
        raise ValueError("vector_homology_junction_vector_sha256_conflict")

    if len(oligos) < 2:
        raise ValueError("vector_homology_junction_requires_distinct_terminal_primers")
    first_oligo = oligos[0]
    last_oligo = oligos[-1]
    first_binding = primer_binding.get("first")
    last_binding = primer_binding.get("last")
    if not isinstance(first_binding, dict) or not isinstance(last_binding, dict):
        raise ValueError("vector_homology_junction_primer_binding_missing")
    expected_binding_mode = (
        "target_encoded"
        if junction_schema == "vector_homology_junction.v2"
        else "terminal_tails"
    )
    declared_binding_mode = str(primer_binding.get("mode") or "").strip()
    if (
        junction_schema == "vector_homology_junction.v2"
        and declared_binding_mode != expected_binding_mode
    ) or (
        junction_schema == "vector_homology_junction.v1"
        and declared_binding_mode not in {"", expected_binding_mode}
    ):
        raise ValueError("vector_homology_junction_binding_mode_invalid")
    expected_primer_set = _normalize_checksum(primer_set_sha256)
    if _normalize_checksum(primer_binding.get("primer_set_sha256")) != expected_primer_set:
        raise ValueError("vector_homology_junction_primer_set_sha256_conflict")
    terminal_pairs = (
        ("first", first_binding, first_oligo),
        ("last", last_binding, last_oligo),
    )
    for label, binding, oligo in terminal_pairs:
        actual_name = str(oligo.get("name") or "")
        actual_sha = _normalize_checksum(
            _sequence_checksum(_normalize_sequence(oligo.get("sequence")))
        )
        if str(binding.get("name") or "") != actual_name:
            raise ValueError(f"vector_homology_junction_{label}_primer_name_conflict")
        if _normalize_checksum(binding.get("sequence_sha256")) != actual_sha:
            raise ValueError(f"vector_homology_junction_{label}_primer_sha256_conflict")

    left = arms.get("left")
    right = arms.get("right")
    if not isinstance(left, dict) or not isinstance(right, dict):
        raise ValueError("vector_homology_junction_arms_missing")
    left_sequence = _normalize_sequence(left.get("sequence"))
    right_sequence = _normalize_sequence(right.get("sequence"))
    for label, arm, sequence in (
        ("left", left, left_sequence),
        ("right", right, right_sequence),
    ):
        try:
            declared_length = int(arm.get("length_bp"))
        except (TypeError, ValueError):
            raise ValueError(f"vector_homology_junction_{label}_arm_length_invalid") from None
        if not 15 <= declared_length <= 20 or declared_length != len(sequence):
            raise ValueError(f"vector_homology_junction_{label}_arm_length_conflict")
        if _normalize_checksum(arm.get("sequence_sha256")) != _normalize_checksum(
            _sequence_checksum(sequence)
        ):
            raise ValueError(f"vector_homology_junction_{label}_arm_sha256_conflict")
    if str(left.get("primer_name") or "") != str(first_oligo.get("name") or ""):
        raise ValueError("vector_homology_junction_left_primer_name_conflict")
    if str(right.get("primer_name") or "") != str(last_oligo.get("name") or ""):
        raise ValueError("vector_homology_junction_right_primer_name_conflict")
    if _oligo_direction(first_oligo) != "F" or _oligo_direction(last_oligo) != "R":
        raise ValueError("vector_homology_junction_terminal_primer_direction_conflict")
    right_tail = _reverse_complement(right_sequence)
    if junction_schema == "vector_homology_junction.v1":
        if not _normalize_sequence(first_oligo.get("sequence")).startswith(
            left_sequence
        ):
            raise ValueError("vector_homology_junction_left_tail_conflict")
        if not _normalize_sequence(last_oligo.get("sequence")).startswith(right_tail):
            raise ValueError("vector_homology_junction_right_tail_conflict")
        for label, oligo, expected_tail in (
            ("first", first_oligo, left_sequence),
            ("last", last_oligo, right_tail),
        ):
            declared_tail = _normalize_sequence(oligo.get("five_prime_tail"))
            annealing = _normalize_sequence(oligo.get("annealing_sequence"))
            full_sequence = _normalize_sequence(oligo.get("sequence"))
            if declared_tail != expected_tail:
                raise ValueError(
                    f"vector_homology_junction_{label}_declared_tail_conflict"
                )
            if not annealing or full_sequence != declared_tail + annealing:
                raise ValueError(
                    f"vector_homology_junction_{label}_annealing_sequence_conflict"
                )
    else:
        if any(
            _normalize_sequence(oligo.get("five_prime_tail")) for oligo in oligos
        ):
            raise ValueError("vector_homology_junction_v2_forbids_primer_tails")
        for oligo in oligos:
            full_sequence = _normalize_sequence(oligo.get("sequence"))
            annealing = _normalize_sequence(oligo.get("annealing_sequence"))
            if annealing and annealing != full_sequence:
                raise ValueError(
                    "vector_homology_junction_v2_annealing_sequence_conflict"
                )
        if not _normalize_sequence(first_oligo.get("sequence")).startswith(
            left_sequence
        ):
            raise ValueError("vector_homology_junction_v2_left_target_conflict")
        if not _normalize_sequence(last_oligo.get("sequence")).startswith(right_tail):
            raise ValueError("vector_homology_junction_v2_right_target_conflict")

        design_target = design.get("assembly_target")
        design_core = design.get("core_insert")
        junction_target = payload.get("assembly_target")
        if not all(
            isinstance(value, dict)
            for value in (design_target, design_core, junction_target)
        ):
            raise ValueError("vector_homology_junction_v2_sequence_scopes_missing")
        target_hash = _normalize_checksum(design_target.get("sequence_sha256"))
        core_hash = _normalize_checksum(design_core.get("sequence_sha256"))
        if (
            design_target.get("scope") != "expected_post_pcr_insert"
            or design_target.get("encoding_mode") != "target_encoded_homology"
            or junction_target.get("scope") != "expected_post_pcr_insert"
            or junction_target.get("encoding_mode")
            != "target_encoded_homology"
            or _normalize_checksum(junction_target.get("sequence_sha256"))
            != target_hash
            or _normalize_checksum(primer_binding.get("assembly_target_sha256"))
            != target_hash
            or _normalize_checksum(primer_binding.get("core_insert_sha256"))
            != core_hash
        ):
            raise ValueError("vector_homology_junction_v2_scope_binding_conflict")
        try:
            design_target_length = int(design_target.get("length_bp"))
            junction_target_length = int(junction_target.get("length_bp"))
            junction_core_start = int(junction_target.get("core_start_0_based"))
            junction_core_end = int(junction_target.get("core_end_0_based"))
            design_core_start = int(design_core.get("target_start_0_based"))
            design_core_end = int(design_core.get("target_end_0_based"))
        except (TypeError, ValueError):
            raise ValueError(
                "vector_homology_junction_v2_target_length_invalid"
            ) from None
        junction_target_sequence = _normalize_sequence(
            junction_target.get("sequence")
        )
        if (
            design_target_length <= 0
            or junction_target_length != design_target_length
            or len(junction_target_sequence) != junction_target_length
            or _normalize_checksum(_sequence_checksum(junction_target_sequence))
            != target_hash
            or junction_core_start != design_core_start
            or junction_core_end != design_core_end
            or junction_target.get("composition") != design_target.get("composition")
        ):
            raise ValueError("vector_homology_junction_v2_target_length_conflict")

    binding = {
        "path": artifact["path"],
        "sha256": artifact["sha256"],
        "schema_version": junction_schema,
        "binding_mode": expected_binding_mode,
        "vector_name": vector_name,
        "vector_length_bp": vector_length,
        "left_arm": left_sequence,
        "right_arm": right_sequence,
        "left_tail": left_sequence if junction_schema.endswith(".v1") else None,
        "right_tail": right_tail if junction_schema.endswith(".v1") else None,
        "assembly_target": (
            design.get("assembly_target")
            if junction_schema.endswith(".v2")
            else None
        ),
        "core_insert": (
            design.get("core_insert") if junction_schema.endswith(".v2") else None
        ),
        "expected_post_pcr_insert": payload.get("expected_post_pcr_insert"),
    }
    ctx["vector_name"] = vector_name
    ctx["vector_length_bp"] = vector_length
    ctx["vector_homology_junction"] = binding
    _set_identity_source(ctx, artifact["path"])
    return binding


def _core_oligos_for_reconstruction(
    oligos: list[dict],
    vector_binding: dict | None,
    *,
    primer_schema: str,
) -> list[dict]:
    core_oligos = [dict(oligo) for oligo in oligos]
    if primer_schema == "primerize_pca.v2":
        if not vector_binding or vector_binding.get("binding_mode") != "target_encoded":
            raise ValueError("primerize_pca_v2_requires_target_encoded_junction")
        for oligo in core_oligos:
            full_sequence = _normalize_sequence(oligo.get("sequence"))
            if _normalize_sequence(oligo.get("five_prime_tail")):
                raise ValueError("primerize_pca_v2_forbids_primer_tails")
            annealing = _normalize_sequence(oligo.get("annealing_sequence"))
            if annealing and annealing != full_sequence:
                raise ValueError(
                    "primerize_pca_v2_annealing_sequence_must_equal_full_sequence"
                )
        return core_oligos
    if vector_binding and vector_binding.get("binding_mode") == "target_encoded":
        raise ValueError("target_encoded_junction_requires_primerize_pca_v2")
    for oligo in core_oligos:
        annealing = _normalize_sequence(oligo.get("annealing_sequence"))
        if not annealing:
            continue
        tail = _normalize_sequence(oligo.get("five_prime_tail"))
        full_sequence = _normalize_sequence(oligo.get("sequence"))
        if full_sequence != tail + annealing:
            raise ValueError("primer_declared_tail_annealing_sequence_conflict")
        oligo["sequence"] = annealing
    if vector_binding:
        if not _normalize_sequence(core_oligos[0].get("annealing_sequence")):
            raise ValueError("vector_first_primer_annealing_sequence_missing")
        if not _normalize_sequence(core_oligos[-1].get("annealing_sequence")):
            raise ValueError("vector_last_primer_annealing_sequence_missing")
    return core_oligos


def _contract_int(value: object, *, error: str, allow_zero: bool = False) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise ValueError(error) from None
    if parsed < 0 or (parsed == 0 and not allow_zero):
        raise ValueError(error)
    return parsed


def _validated_primer_sequence_scopes(
    design: dict,
    *,
    reconstructed_sequence: str,
    target_length: int,
    target_checksum: str,
    vector_binding: dict | None,
) -> dict:
    """Return separately bound physical-target and biological-core identities."""

    schema = str(design.get("schema_version") or "").strip()
    if schema != "primerize_pca.v2":
        return {
            "primer_schema_version": schema or None,
            "sequence_scope": "core_insert",
            "assembly_target": {
                "scope": "core_insert",
                "encoding_mode": "identity_target",
                "length_bp": target_length,
                "sequence_sha256": target_checksum,
                "composition": {"order": ["core_insert"]},
            },
            "core_insert": {
                "scope": "approved_optimized_core_insert",
                "length_bp": target_length,
                "sequence_sha256": target_checksum,
                "target_start_0_based": 0,
                "target_end_0_based": target_length,
            },
        }

    if str(design.get("assembly_mode") or "").strip() != "vector_cloning":
        raise ValueError("primerize_pca_v2_assembly_mode_invalid")
    if not vector_binding or vector_binding.get("binding_mode") != "target_encoded":
        raise ValueError("primerize_pca_v2_requires_target_encoded_junction")
    assembly_target = design.get("assembly_target")
    core_insert = design.get("core_insert")
    if not isinstance(assembly_target, dict) or not isinstance(core_insert, dict):
        raise ValueError("primerize_pca_v2_sequence_scopes_missing")
    assembly_length = _contract_int(
        assembly_target.get("length_bp"),
        error="primerize_pca_v2_assembly_target_length_invalid",
    )
    assembly_hash = str(assembly_target.get("sequence_sha256") or "")
    observed_hash = _sequence_checksum(reconstructed_sequence)
    if (
        assembly_target.get("scope") != "expected_post_pcr_insert"
        or assembly_target.get("encoding_mode") != "target_encoded_homology"
        or assembly_length != target_length
        or assembly_length != len(reconstructed_sequence)
        or _normalize_checksum(assembly_hash) != _normalize_checksum(target_checksum)
        or _normalize_checksum(assembly_hash) != _normalize_checksum(observed_hash)
    ):
        raise ValueError("primerize_pca_v2_assembly_target_binding_conflict")

    core_length = _contract_int(
        core_insert.get("length_bp"),
        error="primerize_pca_v2_core_insert_length_invalid",
    )
    core_start = _contract_int(
        core_insert.get("target_start_0_based"),
        error="primerize_pca_v2_core_interval_invalid",
        allow_zero=True,
    )
    core_end = _contract_int(
        core_insert.get("target_end_0_based"),
        error="primerize_pca_v2_core_interval_invalid",
    )
    core_hash = str(core_insert.get("sequence_sha256") or "")
    if (
        core_start >= core_end
        or core_end > assembly_length
        or core_end - core_start != core_length
    ):
        raise ValueError("primerize_pca_v2_core_interval_conflict")
    observed_core = reconstructed_sequence[core_start:core_end]
    if _normalize_checksum(core_hash) != _normalize_checksum(
        _sequence_checksum(observed_core)
    ):
        raise ValueError("primerize_pca_v2_core_insert_sha256_conflict")

    left_arm = str(vector_binding.get("left_arm") or "")
    right_arm = str(vector_binding.get("right_arm") or "")
    if (
        not left_arm
        or not right_arm
        or core_start != len(left_arm)
        or core_end != assembly_length - len(right_arm)
        or not reconstructed_sequence.startswith(left_arm)
        or not reconstructed_sequence.endswith(right_arm)
    ):
        raise ValueError("primerize_pca_v2_homology_arm_interval_conflict")

    composition = assembly_target.get("composition")
    composition = composition if isinstance(composition, dict) else {}
    if composition.get("order") != [
        "left_homology_arm",
        "core_insert",
        "right_homology_arm",
    ]:
        raise ValueError("primerize_pca_v2_composition_order_invalid")
    for field, sequence in (
        ("left_homology_arm_sha256", left_arm),
        ("core_insert_sha256", observed_core),
        ("right_homology_arm_sha256", right_arm),
    ):
        if _normalize_checksum(composition.get(field)) != _normalize_checksum(
            _sequence_checksum(sequence)
        ):
            raise ValueError(f"primerize_pca_v2_composition_{field}_conflict")

    return {
        "primer_schema_version": schema,
        "sequence_scope": "physical_assembly_target",
        "assembly_target": {
            "scope": "expected_post_pcr_insert",
            "encoding_mode": "target_encoded_homology",
            "length_bp": assembly_length,
            "sequence_sha256": assembly_hash,
            "composition": composition,
        },
        "core_insert": {
            "scope": str(
                core_insert.get("scope") or "approved_optimized_core_insert"
            ),
            "length_bp": core_length,
            "sequence_sha256": core_hash,
            "target_start_0_based": core_start,
            "target_end_0_based": core_end,
        },
    }


def _bind_primer_provenance(
    ctx: dict,
    design: dict,
    *,
    workspace_root: str,
    target_sha256: str,
    vector_binding: dict | None = None,
) -> dict:
    """Materialize only explicitly hash-bound upstream pointers from primer JSON."""

    provenance = design.get("provenance")
    provenance = provenance if isinstance(provenance, dict) else {}
    identity_artifact = _resolve_provenance_artifact(
        provenance.get("sequence_identity"),
        workspace_root=workspace_root,
        role="sequence_identity",
    )
    approval_artifact = _resolve_provenance_artifact(
        provenance.get("sequence_identity_approval"),
        workspace_root=workspace_root,
        role="sequence_identity_approval",
    )
    optimization_artifact = _resolve_provenance_artifact(
        provenance.get("optimization_report"),
        workspace_root=workspace_root,
        role="optimization_report",
    )

    result = {
        "status": "missing",
        "sequence_identity": None,
        "sequence_identity_approval": None,
        "optimization_report": None,
        "vector_homology_junction": (
            {
                "path": vector_binding["path"],
                "sha256": vector_binding["sha256"],
                "vector_name": vector_binding["vector_name"],
                "vector_length_bp": vector_binding["vector_length_bp"],
            }
            if vector_binding
            else None
        ),
        "warnings": [],
    }
    identity_facts: dict = {}
    if identity_artifact:
        identity_facts = _selected_identity_facts(identity_artifact["data"])
        ctx["accession"] = identity_facts["source_accession"]
        ctx["gene_id"] = _first_nonempty(
            ctx.get("gene_id"), identity_facts["requested_target"]
        )
        ctx["gene_slug"] = _first_nonempty(
            ctx.get("gene_slug"), _slug(identity_facts["requested_target"])
        )
        ctx["source_description"] = (
            f"{identity_facts.get('source_database') or 'sequence source'} "
            f"{identity_facts.get('source_accession') or ''}"
        ).strip()
        ctx["identity_confidence"] = "approved"
        _set_identity_source(ctx, identity_artifact["path"])
        result["sequence_identity"] = {
            "path": identity_artifact["path"],
            "sha256": identity_artifact["sha256"],
            **identity_facts,
        }

    if approval_artifact:
        if not identity_artifact:
            raise ValueError("approval_receipt_without_sequence_identity")
        receipt = approval_artifact["data"]
        approved_pointer = receipt.get("approved_identity")
        approved_pointer = approved_pointer if isinstance(approved_pointer, dict) else {}
        if (
            receipt.get("schema_version")
            != "sequence_identity_approval_receipt.v1"
            or receipt.get("decision") != "approved"
            or receipt.get("review_type") != "sequence_selection"
        ):
            raise ValueError("sequence_identity_approval_receipt_invalid")
        if _normalize_checksum(approved_pointer.get("sha256")) != _normalize_checksum(
            identity_artifact["sha256"]
        ):
            raise ValueError("sequence_identity_approval_receipt_hash_conflict")
        receipt_identity = _resolve_provenance_artifact(
            approved_pointer,
            workspace_root=workspace_root,
            role="approval_receipt_approved_identity",
        )
        if (
            receipt_identity is None
            or receipt_identity["absolute_path"] != identity_artifact["absolute_path"]
        ):
            raise ValueError("sequence_identity_approval_receipt_path_conflict")
        if _normalize_checksum(receipt.get("selected_sequence_sha256")) != _normalize_checksum(
            identity_facts.get("selected_sequence_sha256")
        ):
            raise ValueError("sequence_identity_approval_receipt_sequence_conflict")
        if str(receipt.get("requested_target") or "").strip() != identity_facts.get(
            "requested_target"
        ):
            raise ValueError("sequence_identity_approval_receipt_target_conflict")
        if str(receipt.get("source_accession") or "").strip() != str(
            identity_facts.get("source_accession") or ""
        ).strip():
            raise ValueError("sequence_identity_approval_receipt_accession_conflict")
        result["sequence_identity_approval"] = {
            "path": approval_artifact["path"],
            "sha256": approval_artifact["sha256"],
        }
    elif identity_facts.get("selection_status") == "approved":
        result["warnings"].append("approved identity receipt is missing")

    if optimization_artifact:
        opt = _optimization_target_binding(
            optimization_artifact["data"], target_sha256
        )
        binding = opt["identity_binding"]
        if identity_artifact:
            if _normalize_checksum(binding.get("identity_artifact_sha256")) != _normalize_checksum(
                identity_artifact["sha256"]
            ):
                raise ValueError("optimization_identity_artifact_sha256_conflict")
            if _normalize_checksum(binding.get("selected_sequence_sha256")) != _normalize_checksum(
                identity_facts.get("selected_sequence_sha256")
            ):
                raise ValueError("optimization_identity_sequence_sha256_conflict")
            lineage_record = opt["lineage_record"]
            if _normalize_checksum(
                lineage_record.get("source_sequence_sha256")
            ) != _normalize_checksum(identity_facts.get("selected_sequence_sha256")):
                raise ValueError("optimization_lineage_source_sha256_conflict")
            declared_lineage_identity = _normalize_checksum(
                lineage_record.get("identity_selected_sequence_sha256")
            )
            if (
                declared_lineage_identity
                and declared_lineage_identity
                != _normalize_checksum(identity_facts.get("selected_sequence_sha256"))
            ):
                raise ValueError("optimization_lineage_identity_sha256_conflict")
        elif binding or _normalize_checksum(
            opt["lineage_record"].get("identity_selected_sequence_sha256")
        ):
            raise ValueError(
                "optimization_identity_binding_requires_explicit_primer_identity_pointer"
            )
        result_record = opt["result"]
        if opt["expression_host"]:
            ctx["expression_host"] = opt["expression_host"]
            ctx["organism"] = opt["expression_host"]
        ctx["optimized_gc"] = result_record.get("gc_content")
        ctx["gc_min"] = optimization_artifact["data"].get("gc_min")
        ctx["gc_max"] = optimization_artifact["data"].get("gc_max")
        ctx["constraints_passed"] = result_record.get("constraints_passed")
        _set_identity_source(ctx, optimization_artifact["path"])
        result["optimization_report"] = {
            "path": optimization_artifact["path"],
            "sha256": optimization_artifact["sha256"],
            "target_sequence_sha256": opt["target_sequence_sha256"],
            "expression_host": opt["expression_host"],
            "expression_host_source": opt["expression_host_source"],
        }
        if not opt["expression_host"]:
            result["warnings"].append(
                "optimization report does not declare an expression host"
            )
        ctx["optimization_report_path"] = optimization_artifact["path"]
        ctx["optimization_report_sha256"] = optimization_artifact["sha256"]

    has_required_receipt = (
        not identity_facts
        or identity_facts.get("selection_status") == "not_required"
        or approval_artifact is not None
    )
    if identity_artifact and optimization_artifact and has_required_receipt:
        result["status"] = "verified"
    elif identity_artifact or optimization_artifact:
        result["status"] = "incomplete"
    ctx["authoritative_provenance"] = result
    return result


def _bind_input_design(
    ctx: dict,
    input_path: str,
    oligos: list[dict],
    *,
    workspace_root: str | None = None,
    error_correction_plan_path: str = "",
) -> dict:
    """Bind the exact ordering input to its target and primer-set identity."""

    computed_set_hash = _oligo_set_checksum(oligos)
    order_sequence_list_hash = _order_sequence_list_checksum(oligos)
    if os.path.splitext(input_path)[1].lower() != ".json":
        binding = {
            "status": "inferred",
            "primer_set_sha256": computed_set_hash,
            "order_sequence_list_sha256": order_sequence_list_hash,
            "warnings": ["CSV input has no embedded target identity"],
        }
        ctx["primer_set_binding"] = binding
        ctx["primer_set_sha256"] = computed_set_hash
        ctx["order_sequence_list_sha256"] = order_sequence_list_hash
        return binding

    input_abs = os.path.realpath(os.path.abspath(input_path))
    if workspace_root:
        root_abs = os.path.realpath(os.path.abspath(workspace_root))
        try:
            inside_workspace = os.path.commonpath([input_abs, root_abs]) == root_abs
        except ValueError:
            inside_workspace = False
        if not inside_workspace:
            raise ValueError(
                "primer_design_path_escape:ordering input must be inside the declared workspace"
            )
        ctx["primer_design_path"] = os.path.relpath(input_abs, root_abs)
    else:
        ctx["primer_design_path"] = input_abs
    data = _strict_json_load(input_abs)
    ctx["primer_design_sha256"] = _file_checksum(input_abs)
    design_schema = str(data.get("schema_version") or "").strip()
    if design_schema.startswith("primerize_pca.") and design_schema not in {
        "primerize_pca.v1",
        "primerize_pca.v2",
    }:
        raise ValueError(f"unsupported_primerize_schema:{design_schema}")
    primer_contract_status = "legacy"
    if data.get("schema_version") in {"primerize_pca.v1", "primerize_pca.v2"}:
        if data.get("success") is not True:
            raise ValueError("primer_design_not_successful")
        declared_input_binding = data.get("input_binding")
        declared_input_binding = (
            declared_input_binding
            if isinstance(declared_input_binding, dict)
            else {}
        )
        if declared_input_binding.get("status") != "verified":
            primer_contract_status = "incomplete_input_binding"
        else:
            primer_contract_status = "pending_reconstruction_check"
    declared_set_hash = data.get("primer_set_sha256")
    if declared_set_hash and _normalize_checksum(declared_set_hash) != _normalize_checksum(computed_set_hash):
        raise ValueError(
            "primer_set_sha256_conflict:"
            f"expected_{_normalize_checksum(declared_set_hash)}:"
            f"observed_{_normalize_checksum(computed_set_hash)}"
        )

    vector_binding = _bind_vector_homology_provenance(
        ctx,
        data,
        workspace_root=workspace_root or os.path.dirname(input_abs) or ".",
        oligos=oligos,
        primer_set_sha256=computed_set_hash,
    )

    length_value = data.get("gene_length")
    try:
        target_length = int(length_value) if length_value not in (None, "") else 0
    except (TypeError, ValueError):
        raise ValueError(f"invalid_primer_design_gene_length:{length_value}") from None
    target_checksum = data.get("sequence_checksum") or data.get("input_sequence_sha256")
    reconstruction = _reconstruct_target(
        _core_oligos_for_reconstruction(
            oligos,
            vector_binding,
            primer_schema=str(data.get("schema_version") or ""),
        ),
        expected_length=target_length,
    )
    if reconstruction["status"] == "conflict":
        raise ValueError(f"primer_target_reconstruction_conflict:{reconstruction['reason']}")
    if target_checksum and reconstruction["status"] == "verified":
        observed_target_hash = _sequence_checksum(reconstruction["sequence"])
        if _normalize_checksum(target_checksum) != _normalize_checksum(observed_target_hash):
            raise ValueError(
                "primer_target_sha256_conflict:"
                f"expected_{_normalize_checksum(target_checksum)}:"
                f"observed_{_normalize_checksum(observed_target_hash)}"
            )
        if vector_binding:
            post_pcr = vector_binding.get("expected_post_pcr_insert")
            if not isinstance(post_pcr, dict):
                raise ValueError("vector_homology_junction_post_pcr_insert_missing")
            expected_insert = reconstruction["sequence"]
            if vector_binding.get("binding_mode") == "terminal_tails":
                expected_insert = (
                    str(vector_binding["left_tail"])
                    + reconstruction["sequence"]
                    + _reverse_complement(str(vector_binding["right_tail"]))
                )
            try:
                expected_insert_length = int(post_pcr.get("length_bp"))
            except (TypeError, ValueError):
                raise ValueError(
                    "vector_homology_junction_post_pcr_length_invalid"
                ) from None
            if expected_insert_length != len(expected_insert):
                raise ValueError("vector_homology_junction_post_pcr_length_conflict")
            if _normalize_checksum(post_pcr.get("sequence_sha256")) != _normalize_checksum(
                _sequence_checksum(expected_insert)
            ):
                raise ValueError("vector_homology_junction_post_pcr_sha256_conflict")

    sequence_scopes = _validated_primer_sequence_scopes(
        data,
        reconstructed_sequence=str(reconstruction.get("sequence") or ""),
        target_length=target_length,
        target_checksum=str(target_checksum or ""),
        vector_binding=vector_binding,
    )

    if data.get("schema_version") in {"primerize_pca.v1", "primerize_pca.v2"}:
        declared_reconstruction = data.get("sequence_reconstruction")
        declared_reconstruction = (
            declared_reconstruction
            if isinstance(declared_reconstruction, dict)
            else {}
        )
        declared_reconstruction_hash = _normalize_checksum(
            declared_reconstruction.get("sha256")
        )
        try:
            declared_reconstruction_length = int(
                declared_reconstruction.get("length") or 0
            )
        except (TypeError, ValueError):
            declared_reconstruction_length = 0
        observed_reconstruction_hash = _normalize_checksum(
            _sequence_checksum(reconstruction.get("sequence") or "")
        )
        if (
            declared_reconstruction.get("status") != "verified"
            or reconstruction.get("status") != "verified"
            or declared_reconstruction_hash != observed_reconstruction_hash
            or declared_reconstruction_length != len(reconstruction.get("sequence") or "")
        ):
            primer_contract_status = "incomplete_reconstruction_binding"
        elif primer_contract_status == "pending_reconstruction_check":
            primer_contract_status = "verified"

    warnings: list[str] = []
    verified = bool(
        declared_set_hash
        and target_checksum
        and reconstruction["status"] == "verified"
        and primer_contract_status == "verified"
    )
    if not declared_set_hash:
        warnings.append("legacy primer design hash inferred from actual order input")
    if not target_checksum or reconstruction["status"] != "verified":
        warnings.append("target sequence identity is not fully verifiable from legacy design")
    if primer_contract_status != "verified":
        warnings.append(
            "primer design contract is incomplete: " + primer_contract_status
        )
    binding = {
        "status": "verified" if verified else "inferred",
        "primer_set_sha256": computed_set_hash,
        "order_sequence_list_sha256": order_sequence_list_hash,
        "declared_primer_set_sha256": declared_set_hash,
        "target_length_bp": target_length or None,
        "target_sequence_sha256": target_checksum,
        "sequence_scope": sequence_scopes["sequence_scope"],
        "assembly_target": sequence_scopes["assembly_target"],
        "core_insert": sequence_scopes["core_insert"],
        "primer_schema_version": sequence_scopes["primer_schema_version"],
        "reconstruction_status": reconstruction["status"],
        "primer_contract_status": primer_contract_status,
        "warnings": warnings,
    }
    ctx["primer_set_binding"] = binding
    ctx["primer_set_sha256"] = computed_set_hash
    ctx["order_sequence_list_sha256"] = order_sequence_list_hash
    ctx["target_sequence_sha256"] = target_checksum
    ctx["sequence_scope"] = sequence_scopes["sequence_scope"]
    ctx["assembly_target"] = sequence_scopes["assembly_target"]
    ctx["core_insert"] = sequence_scopes["core_insert"]
    ctx["primer_schema_version"] = sequence_scopes["primer_schema_version"]
    if target_length:
        ctx["design_sequence_length_bp"] = target_length
    ctx["gene_slug"] = _first_nonempty(data.get("gene_slug"), ctx.get("gene_slug"))
    ctx["gene_id"] = _first_nonempty(data.get("gene_id"), ctx.get("gene_id"))
    construct_intent = data.get("construct_intent")
    construct_intent = construct_intent if isinstance(construct_intent, dict) else {}
    declared_modes = [
        _normalize_assembly_mode(value)
        for value in (data.get("assembly_mode"), construct_intent.get("mode"))
        if not _is_placeholder(value)
    ]
    if len(set(declared_modes)) > 1:
        raise ValueError(
            "assembly_mode_conflict: assembly_mode and construct_intent.mode disagree"
        )
    ctx["assembly_mode"] = declared_modes[0] if declared_modes else None
    declared_strategies = [
        _normalize_assembly_strategy(data.get(field))
        for field in ("assembly_method", "strategy")
        if not _is_placeholder(data.get(field))
    ]
    if len(set(declared_strategies)) > 1:
        raise ValueError(
            "assembly_strategy_conflict: assembly_method and strategy disagree"
        )
    ctx["assembly_strategy"] = declared_strategies[0] if declared_strategies else None
    provenance_binding = _bind_primer_provenance(
        ctx,
        data,
        workspace_root=workspace_root or os.path.dirname(input_abs) or ".",
        target_sha256=str(
            (sequence_scopes.get("core_insert") or {}).get("sequence_sha256")
            or target_checksum
            or ""
        ),
        vector_binding=vector_binding,
    )
    binding["provenance_status"] = provenance_binding["status"]
    binding["provenance_warnings"] = provenance_binding["warnings"]
    correction_binding = _bind_error_correction_plan(
        ctx,
        data,
        workspace_root=workspace_root or os.path.dirname(input_abs) or ".",
        explicit_path=error_correction_plan_path,
    )
    binding["error_correction_status"] = (
        correction_binding["status"] if correction_binding else "missing"
    )
    return binding


# ---------------------------------------------------------------------------
# Order file writers
# ---------------------------------------------------------------------------

def write_csv(oligos: list, output_path: str, scale: str, purification: str,
              amount_nmol: int) -> None:
    """Write order file as CSV."""
    with open(output_path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["Name", "Sequence", "Length", "Tm", "GC%", "Scale",
                         "Purification", "Amount(nmol)"])
        for o in oligos:
            gc_pct = round(o.get("gc", 0) * 100, 1) if o.get("gc", 0) <= 1 else round(o.get("gc", 0), 1)
            writer.writerow([
                o.get("name", ""),
                o.get("sequence", ""),
                o.get("length", len(o.get("sequence", ""))),
                o.get("tm", ""),
                gc_pct,
                scale,
                purification,
                amount_nmol,
            ])


def write_xlsx(oligos: list, output_path: str, scale: str, purification: str,
               amount_nmol: int) -> str:
    """Write order file as Excel."""
    try:
        import openpyxl
    except ImportError:
        csv_path = output_path.rsplit(".", 1)[0] + ".csv"
        write_csv(oligos, csv_path, scale, purification, amount_nmol)
        return csv_path

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Oligo Order"

    headers = ["Name", "Sequence", "Length", "Tm", "GC%", "Scale",
               "Purification", "Amount(nmol)"]
    ws.append(headers)

    for o in oligos:
        gc_pct = round(o.get("gc", 0) * 100, 1) if o.get("gc", 0) <= 1 else round(o.get("gc", 0), 1)
        ws.append([
            o.get("name", ""),
            o.get("sequence", ""),
            o.get("length", len(o.get("sequence", ""))),
            o.get("tm", ""),
            gc_pct,
            scale,
            purification,
            amount_nmol,
        ])

    wb.save(output_path)
    return output_path


# ---------------------------------------------------------------------------
# Workspace context collector
# ---------------------------------------------------------------------------

def _find_file(workspace: str, *candidates: str) -> str | None:
    """Return one legacy hint path; never use this result as provenance."""
    for name in candidates:
        path = os.path.join(workspace, name)
        if os.path.isfile(path):
            return path
    # Glob fallback for any match
    for pattern in candidates:
        matches = sorted(glob.glob(os.path.join(workspace, pattern)))
        if matches:
            return matches[-1]  # deterministic lexical hint, not "newest"
    return None


def _slug(value: str | None) -> str:
    """Return a stable lowercase artifact slug, or empty string for unusable values."""

    if value is None:
        return ""
    safe = re.sub(r"[^A-Za-z0-9]+", "_", str(value).strip().lower())
    safe = re.sub(r"_+", "_", safe).strip("_")
    return safe


_PLACEHOLDER_SLUGS = {"", "gene", "unknown", "unknown_gene", "none", "none_gene", "null"}


def _is_placeholder(value: object) -> bool:
    return _slug(str(value) if value is not None else "") in _PLACEHOLDER_SLUGS


def _first_nonempty(*values: object) -> str | None:
    for value in values:
        if value is None:
            continue
        text = str(value).strip()
        if text and not _is_placeholder(text):
            return text
    return None


def _gene_slug_from_path(path: str | None) -> str:
    if not path:
        return ""

    stem = os.path.splitext(os.path.basename(path))[0]
    lowered = stem.lower()
    suffixes = [
        "_search_results",
        "_sequences_selected",
        "_optimization_metrics",
        "_optimized",
        "_primer_design",
        "_primers",
        "_oligo_design",
        "_oligo_order",
        "_assembly_design",
    ]
    for suffix in suffixes:
        if lowered.endswith(suffix):
            return _slug(stem[: -len(suffix)])

    if lowered.startswith("uniprot_") and lowered.endswith("_results"):
        return _slug(stem[len("uniprot_") : -len("_results")])
    if lowered.startswith("uniprot_"):
        return _slug(stem[len("uniprot_") :])
    return ""


def _normalize_host(value: str | None) -> str | None:
    if not value:
        return None
    key = str(value).strip()
    org_map = {
        "e_coli": "E. coli",
        "ecoli": "E. coli",
        "e. coli": "E. coli",
        "h_sapiens": "H. sapiens",
        "s_cerevisiae": "S. cerevisiae",
        "b_subtilis": "B. subtilis",
        "c_elegans": "C. elegans",
    }
    return org_map.get(key.lower(), key)


def _normalize_assembly_strategy(value: object) -> str | None:
    """Normalize only an explicitly declared, supported assembly method."""

    if _is_placeholder(value):
        return None
    key = re.sub(r"[^a-z0-9]+", "_", str(value).strip().lower()).strip("_")
    mapping = {
        "pca": "PCA",
        "primerize": "PCA",
        "primerize_pca": "PCA",
        "omega": "OMEGA",
        "golden_gate": "OMEGA",
    }
    normalized = mapping.get(key)
    if normalized is None:
        raise ValueError(f"unsupported_assembly_strategy:{value}")
    return normalized


def _set_identity_source(ctx: dict, source: str) -> None:
    sources = ctx.setdefault("identity_sources", [])
    if source and source not in sources:
        sources.append(source)


def _extract_uniprot_like_results(data) -> list:
    """Extract UniProt-like result records from flexible JSON layouts."""

    if isinstance(data, list):
        return data
    if not isinstance(data, dict):
        return []

    for key in ("results", "results_brief", "candidates", "selected", "sequences"):
        value = data.get(key)
        if isinstance(value, list):
            return value
        if isinstance(value, dict):
            return [value]
    return []


def _looks_like_uniprot_record(record) -> bool:
    if not isinstance(record, dict):
        return False
    has_identity = bool(record.get("accession") or record.get("id"))
    has_source = bool(record.get("organism") or record.get("species"))
    has_sequence_hint = bool(
        record.get("sequence")
        or record.get("length")
        or record.get("protein_name")
        or record.get("entry_name")
    )
    return has_identity and has_source and has_sequence_hint


def _apply_uniprot_identity(ctx: dict, top: dict, source_path: str) -> None:
    file_slug = _gene_slug_from_path(source_path)
    ctx["accession"] = _first_nonempty(ctx.get("accession"), top.get("accession"), top.get("id"))
    gene_names = top.get("gene_names")
    first_gene_name = gene_names[0] if isinstance(gene_names, list) and gene_names else None
    ctx["gene_slug"] = _first_nonempty(ctx.get("gene_slug"), file_slug)
    ctx["gene_id"] = _first_nonempty(
        ctx.get("gene_id"),
        file_slug.upper() if file_slug else None,
        top.get("gene_id"),
        top.get("gene_name"),
        first_gene_name,
        ctx.get("accession"),
    )
    ctx["source_organism"] = _first_nonempty(
        ctx.get("source_organism"),
        top.get("organism"),
        top.get("species"),
    )
    seq = top.get("sequence", "")
    if seq and not ctx.get("original_length_aa"):
        ctx["original_length_aa"] = len(seq)
        # A protein length is only a coding-length estimate.  It must never
        # overwrite the real selected/optimized DNA length (e.g. stop codons,
        # tags, UTRs and feature boundaries make protein_len*3 non-identical).
        ctx["protein_coding_length_estimate_bp"] = len(seq) * 3
    if ctx.get("accession"):
        org_str = f"{ctx['source_organism']} " if ctx.get("source_organism") else ""
        ctx["source_description"] = f"{org_str}(UniProt {ctx['accession']})"
    else:
        ctx["source_description"] = ctx.get("source_description") or "User-provided sequence"
    ctx["identity_confidence"] = ctx.get("identity_confidence") or "high"
    _set_identity_source(ctx, os.path.basename(source_path))


def _missing_blocking_identity(ctx: dict) -> list[str]:
    """Return fields that block a downstream-ready handoff.

    The order CSV can still be useful when these are unresolved.  In
    particular, an expression host is scientific input and must come from the
    primer design's hash-bound optimization provenance, never a workspace
    default or an unrelated glob match.
    """

    required = [
        "gene_id",
        "gene_slug",
        "assembly_strategy",
        "oligo_count",
        "target_sequence_sha256",
        "expression_host",
    ]
    missing: list[str] = []
    for key in required:
        value = ctx.get(key)
        if key == "oligo_count":
            if not isinstance(value, int) or value <= 0:
                missing.append(key)
            continue
        if _is_placeholder(value):
            missing.append(key)
    binding = ctx.get("primer_set_binding")
    if not isinstance(binding, dict) or binding.get("status") != "verified":
        missing.append("verified_primer_set_binding")
    provenance = ctx.get("authoritative_provenance")
    if not isinstance(provenance, dict) or provenance.get("status") != "verified":
        missing.append("hash_bound_primer_provenance")
    correction = ctx.get("error_correction_plan")
    if not isinstance(correction, dict) or correction.get("status") != "verified":
        missing.append("error_correction_plan")
    return missing


def _protocol_entry_validation(workspace: str, handoff_path: str) -> dict:
    """Run the exact downstream compiler preflight before advertising entry.

    Keeping this check delegated to the compiler prevents the order skill from
    developing a weaker, duplicate interpretation of protocol prerequisites.
    It is read-only: no protocol or parameter-manifest artifact is written.
    """

    module_path = (
        Path(__file__).resolve().parents[2]
        / "design-to-protocol"
        / "scripts"
        / "protocol_parameter_manifest.py"
    )
    try:
        spec = importlib.util.spec_from_file_location(
            "oligo_order_protocol_parameter_manifest",
            module_path,
        )
        if spec is None or spec.loader is None:
            raise RuntimeError("protocol parameter manifest loader is unavailable")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        manifest = module.build_protocol_parameter_manifest(
            workspace=Path(workspace),
            handoff_path=Path(handoff_path),
        )
    except Exception as exc:
        return {
            "status": "blocked",
            "blockers": [
                {
                    "code": "protocol_entry_validation_error",
                    "message": f"Protocol entry validation failed: {exc}",
                    "owner": "system",
                }
            ],
        }

    unresolved = manifest.get("unresolved")
    blockers = []
    if isinstance(unresolved, list):
        for item in unresolved:
            if not isinstance(item, dict):
                continue
            code = str(item.get("code") or "").strip()
            message = str(item.get("message") or "").strip()
            if code or message:
                blockers.append(
                    {
                        "code": code or "protocol_entry_unresolved",
                        "message": message or code,
                    }
                )
    return {
        "status": "ready" if manifest.get("status") == "ready" and not blockers else "blocked",
        "workflow_type": manifest.get("workflow_type"),
        "blockers": blockers,
    }


def _readiness_state(
    ctx: dict,
    *,
    order_package_ready: bool,
    protocol_entry_validated: bool = False,
) -> dict:
    """Return factual additive readiness without claiming approval or fulfillment."""

    correction_ready = (
        isinstance(ctx.get("error_correction_plan"), dict)
        and ctx["error_correction_plan"].get("status") == "verified"
    )
    correction_supported = bool(
        correction_ready
        and (
            (
                ctx["error_correction_plan"].get("recommended") is False
                and ctx["error_correction_plan"].get("rounds") == 0
            )
            or (
                ctx["error_correction_plan"].get("recommended") is True
                and ctx["error_correction_plan"].get("rounds") == 1
                and ctx["error_correction_plan"].get("protocol_productized") is True
            )
        )
    )
    vector_ready = isinstance(ctx.get("vector_homology_junction"), dict)
    protocol_entry_ready = bool(
        order_package_ready
        and correction_supported
        and vector_ready
        and ctx.get("assembly_mode") == "vector_cloning"
        and protocol_entry_validated
    )
    return {
        "order_package_ready": bool(order_package_ready),
        "order_approved": False,
        "order_submitted": False,
        "oligos_available": False,
        "protocol_entry_ready": protocol_entry_ready,
    }


def _automation_readiness(
    ctx: dict,
    readiness: dict,
    *,
    protocol_validation_blockers: list[dict] | None = None,
) -> dict:
    """Explain why the generated package may not enter automation yet."""

    blockers: list[str] = []
    if not readiness.get("order_package_ready"):
        blockers.append("order_package_not_ready")
    correction = ctx.get("error_correction_plan")
    if not isinstance(correction, dict) or correction.get("status") != "verified":
        blockers.append("error_correction_plan_unresolved")
    elif correction.get("recommended") is True:
        if correction.get("rounds") != 1:
            blockers.append("error_correction_rounds_not_supported")
        elif correction.get("protocol_productized") is not True:
            blockers.append("error_correction_protocol_invalid")
    elif correction.get("recommended") is not False or correction.get("rounds") != 0:
        blockers.append("error_correction_plan_invalid")
    mode = ctx.get("assembly_mode")
    if mode is None:
        blockers.append("assembly_mode_unresolved")
    elif mode == "gene_only_pca":
        blockers.append("gene_only_automation_protocol_not_supported")
    elif mode != "vector_cloning":
        blockers.append("assembly_mode_unsupported")
    if mode in {None, "vector_cloning"} and not isinstance(
        ctx.get("vector_homology_junction"), dict
    ):
        blockers.append("vector_homology_unresolved")
    for item in protocol_validation_blockers or []:
        if not isinstance(item, dict):
            continue
        code = str(item.get("code") or "").strip()
        if code:
            blockers.append(code)
    if (
        mode == "vector_cloning"
        and readiness.get("order_package_ready")
        and not readiness.get("protocol_entry_ready")
        and not protocol_validation_blockers
    ):
        blockers.append("protocol_entry_not_validated")
    blockers = list(dict.fromkeys(blockers))
    return {
        "ready_for_automation": bool(readiness.get("protocol_entry_ready")),
        "blockers": blockers,
    }


def _missing_optional_identity(ctx: dict) -> list[str]:
    optional = ["accession", "source_organism"]
    return [key for key in optional if _is_placeholder(ctx.get(key))]


def _apply_identity_defaults(ctx: dict, input_path: str) -> None:
    """Fill non-scientific identity defaults needed for artifact continuity."""

    input_slug = _gene_slug_from_path(input_path)
    ctx["gene_slug"] = _first_nonempty(ctx.get("gene_slug"), input_slug, "target_gene")
    ctx["gene_id"] = _first_nonempty(
        ctx.get("gene_id"),
        input_slug.upper() if input_slug else None,
        ctx.get("gene_slug", "").upper() if ctx.get("gene_slug") else None,
        "Target Gene",
    )
    if ctx.get("expression_host") and not ctx.get("organism"):
        ctx["organism"] = ctx["expression_host"]
    ctx["source_description"] = _first_nonempty(
        ctx.get("source_description"),
        "User-provided sequence or filename-derived context",
    )


def _apply_strategy_context(ctx: dict, workspace: str) -> None:
    """Attach selected/recommended strategy provenance from review artifacts."""

    strategy_json = _find_file(
        workspace,
        "strategy_comparison.json",
        "*_strategy_comparison.json",
        "*_split_strategies.json",
        "split_strategies.json",
    )
    if not strategy_json:
        return

    try:
        with open(strategy_json, encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        return

    data = raw.get("data") if isinstance(raw, dict) and isinstance(raw.get("data"), dict) else {}
    comparison = (
        data.get("strategy_comparison")
        if isinstance(data.get("strategy_comparison"), dict)
        else raw
    )
    comparison = comparison if isinstance(comparison, dict) else {}

    selected_strategy_id = _first_nonempty(
        raw.get("selected_strategy_id") if isinstance(raw, dict) else None,
        data.get("selected_strategy_id"),
        comparison.get("selected_strategy_id"),
        comparison.get("recommended_strategy_id"),
        data.get("recommended_strategy_id"),
    )
    evidence_pack = data.get("evidence_pack") if isinstance(data.get("evidence_pack"), dict) else {}
    ctx["selected_strategy_id"] = _first_nonempty(
        ctx.get("selected_strategy_id"),
        selected_strategy_id,
    )
    ctx["evidence_pack_id"] = _first_nonempty(
        ctx.get("evidence_pack_id"),
        comparison.get("evidence_pack_id"),
        evidence_pack.get("evidence_pack_id"),
    )
    ctx["strategy_review_source"] = os.path.basename(strategy_json)
    ctx["strategy_selection_status"] = (
        "selected"
        if _first_nonempty(raw.get("selected_strategy_id") if isinstance(raw, dict) else None, data.get("selected_strategy_id"), comparison.get("selected_strategy_id"))
        else "recommended_fallback"
    )
    ctx["tool_boundary"] = data.get("tool_boundary") or comparison.get("tool_boundary")
    ctx["learn_rules_summary"] = data.get("learn_rules") or comparison.get("learn_rules")


def _new_context() -> dict:
    """Return an empty authoritative context for one explicit primer input."""

    return {
        "gene_id": None,
        "gene_slug": None,
        "accession": None,
        "expression_host": None,
        "organism": None,
        "source_organism": None,
        "original_length_bp": None,
        "original_length_aa": None,
        "protein_coding_length_estimate_bp": None,
        "design_sequence_length_bp": None,
        "target_sequence_sha256": None,
        "sequence_scope": None,
        "assembly_target": None,
        "core_insert": None,
        "primer_schema_version": None,
        "primer_set_sha256": None,
        "order_sequence_list_sha256": None,
        "primer_set_binding": None,
        "authoritative_provenance": None,
        "optimization_report_path": None,
        "optimization_report_sha256": None,
        "optimized_gc": None,
        "gc_min": None,
        "gc_max": None,
        "constraints_passed": None,
        "primer_count_from_design": None,
        "min_tm_from_design": None,
        "max_tm_from_design": None,
        "assembly_strategy": None,
        "assembly_steps": None,
        "source_description": None,
        "identity_confidence": None,
        "identity_sources": [],
        "oligo_count": None,
        "selected_strategy_id": None,
        "evidence_pack_id": None,
        "strategy_review_source": None,
        "strategy_selection_status": None,
        "tool_boundary": None,
        "learn_rules_summary": None,
        "vector_name": None,
        "vector_length_bp": None,
        "vector_homology_junction": None,
        "assembly_mode": None,
        "error_correction_plan": None,
        "primer_design_path": None,
        "primer_design_sha256": None,
    }


def collect_workspace_context(workspace: str) -> dict:
    """
    Collect non-authoritative legacy hints from a workspace.

    The CLI deliberately does not merge this result into ``design_handoff``.
    It exists only for compatibility/diagnostics; explicit hash-bound pointers
    in the selected primer design are the sole authoritative upstream chain.
    """
    ctx = _new_context()
    ctx["workspace_scan_authoritative"] = False

    if not workspace or not os.path.isdir(workspace):
        return ctx

    # --- UniProt search results (e.g., egfp_search_results.json or uniprot_gfp_results.json) ---
    search_json = _find_file(workspace,
                             "*_search_results.json",
                             "*_sequences_selected.json",
                             "search_results.json",
                             "sequences_selected.json",
                             "uniprot_*_results.json",
                             "uniprot_*.json")
    if search_json:
        try:
            with open(search_json) as f:
                data = json.load(f)
            results = _extract_uniprot_like_results(data)
            if results:
                top = results[0]
                _apply_uniprot_identity(ctx, top, search_json)
        except Exception:
            pass
    else:
        # Fallback for agent-created filenames such as egfp_candidates.json.
        # The upstream skill contract recommends *_search_results.json, but the
        # final handoff should be robust to semantically correct JSON filenames.
        for p in sorted(glob.glob(os.path.join(workspace, "*.json"))):
            try:
                with open(p) as f:
                    data = json.load(f)
                results = _extract_uniprot_like_results(data)
                top = results[0] if results else None
                if _looks_like_uniprot_record(top):
                    _apply_uniprot_identity(ctx, top, p)
                    break
            except Exception:
                pass

    # --- Codon optimization metrics (e.g., egfp_optimized.json / *optimization_metrics.json) ---
    opt_json = _find_file(workspace,
                          "optimization_metrics.json",
                          "*optimization_metrics.json",
                          "*_metrics.json",
                          "*_optimized.json")
    if not opt_json:
        # Search for any json with 'gc_content' key (top-level or inside results[])
        for p in sorted(glob.glob(os.path.join(workspace, "*.json"))):
            try:
                with open(p) as f:
                    d = json.load(f)
                nested_gc = d.get("results", [{}])[0].get("gc_content") if d.get("results") else None
                if "gc_content" in d or "gc" in d or nested_gc is not None:
                    opt_json = p
                    break
            except Exception:
                pass

    if opt_json:
        try:
            with open(opt_json) as f:
                data = json.load(f)
            # Handle both flat structure and dnachisel-optimizer's nested results[] structure
            first_result = data.get("results", [{}])[0] if data.get("results") else {}
            file_slug = _gene_slug_from_path(opt_json)
            ctx["gene_slug"] = _first_nonempty(ctx.get("gene_slug"), file_slug)
            result_id = first_result.get("id") or first_result.get("gene_id") or data.get("gene_id")
            if result_id and not ctx.get("accession"):
                match = re.search(r"\|([A-Z0-9]+)\|", str(result_id))
                if match:
                    ctx["accession"] = match.group(1)
            ctx["gene_id"] = _first_nonempty(
                ctx.get("gene_id"),
                file_slug.upper() if file_slug else None,
                first_result.get("gene_id"),
                data.get("gene_id"),
            )
            gc_val = data.get("gc_content") or data.get("gc") or first_result.get("gc_content")
            ctx["optimized_gc"] = gc_val
            ctx["gc_min"] = data.get("gc_min", first_result.get("gc_min", 0.3))
            ctx["gc_max"] = data.get("gc_max", first_result.get("gc_max", 0.7))
            cp = data.get("constraints_passed")
            if cp is None:
                cp = first_result.get("constraints_passed")
            # Retain None to indicate unknown; do not default to True here,
            # because doing so would create a false positive.
            ctx["constraints_passed"] = cp
            # A workspace scan is non-authoritative, but even as a hint it must
            # never invent a scientific host. Preserve unresolved when absent.
            if not ctx["expression_host"]:
                raw_host = (data.get("organism") or data.get("host")
                            or first_result.get("organism") or first_result.get("host"))
                if raw_host:
                    ctx["expression_host"] = _normalize_host(raw_host)
                    ctx["organism"] = ctx["expression_host"]
            _set_identity_source(ctx, os.path.basename(opt_json))
        except Exception:
            pass

    # --- Primer / assembly design JSON ---
    design_json = _find_file(workspace,
                             "*_primer_design.json",
                             "*_primers.json",
                             "*_oligo_design.json",
                             "*_assembly_design.json",
                             "primer_design.json",
                             "oligo_design.json",
                             "assembly_design.json")
    if design_json:
        try:
            with open(design_json) as f:
                data = json.load(f)
            file_slug = _gene_slug_from_path(design_json)
            ctx["gene_slug"] = _first_nonempty(ctx.get("gene_slug"), file_slug)
            ctx["primer_count_from_design"] = (
                data.get("primer_count")
                or data.get("oligo_count")
                or len(data.get("primers", data.get("oligos", [])))
            )
            primers = data.get("primers") or data.get("oligos") or []
            if primers:
                tms = [p.get("tm", 0) for p in primers if p.get("tm")]
                if tms:
                    ctx["min_tm_from_design"] = round(min(tms), 1)
                    ctx["max_tm_from_design"] = round(max(tms), 1)
            ctx["assembly_steps"] = data.get("assembly_steps") or data.get("steps")
            declared_strategy = data.get("assembly_method") or data.get("strategy") or data.get("method")
            ctx["assembly_strategy"] = _normalize_assembly_strategy(declared_strategy)
            design_length = data.get("gene_length")
            if design_length not in (None, ""):
                try:
                    ctx["design_sequence_length_bp"] = int(design_length)
                except (TypeError, ValueError):
                    pass
            ctx["target_sequence_sha256"] = (
                data.get("sequence_checksum")
                or data.get("input_sequence_sha256")
                or ctx.get("target_sequence_sha256")
            )
            ctx["primer_set_sha256"] = (
                data.get("primer_set_sha256") or ctx.get("primer_set_sha256")
            )
            ctx["gene_id"] = _first_nonempty(
                ctx.get("gene_id"),
                data.get("gene_id"),
                data.get("gene_name"),
                file_slug.upper() if file_slug else None,
            )
            _set_identity_source(ctx, os.path.basename(design_json))
        except Exception:
            pass

    # --- Try to parse gene_id from optimized FASTA file name ---
    if not ctx["gene_id"] or not ctx["gene_slug"]:
        fasta = _find_file(workspace, "*optimized*.fasta", "*_dna.fasta")
        if fasta:
            file_slug = _gene_slug_from_path(fasta) or _slug(os.path.basename(fasta).split("_")[0])
            ctx["gene_slug"] = _first_nonempty(ctx.get("gene_slug"), file_slug)
            ctx["gene_id"] = _first_nonempty(ctx.get("gene_id"), file_slug.upper() if file_slug else None)
            _set_identity_source(ctx, os.path.basename(fasta))

    ctx["gene_slug"] = _first_nonempty(ctx.get("gene_slug"), _slug(ctx.get("gene_id")))
    if ctx.get("expression_host") and not ctx.get("organism"):
        ctx["organism"] = ctx["expression_host"]
    _apply_strategy_context(ctx, workspace)

    return ctx


def _resolve_workspace_pair(workspace: str, output_path: str) -> tuple[str, str]:
    """Return (context_workspace, persist_workspace).

    ``--workspace`` is an explicit provenance and persistence boundary.  The
    worker enforces `/home/user/bucket` on the production path, while offline
    evaluators intentionally use fresh temporary roots.  This CLI must not
    replace either boundary merely because another canonical-looking directory
    happens to exist in the runtime image.
    """

    requested_workspace = os.path.abspath(workspace or os.path.dirname(output_path) or ".")
    return requested_workspace, requested_workspace


def _mirror_file(src: str, dst: str) -> None:
    """Copy a generated artifact into the persist workspace when needed."""

    src_abs = os.path.abspath(src)
    dst_abs = os.path.abspath(dst)
    if src_abs == dst_abs:
        return

    os.makedirs(os.path.dirname(dst_abs) or ".", exist_ok=True)
    shutil.copy2(src_abs, dst_abs)


# ---------------------------------------------------------------------------
# Design report (Markdown) writer
# ---------------------------------------------------------------------------

def _fmt(val, fallback: str = "—") -> str:
    """Format a value for display, using fallback when None/empty."""
    if val is None or val == "":
        return fallback
    return str(val)


def _gc_pct(val) -> str:
    if val is None:
        return "—"
    v = float(val)
    return f"{v * 100:.1f}%" if v <= 1.0 else f"{v:.1f}%"


def _order_amount_nmol(order_summary: dict, default: int = 25) -> int:
    """Read the canonical amount, accepting the legacy misnamed field."""

    raw = order_summary.get("amount_nmol")
    if raw in (None, ""):
        raw = order_summary.get("concentration_nmol", default)
    try:
        amount = int(raw)
    except (TypeError, ValueError):
        raise ValueError(f"invalid_amount_nmol:{raw}") from None
    if amount <= 0:
        raise ValueError("amount_nmol_must_be_positive")
    return amount


def write_design_report(
    oligos: list,
    ctx: dict,
    output_path: str,
    order_summary: dict,
) -> None:
    """Write a Markdown design report to output_path."""

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    gene_id = _fmt(ctx.get("gene_id") or order_summary.get("gene_id"), "—")
    gene_slug = _fmt(ctx.get("gene_slug"), "—")
    organism = _fmt(ctx.get("expression_host") or ctx.get("organism"), "Not specified")
    accession = _fmt(ctx.get("accession"), "—")
    source = _fmt(ctx.get("source_description"), "—")
    source_organism = _fmt(ctx.get("source_organism"), "—")
    strategy = _fmt(ctx.get("assembly_strategy"), "Not declared")

    oligo_count = len(oligos)
    tube_noun = "tube" if oligo_count == 1 else "tubes"
    receipt_verb = "was" if oligo_count == 1 else "were"
    lengths = [o.get("length", len(o.get("sequence", ""))) for o in oligos]
    tms = [float(o.get("tm", 0)) for o in oligos if o.get("tm")]
    total_bases = sum(lengths)
    expected_product_length_bp = ctx.get("design_sequence_length_bp")
    vector_binding = ctx.get("vector_homology_junction")
    if isinstance(vector_binding, dict):
        post_pcr_insert = vector_binding.get("expected_post_pcr_insert")
        if isinstance(post_pcr_insert, dict):
            expected_product_length_bp = post_pcr_insert.get("length_bp")
    try:
        expected_product_length_bp = int(expected_product_length_bp or 0)
    except (TypeError, ValueError):
        expected_product_length_bp = 0
    expected_product_label = (
        f"{expected_product_length_bp} bp"
        if expected_product_length_bp > 0
        else "Unresolved"
    )

    min_len = min(lengths) if lengths else 0
    max_len = max(lengths) if lengths else 0
    min_tm = round(min(tms), 1) if tms else None
    max_tm = round(max(tms), 1) if tms else None
    anneal_t = round(min_tm - 5, 0) if min_tm else 55
    ext_time = (
        max(1, math.ceil(expected_product_length_bp / 1000 * 30))
        if expected_product_length_bp > 0
        else 30
    )  # ~30 s / kb of assembled product, never total ordered oligo bases

    # Cost estimate (0.3 CNY / base for STD 25nm, approximate)
    cost = order_summary.get("estimated_cost_cny")
    if cost is None:
        cost = round(total_bases * 0.3, 1)
    cost_str = f"¥{cost:.1f}"

    # Rehydration volume: tube-label amount (nmol) * 10 µL → 100 µM stock
    amount_nmol = _order_amount_nmol(order_summary)
    rehydration_ul = amount_nmol * 10

    scale = _fmt(order_summary.get("scale"), "25nm")
    purification = _fmt(order_summary.get("purification"), "STD")
    order_file = _fmt(order_summary.get("order_file"), "oligo_order.csv")

    # Validation table
    validation = order_summary.get("validation", {})
    val_status = validation.get("status", "—")
    val_summary = validation.get("summary", "—")

    # GC info
    opt_gc = _gc_pct(ctx.get("optimized_gc"))
    gc_min = f"{float(ctx['gc_min']) * 100:.0f}%" if ctx.get("gc_min") is not None else "—"
    gc_max = f"{float(ctx['gc_max']) * 100:.0f}%" if ctx.get("gc_max") is not None else "—"
    _cp = ctx.get("constraints_passed")
    if _cp is True:
        constraints_ok = "✅ Passed"
    elif _cp is False:
        constraints_ok = "⚠️ Partially failed"
    else:
        constraints_ok = "—"

    orig_len_str = "—"
    if ctx.get("original_length_aa"):
        orig_len_str = f"{ctx['original_length_aa']} aa / {ctx.get('original_length_bp', ctx['original_length_aa'] * 3)} bp"

    report = f"""# Gene Assembly Design Report

**Generated**: {now}
**Gene identifier**: {gene_id}

---

## 1. Project Summary

| Field | Value |
|------|-----|
| Target gene | {gene_id} |
| Gene Slug | {gene_slug} |
| Source | {source} |
| Source organism | {source_organism} |
| Expression host | {organism} |
| Assembly strategy | {strategy} |
| Oligo count | {oligo_count} |
| Total ordered bases | {total_bases} bp |
| Expected assembled-product length | {expected_product_label} |
| Estimated cost | {cost_str} |

---

## 2. Sequence Information

### 2.1 Original Sequence

- **Source**: {source} (UniProt accession: {accession})
- **Sequence length**: {orig_len_str}

### 2.2 Codon-Optimization Results

| Metric | Value |
|------|----|
| Optimized GC content | {opt_gc} |
| Target GC range | {gc_min} – {gc_max} |
| Constraint checks | {constraints_ok} |
| Expression host | {organism} |

> **Method:** DNAChisel optimized the sequence for the confirmed expression host ({organism}) and checked the declared GC and restriction-site constraints.

---

## 3. Primer-Design Summary

| Metric | Value |
|------|----|
| Assembly strategy | {strategy} (polymerase cycling assembly) |
| Primer count | {oligo_count} |
| Length range | {min_len}–{max_len} nt |
| Tm range | {_fmt(min_tm)}–{_fmt(max_tm)} °C |

---

## 4. Quality Validation

| Validation item | Status |
|--------|------|
| Overall validation | {val_status} |
| Details | {val_summary} |

---

## 5. Ordering Information

| Field | Value |
|------|----|
| Order file | `{order_file}` |
| Synthesis scale | {scale} |
| Purification | {purification} |
| Amount per tube | {amount_nmol} nmol |
| Estimated cost | {cost_str} |
| Suggested suppliers | Sangon Biotech / Tsingke Biotechnology / BGI |

> The `{order_file}` file uses a format accepted by major oligo-synthesis suppliers and can be sent directly for quotation or ordering after approval.

---

## 6. Handling Oligos After Delivery

After receiving the synthesized oligos, follow this standard process:

### 6.1 Delivery Check

1. Confirm that **{oligo_count} {tube_noun}** {receipt_verb} received and that the shipment matches the order.
2. Inspect each cap and tube for seal integrity and damage.
3. Record the delivered lot number for traceability.

### 6.2 Reconstitution (Prepare 100 µM Stocks)

1. **Centrifuge:** Before opening, centrifuge at 12,000 rpm for 30 s to collect the dry material at the bottom and prevent loss when the cap is opened.
2. **Reconstitution buffer:** Use **IDTE buffer** (10 mM Tris, 0.1 mM EDTA, pH 8.0) or nuclease-free water.
   - Avoid DEPC-treated water because its acidity can accelerate DNA degradation.
3. **Calculate buffer volume:** tube-label `amount_nmoles` × 10 = volume to add in µL.
   - Example: **{amount_nmol} nmol** on the tube label → add **{rehydration_ul} µL** buffer → obtain a **100 µM stock**.
4. **Mix thoroughly:** Vortex for 30 s, or invert to mix and incubate at 55°C for 2 min if dissolution is difficult.
5. **Pulse-spin:** Centrifuge again after reconstitution so all liquid collects at the bottom.

### 6.3 Working-Solution Dilution

Dilute each 100 µM stock 1:10 to a **10 µM working solution** for equimolar pooling and PCA.

### 6.4 Storage Conditions

| Solution | Storage temperature | Notes |
|----------|----------|------|
| 100 µM stock | –20°C | Long-term storage; minimize freeze-thaw cycles |
| 10 µM working solution | –20°C | Aliquot and use one tube at a time |
| Short-term working storage | 4°C | No more than 2 weeks |

---

## 7. PCA Assembly Reference Protocol

### 7.1 Equimolar Oligo Pool

Mix equal volumes from the oligo working solutions ({oligo_count} total, 10 µM each):
- Recommended final concentration per oligo after pooling: approximately **0.1–0.5 µM**.
- Aliquot the pool and store at –20°C.

### 7.2 Step 1: PCA Assembly Reaction (50 µL)

| Reagent | Volume |
|------|------|
| 2× Phusion/Q5 PCR Master Mix | 25 µL |
| Oligo pool (equimolar mixture, 10 µM each) | 5 µL |
| Nuclease-free water | 20 µL |

**PCR program:**
```
95°C  2 min (initial denaturation)
↓ 30 cycles:
  95°C  30 s (denaturation)
  {int(anneal_t)}°C  30 s (annealing; minimum Tm {_fmt(min_tm, "N/A")}°C minus 5°C)
  72°C  {ext_time} s (extension, approximately 1 kb/min)
↓
72°C  5 min (final extension)
4°C   hold
```

> Start at an annealing temperature of **{int(anneal_t)}°C**. If the band is diffuse, increase it by 2–3°C.

### 7.3 Step 2: Outer-Primer Amplification (Recommended)

Amplify the PCA product with the terminal primers (F1/R{oligo_count}) to improve yield and specificity:

| Reagent | Volume |
|------|------|
| 2× Master Mix | 25 µL |
| Outer primer F (10 µM) | 1 µL |
| Outer primer R (10 µM) | 1 µL |
| PCA product (1:50 dilution) | 1 µL |
| Nuclease-free water | 22 µL |

**PCR program:** Use the program above for 25–30 cycles.

### 7.4 Gel Verification

Run a 1% agarose gel stained with GelRed/EB. The expected band is approximately **{expected_product_label}**.
- One sharp band: assembly succeeded and may proceed to cloning.
- Diffuse or multiple bands: increase the annealing temperature appropriately or use PAGE purification.

---

## 8. Recommended Next Steps

After assembly and gel verification:

1. **Clone verification:** Clone the product into the expression vector and screen 4–8 colonies by colony PCR and Sanger sequencing.
2. **Sequence analysis:** A clone is correct when its sequence exactly matches the design. A synthesis error rate of approximately 1 per 200 bp makes screening multiple clones advisable.
3. **Protein expression:** Use an expression system that matches the confirmed expression host, then perform functional validation.

---

*Automatically generated by BioX Studio AIO Agent · {now}*
"""

    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(report.strip())


# ---------------------------------------------------------------------------
# Design handoff JSON writer
# ---------------------------------------------------------------------------

def write_design_handoff(
    oligos: list,
    ctx: dict,
    order_summary: dict,
    output_path: str,
    order_file: str = "",
    report_file: str = "",
) -> None:
    """Write machine-readable handoff JSON for next-session Planner."""

    now_iso = datetime.now(timezone.utc).isoformat()
    lengths = [o.get("length", len(o.get("sequence", ""))) for o in oligos]
    tms = [float(o.get("tm", 0)) for o in oligos if o.get("tm")]
    total_bases = sum(lengths)
    gene_slug = _slug(str(ctx.get("gene_slug") or ctx.get("gene_id") or "target_gene"))
    design_seed = "|".join(
        [
            gene_slug,
            str(ctx.get("assembly_strategy") or ""),
            str(ctx.get("selected_strategy_id") or ""),
            str(ctx.get("primer_set_sha256") or _oligo_set_checksum(oligos)),
        ]
    )
    design_id = f"design_{gene_slug}_{hashlib.sha1(design_seed.encode('utf-8')).hexdigest()[:10]}"
    design_trace = {
        "schema_version": "design_trace.v1",
        "design_id": design_id,
        "selected_strategy_id": ctx.get("selected_strategy_id"),
        "evidence_pack_id": ctx.get("evidence_pack_id"),
        "strategy_selection_status": ctx.get("strategy_selection_status") or "not_available",
        "strategy_review_source": ctx.get("strategy_review_source"),
        "tool_boundary": ctx.get("tool_boundary"),
        "learn_rules_summary": ctx.get("learn_rules_summary"),
        "target_sequence_sha256": ctx.get("target_sequence_sha256"),
        "sequence_scope": ctx.get("sequence_scope"),
        "assembly_target_sha256": (
            (ctx.get("assembly_target") or {}).get("sequence_sha256")
        ),
        "core_insert_sha256": (
            (ctx.get("core_insert") or {}).get("sequence_sha256")
        ),
        "primer_set_sha256": ctx.get("primer_set_sha256"),
        "order_sequence_list_sha256": ctx.get("order_sequence_list_sha256"),
        "assembly_mode": ctx.get("assembly_mode"),
        "error_correction_plan_sha256": (
            ((ctx.get("error_correction_plan") or {}).get("artifact") or {})
            .get("sha256")
        ),
    }

    # Primers: first and last oligos serve as flanking primers for Post-PCR and colony PCR
    forward_tm = float(oligos[0].get("tm", 0)) if oligos and oligos[0].get("tm") else None
    reverse_tm = float(oligos[-1].get("tm", 0)) if oligos and oligos[-1].get("tm") else None
    readiness = _readiness_state(ctx, order_package_ready=True)
    automation_readiness = _automation_readiness(ctx, readiness)

    handoff = {
        "schema_version": "1.2",
        "generated_at": now_iso,
        "workflow_stage": "order_package_ready",
        "readiness": readiness,
        "automation_readiness": automation_readiness,
        "design_trace": design_trace,
        "sequence_targets": {
            "sequence_scope": ctx.get("sequence_scope"),
            "assembly_target": ctx.get("assembly_target"),
            "core_insert": ctx.get("core_insert"),
        },
        "gene_info": {
            "gene_id": ctx.get("gene_id"),
            "gene_slug": ctx.get("gene_slug"),
            "accession": ctx.get("accession"),
            "source_organism": ctx.get("source_organism"),
            "expression_host": ctx.get("expression_host") or ctx.get("organism"),
            "gene_length_bp": (
                ctx.get("design_sequence_length_bp")
                or ctx.get("original_length_bp")
            ),
            "sequence_sha256": ctx.get("target_sequence_sha256"),
            "sequence_scope": ctx.get("sequence_scope"),
            "core_insert_length_bp": (
                (ctx.get("core_insert") or {}).get("length_bp")
            ),
            "core_insert_sequence_sha256": (
                (ctx.get("core_insert") or {}).get("sequence_sha256")
            ),
            "organism": ctx.get("expression_host") or ctx.get("organism"),
            "assembly_strategy": ctx.get("assembly_strategy"),
            "assembly_mode": ctx.get("assembly_mode"),
            "oligo_count": len(oligos),
            "selected_strategy_id": ctx.get("selected_strategy_id"),
            "evidence_pack_id": ctx.get("evidence_pack_id"),
            "identity_confidence": ctx.get("identity_confidence") or "medium",
            "identity_sources": ctx.get("identity_sources", []),
            "missing_optional_identity_fields": ctx.get("missing_optional_identity_fields", []),
        },
        "optimization_metrics": {
            "gc_content": ctx.get("optimized_gc"),
            "constraints_passed": ctx.get("constraints_passed"),
            "gc_min": ctx.get("gc_min", 0.3),
            "gc_max": ctx.get("gc_max", 0.7),
        },
        "assembly_design": {
            "oligo_count": len(oligos),
            "total_bases": total_bases,
            "min_length": min(lengths) if lengths else None,
            "max_length": max(lengths) if lengths else None,
            "min_tm": round(min(tms), 1) if tms else None,
            "max_tm": round(max(tms), 1) if tms else None,
            "assembly_steps": ctx.get("assembly_steps"),
            "primer_set_sha256": ctx.get("primer_set_sha256"),
            "order_sequence_list_sha256": ctx.get("order_sequence_list_sha256"),
            "target_sequence_sha256": ctx.get("target_sequence_sha256"),
            "sequence_scope": ctx.get("sequence_scope"),
            "assembly_target": ctx.get("assembly_target"),
            "core_insert": ctx.get("core_insert"),
            "primer_set_binding": ctx.get("primer_set_binding"),
        },
        # Primer Tm values: used by pca-protocol-gen to compute colony PCR annealing temp (Tm-5°C)
        # Note: forward/reverse here refer to first/last pool oligos as flanking primer proxies.
        # If actual Post-PCR primers differ, override via fill_protocol.py --vector-* flags.
        "primers": {
            "forward_Tm": round(forward_tm, 1) if forward_tm else None,
            "reverse_Tm": round(reverse_tm, 1) if reverse_tm else None,
        },
        # Do not invent pET-28a (or any other backbone) from an oligo order.
        # Missing values intentionally make the later protocol manifest block.
        "vector": {
            "status": (
                "verified"
                if isinstance(ctx.get("vector_homology_junction"), dict)
                else "unresolved"
            ),
            "name": ctx.get("vector_name"),
            "length_bp": ctx.get("vector_length_bp"),
            "homology_junction_artifact": (
                {
                    "path": ctx["vector_homology_junction"]["path"],
                    "sha256": ctx["vector_homology_junction"]["sha256"],
                }
                if isinstance(ctx.get("vector_homology_junction"), dict)
                else None
            ),
        },
        "error_correction": ctx.get("error_correction_plan"),
        "order_summary": {
            "scale": order_summary.get("scale", "25nm"),
            "purification": order_summary.get("purification", "STD"),
            "amount_nmol": _order_amount_nmol(order_summary),
            "estimated_cost_cny": order_summary.get("estimated_cost_cny"),
            "order_file": os.path.basename(order_file) if order_file else "oligo_order.csv",
            "primer_set_sha256": ctx.get("primer_set_sha256"),
            "order_sequence_list_sha256": ctx.get("order_sequence_list_sha256"),
            "target_sequence_sha256": ctx.get("target_sequence_sha256"),
            "order_file_sha256": order_summary.get("order_file_sha256"),
        },
        "workspace_files": {
            "primer_design_json": ctx.get("primer_design_path"),
            "primer_design_sha256": ctx.get("primer_design_sha256"),
            "optimization_report_json": ctx.get("optimization_report_path"),
            "optimization_report_sha256": ctx.get("optimization_report_sha256"),
            "sequence_identity_json": (
                ((ctx.get("authoritative_provenance") or {})
                .get("sequence_identity") or {})
                .get("path")
            ),
            "sequence_identity_sha256": (
                ((ctx.get("authoritative_provenance") or {})
                .get("sequence_identity") or {})
                .get("sha256")
            ),
            "sequence_identity_approval_receipt_json": (
                ((ctx.get("authoritative_provenance") or {})
                .get("sequence_identity_approval") or {})
                .get("path")
            ),
            "sequence_identity_approval_receipt_sha256": (
                ((ctx.get("authoritative_provenance") or {})
                .get("sequence_identity_approval") or {})
                .get("sha256")
            ),
            "vector_homology_junction_json": (
                ctx.get("vector_homology_junction") or {}
            ).get("path"),
            "vector_homology_junction_sha256": (
                ctx.get("vector_homology_junction") or {}
            ).get("sha256"),
            "error_correction_plan_json": (
                ((ctx.get("error_correction_plan") or {}).get("artifact") or {})
                .get("path")
            ),
            "error_correction_plan_sha256": (
                ((ctx.get("error_correction_plan") or {}).get("artifact") or {})
                .get("sha256")
            ),
            "design_report_md": os.path.basename(report_file) if report_file else "design_report.md",
            "order_csv": os.path.basename(order_file) if order_file else "oligo_order.csv",
        },
        "next_session_hint": (
            "The assembly-oligo order file has been generated but has not been approved, submitted, or synthesized. Complete order review first. "
            "Proceed to downstream stages that require physical oligos only after submission and receipt have been recorded explicitly."
        ),
    }

    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(handoff, f, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Generate oligo order file + design report package")
    parser.add_argument("--input", required=True, help="Input JSON or CSV file with oligo data")
    parser.add_argument("--output", required=True, help="Output file path (.csv or .xlsx)")
    parser.add_argument("--format", default="csv", choices=["csv", "xlsx"], help="Output format")
    parser.add_argument(
        "--amount-nmol",
        type=int,
        default=None,
        help="Tube-label oligo amount in nmol (default: 25)",
    )
    parser.add_argument(
        "--concentration",
        dest="legacy_concentration_nmol",
        type=int,
        default=None,
        help="Deprecated alias for --amount-nmol",
    )
    parser.add_argument("--purification", default="STD", help="Purification method")
    parser.add_argument("--scale", default="25nm", help="Synthesis scale")
    parser.add_argument("--workspace", default="", help="Workspace directory to collect upstream context files")
    parser.add_argument(
        "--error-correction-plan",
        default="",
        help=(
            "Exact workspace-local error_correction_plan.v1 artifact for this "
            "target and primer set; no workspace search is performed"
        ),
    )
    args = parser.parse_args()

    if (
        args.amount_nmol is not None
        and args.legacy_concentration_nmol is not None
        and args.amount_nmol != args.legacy_concentration_nmol
    ):
        print(json.dumps({
            "status": "error",
            "error": "Conflicting --amount-nmol and deprecated --concentration values",
        }))
        sys.exit(1)
    amount_nmol = (
        args.amount_nmol
        if args.amount_nmol is not None
        else args.legacy_concentration_nmol
        if args.legacy_concentration_nmol is not None
        else 25
    )
    if amount_nmol <= 0:
        print(json.dumps({
            "status": "error",
            "error": "amount_nmol must be positive",
        }))
        sys.exit(1)

    if not os.path.isfile(args.input):
        print(json.dumps({"error": f"Input file not found: {args.input}"}))
        sys.exit(1)

    oligos = read_oligos(args.input)
    if not oligos:
        print(json.dumps({"error": "No oligos found in input file", "oligo_count": 0}))
        sys.exit(1)

    os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)

    # The exact primer JSON is the sole authoritative context root. Legacy
    # workspace scans are intentionally not merged: in a multi-gene workspace
    # a global glob can silently bind another target's host/accession.
    workspace = args.workspace or os.path.dirname(args.output)
    context_workspace, persist_workspace = _resolve_workspace_pair(workspace, args.output)
    ctx = _new_context()
    ctx["oligo_count"] = len(oligos)
    try:
        primer_set_binding = _bind_input_design(
            ctx,
            args.input,
            oligos,
            workspace_root=context_workspace,
            error_correction_plan_path=args.error_correction_plan,
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        error_message = str(exc)
        print(json.dumps({
            "status": "error",
            "error_type": (
                "error_correction_plan_conflict"
                if error_message.startswith("error_correction_")
                else "primer_set_identity_conflict"
            ),
            "error": error_message,
            "oligo_count": len(oligos),
        }, ensure_ascii=False, indent=2))
        sys.exit(1)
    _apply_identity_defaults(ctx, args.input)
    blocking_missing = _missing_blocking_identity(ctx)
    optional_missing = _missing_optional_identity(ctx)
    if optional_missing:
        ctx["missing_optional_identity_fields"] = optional_missing
        if not ctx.get("identity_confidence") or ctx.get("identity_confidence") == "medium":
            ctx["identity_confidence"] = "partial"
    # --- Write order file (CSV / XLSX) ---
    actual_output = args.output
    output_warnings: list[str] = []
    if args.format == "xlsx":
        actual_output = write_xlsx(
            oligos,
            args.output,
            args.scale,
            args.purification,
            amount_nmol,
        )
        if actual_output != args.output:
            output_warnings.append(
                "openpyxl is unavailable; wrote the order as CSV instead of XLSX"
            )
    else:
        write_csv(oligos, args.output, args.scale, args.purification, amount_nmol)
    order_file_sha256 = _file_checksum(actual_output)

    # --- Compute summary statistics ---
    lengths = [o.get("length", len(o.get("sequence", ""))) for o in oligos]
    tms = [o.get("tm", 0) for o in oligos if o.get("tm")]
    total_bases = sum(lengths)
    cost_per_base = 0.3  # CNY/base, approximate for STD 25nm
    estimated_cost = round(total_bases * cost_per_base, 1)

    summary = {
        "min_length": min(lengths) if lengths else 0,
        "max_length": max(lengths) if lengths else 0,
        "avg_length": round(sum(lengths) / len(lengths), 1) if lengths else 0,
        "total_oligos": len(oligos),
        "total_bases": total_bases,
        "estimated_cost_cny": estimated_cost,
    }
    if tms:
        summary["min_tm"] = round(min(tms), 1)
        summary["max_tm"] = round(max(tms), 1)

    order_summary = {
        "scale": args.scale,
        "purification": args.purification,
        "amount_nmol": amount_nmol,
        "estimated_cost_cny": estimated_cost,
        "order_file": actual_output,
        "primer_set_sha256": ctx.get("primer_set_sha256"),
        "order_sequence_list_sha256": ctx.get("order_sequence_list_sha256"),
        "target_sequence_sha256": ctx.get("target_sequence_sha256"),
        "sequence_scope": ctx.get("sequence_scope"),
        "assembly_target": ctx.get("assembly_target"),
        "core_insert": ctx.get("core_insert"),
        "order_file_sha256": order_file_sha256,
    }

    report_files: dict = {}

    if os.path.abspath(actual_output).startswith(os.path.abspath(persist_workspace) + os.sep):
        persisted_output = actual_output
    else:
        persisted_output = os.path.join(persist_workspace, os.path.basename(actual_output))
        try:
            _mirror_file(actual_output, persisted_output)
        except Exception as e:
            persisted_output = ""
            report_files = {"workspace_output_error": str(e)}
        else:
            report_files = {"workspace_output_file": persisted_output}

    # --- Write design report package ---

    gene_slug = _slug(
        str(ctx.get("gene_slug") or ctx.get("gene_id") or "target_gene")
    )
    primer_digest = str(
        ctx.get("primer_set_sha256") or _oligo_set_checksum(oligos)
    ).removeprefix("sha256:")
    package_slug = f"{gene_slug}_{primer_digest[:12]}"
    package_workspace = os.path.join(
        persist_workspace,
        "design_packages",
        package_slug,
    )
    os.makedirs(package_workspace, exist_ok=True)
    report_path = os.path.join(package_workspace, "design_report.md")
    legacy_report_path = os.path.join(persist_workspace, "design_report.md")
    try:
        write_design_report(oligos, ctx, report_path, {**summary, **order_summary})
        report_files["design_report"] = report_path
        # Keep the historical root-level convenience file for existing UI and
        # download consumers. The review/automation lineage always points to
        # the immutable target-specific package path above.
        _mirror_file(report_path, legacy_report_path)
    except Exception as e:
        report_files["design_report_error"] = str(e)

    handoff_path = os.path.join(package_workspace, "design_handoff.json")
    legacy_handoff_path = os.path.join(persist_workspace, "design_handoff.json")
    handoff_written = False
    protocol_entry_validation = {
        "status": "not_applicable",
        "blockers": [],
    }
    if not blocking_missing:
        try:
            write_design_handoff(
                oligos, ctx, order_summary, handoff_path,
                order_file=persisted_output or actual_output,
                report_file=report_path,
            )
            report_files["design_handoff"] = handoff_path
            handoff_written = True
        except Exception as e:
            report_files["design_handoff_error"] = str(e)
            blocking_missing.append("design_handoff_write_failed")
    else:
        report_files["design_handoff_status"] = "blocked"

    if handoff_written and ctx.get("assembly_mode") == "vector_cloning":
        protocol_entry_validation = _protocol_entry_validation(
            persist_workspace,
            handoff_path,
        )

    readiness = _readiness_state(
        ctx,
        order_package_ready=not blocking_missing and handoff_written,
        protocol_entry_validated=(
            protocol_entry_validation.get("status") == "ready"
        ),
    )
    automation_readiness = _automation_readiness(
        ctx,
        readiness,
        protocol_validation_blockers=protocol_entry_validation.get("blockers")
        if isinstance(protocol_entry_validation.get("blockers"), list)
        else [],
    )
    if handoff_written:
        try:
            handoff_payload = _strict_json_load(handoff_path)
            handoff_payload["readiness"] = readiness
            handoff_payload["automation_readiness"] = automation_readiness
            handoff_payload["protocol_entry_validation"] = protocol_entry_validation
            with open(handoff_path, "w", encoding="utf-8") as handle:
                json.dump(handoff_payload, handle, ensure_ascii=False, indent=2)
            # Compatibility mirror only. Never use this mutable root-level
            # alias as approval or automation-entry authority.
            _mirror_file(handoff_path, legacy_handoff_path)
        except Exception as exc:
            report_files["design_handoff_error"] = str(exc)
            blocking_missing.append("design_handoff_readiness_write_failed")
            handoff_written = False
            readiness = _readiness_state(ctx, order_package_ready=False)
            automation_readiness = _automation_readiness(ctx, readiness)

    output_artifacts: list[dict] = []
    artifact_candidates = [
        (persisted_output or actual_output, "oligo_order_file"),
        (report_path, "design_report"),
        (handoff_path if handoff_written else "", "design_handoff"),
    ]
    for artifact_path, role in artifact_candidates:
        if not artifact_path or not os.path.isfile(artifact_path):
            continue
        output_artifacts.append(
            {
                "path": artifact_path,
                "sha256": _file_checksum(artifact_path),
                "role": role,
                "size_bytes": os.path.getsize(artifact_path),
            }
        )

    result = {
        "status": "success" if not blocking_missing else "requires_input",
        "output_file": actual_output,
        "format": os.path.splitext(actual_output)[1].lstrip(".").lower() or args.format,
        "oligo_count": len(oligos),
        "total_bases": total_bases,
        "columns": ["Name", "Sequence", "Length", "Tm", "GC%", "Scale", "Purification", "Amount(nmol)"],
        "amount_nmol": amount_nmol,
        "summary": summary,
        "primer_set_binding": primer_set_binding,
        "primer_set_sha256": ctx.get("primer_set_sha256"),
        "order_sequence_list_sha256": ctx.get("order_sequence_list_sha256"),
        "target_sequence_sha256": ctx.get("target_sequence_sha256"),
        "sequence_scope": ctx.get("sequence_scope"),
        "assembly_target": ctx.get("assembly_target"),
        "core_insert": ctx.get("core_insert"),
        "order_file_sha256": order_file_sha256,
        "report_files": report_files,
        "output_artifacts": output_artifacts,
        # Compatibility field: this now means the order package/handoff is
        # complete, not that an order was approved, submitted or synthesized.
        "handoff_ready": readiness["order_package_ready"],
        "handoff_blockers": blocking_missing,
        "readiness": readiness,
        "automation_readiness": automation_readiness,
        "protocol_entry_validation": protocol_entry_validation,
        "assembly_mode": ctx.get("assembly_mode"),
        "error_correction": ctx.get("error_correction_plan"),
        "missing_optional_identity_fields": ctx.get("missing_optional_identity_fields", []),
    }
    if blocking_missing:
        output_warnings.append(
            "Order file generated, but design_handoff.json was not generated: "
            "unresolved blockers: " + ", ".join(blocking_missing)
        )
        result["required_inputs"] = [
            (
                "run error-correction for this exact primer design and pass its "
                "correction_plan.json via --error-correction-plan"
                if "error_correction_plan" in blocking_missing
                else "rerun Primerize from an explicit DNAChisel optimization "
                "report with organism and hash-bound provenance"
            )
        ]
    elif ctx.get("missing_optional_identity_fields"):
        output_warnings.append(
            "Generated order and handoff with optional identity metadata missing."
        )
    if output_warnings:
        result["warnings"] = output_warnings
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
