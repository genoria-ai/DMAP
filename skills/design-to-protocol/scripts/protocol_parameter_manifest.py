#!/usr/bin/env python3
"""Resolve a fail-closed PCA protocol parameter manifest from real artifacts."""

from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import re
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable


SCHEMA_VERSION = "protocol_parameter_manifest.v1"
WORKFLOW_TYPE = "PCA_ASSEMBLY_V1"
POLICY_RESOURCE = (
    "skills/protocol-to-manual-sop/contracts/"
    "pca_assembly_v1_parameter_policy.json"
)
_PLACEHOLDERS = {"", "gene", "unknown", "unknown_gene", "none", "null"}


def _ensure_contract_import_path() -> None:
    candidates = [
        Path(__file__).resolve().parents[3],
        Path.cwd(),
        Path("/app"),
    ]
    for candidate in candidates:
        if (candidate / "contracts" / "code_design.py").is_file():
            text = str(candidate)
            if text not in sys.path:
                sys.path.insert(0, text)
            return


class ParameterResolutionError(ValueError):
    """Raised when a ready protocol manifest cannot be established."""

    def __init__(self, manifest: dict[str, Any]):
        self.manifest = manifest
        super().__init__("protocol parameters contain unresolved blocking issues")


def _slug(value: object) -> str:
    text = str(value or "").strip()
    safe = "".join(ch.lower() if ch.isalnum() else "_" for ch in text)
    while "__" in safe:
        safe = safe.replace("__", "_")
    return safe.strip("_")


def _sha256_bytes(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def sha256_file(path: Path) -> str:
    return _sha256_bytes(path.read_bytes())


def _normalize_sha256(value: object) -> str:
    digest = str(value or "").strip().lower()
    if not digest:
        return ""
    if digest.startswith("sha256:"):
        digest = digest.split(":", 1)[1]
    if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
        return ""
    return "sha256:" + digest


def _is_strict_sha256(value: object) -> bool:
    return bool(re.fullmatch(r"sha256:[0-9a-f]{64}", str(value or "")))


def _normalize_sequence(value: object) -> str:
    return re.sub(r"\s+", "", str(value or "")).upper()


def _reverse_complement(sequence: str) -> str:
    return sequence.translate(str.maketrans("ACGT", "TGCA"))[::-1]


def _oligo_direction(oligo: dict[str, Any]) -> str:
    explicit = str(oligo.get("direction") or "").strip().upper()
    if explicit in {"F", "FORWARD"}:
        return "F"
    if explicit in {"R", "REVERSE"}:
        return "R"
    name = str(oligo.get("name") or "").strip().upper()
    match = re.search(r"(?:^|[-_])(\d+)([FR])$", name)
    return match.group(2) if match else ""


def _oligo_set_checksum(oligos: list[dict[str, Any]]) -> str:
    canonical = "".join(
        "\t".join(
            [
                str(index),
                str(oligo.get("name") or ""),
                _oligo_direction(oligo),
                _normalize_sequence(oligo.get("sequence")),
            ]
        )
        + "\n"
        for index, oligo in enumerate(oligos, start=1)
    )
    return _sha256_bytes(canonical.encode("utf-8"))


def _order_sequence_list_checksum(oligos: list[dict[str, Any]]) -> str:
    canonical = "".join(
        "\t".join(
            [
                str(index),
                str(oligo.get("name") or ""),
                _normalize_sequence(oligo.get("sequence")),
            ]
        )
        + "\n"
        for index, oligo in enumerate(oligos, start=1)
    )
    return _sha256_bytes(canonical.encode("utf-8"))


def _read_order_rows(path: Path) -> list[dict[str, Any]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            return []
        field_map = {str(name).strip().lower(): name for name in reader.fieldnames}
        name_field = field_map.get("name")
        sequence_field = field_map.get("sequence")
        if name_field is None or sequence_field is None:
            raise ValueError("order CSV requires Name and Sequence columns")
        return [
            {
                "name": str(row.get(name_field) or ""),
                "sequence": str(row.get(sequence_field) or ""),
            }
            for row in reader
            if any(str(value or "").strip() for value in row.values())
        ]


def _artifact(path: Path, role: str, workspace: Path) -> dict[str, Any]:
    resolved = path.resolve()
    relative = resolved.relative_to(workspace.resolve())
    return {
        "path": relative.as_posix(),
        "role": role,
        "required": True,
        "sha256": sha256_file(resolved),
        "size_bytes": resolved.stat().st_size,
    }


def _artifact_evidence(artifact: dict[str, Any]) -> dict[str, Any]:
    return {
        "kind": "workspace_artifact",
        "role": artifact["role"],
        "path": artifact["path"],
        "sha256": artifact["sha256"],
    }


def _policy_evidence(policy_ref: dict[str, Any], pointer: str) -> dict[str, Any]:
    return {
        "kind": "product_policy",
        "resource_path": policy_ref["resource_path"],
        "sha256": policy_ref["sha256"],
        "json_pointer": pointer,
    }


def _provenance(
    origin: str,
    evidence: Iterable[dict[str, Any]],
    derivation: str = "",
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "origin": origin,
        "evidence": [item for item in evidence if isinstance(item, dict) and item],
    }
    if derivation:
        result["derivation"] = derivation
    return result


def _issue(code: str, message: str) -> dict[str, str]:
    return {"code": code, "message": message}


_ONE_ROUND_T7E1_PROTOCOL: dict[str, object] = {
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


def _validate_one_round_t7e1_protocol(protocol: object) -> list[str]:
    """Return field-level errors for the only reviewed correction branch."""

    if not isinstance(protocol, dict):
        return ["protocol must be an object"]
    errors: list[str] = []
    unexpected = set(protocol) - set(_ONE_ROUND_T7E1_PROTOCOL)
    if unexpected:
        errors.append(
            "protocol contains unreviewed fields: "
            + ", ".join(sorted(unexpected))
        )
    for field, expected in _ONE_ROUND_T7E1_PROTOCOL.items():
        actual = protocol.get(field)
        if isinstance(expected, float):
            matches = (
                not isinstance(actual, bool)
                and isinstance(actual, (int, float))
                and math.isclose(float(actual), expected, abs_tol=1e-9)
            )
        else:
            matches = actual == expected
        if not matches:
            errors.append(f"{field} expected={expected!r} actual={actual!r}")
    numeric = lambda field: float(protocol.get(field) or 0)
    if not errors and not math.isclose(
        numeric("digest_buffer_ul")
        + numeric("digest_water_ul")
        + numeric("digest_slow_anneal_product_ul")
        + numeric("enzyme_ul"),
        numeric("digest_reaction_ul"),
        abs_tol=1e-9,
    ):
        errors.append("digest component volumes do not sum to digest_reaction_ul")
    return errors


def _normalize_round_assessment(
    plan: dict[str, Any],
    *,
    recommended: object,
    rounds: object,
    unresolved: list[dict[str, str]],
) -> dict[str, Any]:
    """Validate and normalize assessed versus executable correction rounds."""

    executable = rounds if isinstance(rounds, int) and not isinstance(rounds, bool) else 0
    raw = plan.get("round_assessment")
    if raw is None:
        unresolved.append(
            _issue(
                "error_correction_round_assessment_missing",
                "Correction plan must disclose assessed, executable, and unexecuted rounds; regenerate older artifacts.",
            )
        )
        return {}
    required = {
        "assessed_rounds",
        "executable_rounds",
        "productized_round_limit",
        "execution_cap_applied",
        "additional_rounds_not_executed",
        "residual_risk_review_required",
        "disposition",
    }
    if not isinstance(raw, dict) or set(raw) != required:
        unresolved.append(
            _issue(
                "error_correction_round_assessment_invalid",
                "Correction round_assessment must contain only the reviewed disclosure fields.",
            )
        )
        return {
            "assessed_rounds": executable,
            "executable_rounds": executable,
            "productized_round_limit": 1,
            "execution_cap_applied": False,
            "additional_rounds_not_executed": 0,
            "residual_risk_review_required": False,
            "disposition": "invalid",
        }
    integer_fields = {
        field: raw.get(field)
        for field in (
            "assessed_rounds",
            "executable_rounds",
            "productized_round_limit",
            "additional_rounds_not_executed",
        )
    }
    if any(
        isinstance(value, bool) or not isinstance(value, int)
        for value in integer_fields.values()
    ):
        unresolved.append(
            _issue(
                "error_correction_round_assessment_invalid",
                "Correction round counts and the productized limit must be integers.",
            )
        )
        return dict(raw)
    assessed = integer_fields["assessed_rounds"]
    declared_executable = integer_fields["executable_rounds"]
    limit = integer_fields["productized_round_limit"]
    additional = integer_fields["additional_rounds_not_executed"]
    cap_applied = raw.get("execution_cap_applied")
    review_required = raw.get("residual_risk_review_required")
    expected_cap = additional > 0
    expected_disposition = (
        "additional_rounds_not_executed_requires_expert_review"
        if expected_cap
        else "none"
    )
    valid = (
        assessed >= 0
        and declared_executable >= 0
        and declared_executable == executable
        and declared_executable <= assessed
        and limit == 1
        and additional == assessed - declared_executable
        and isinstance(cap_applied, bool)
        and cap_applied == expected_cap
        and isinstance(review_required, bool)
        and review_required == expected_cap
        and raw.get("disposition") == expected_disposition
        and (
            (recommended is False and assessed == 0 and declared_executable == 0)
            or (recommended is True and declared_executable >= 1)
        )
    )
    provenance = plan.get("decision_provenance") or {}
    if expected_cap:
        valid = valid and (
            provenance.get("basis") == "threshold_rule"
            and provenance.get("assessed_rounds") == assessed
            and provenance.get("productized_round_limit") == limit
            and provenance.get("execution_cap_applied") is True
            and declared_executable == limit
            and assessed > limit
            and plan.get("downstream_action")
            == "protocol_review_must_accept_residual_fidelity_risk"
        )
    if not valid:
        unresolved.append(
            _issue(
                "error_correction_round_assessment_invalid",
                "Correction round assessment is inconsistent with the executable protocol or its decision provenance.",
            )
        )
    return dict(raw)


def _load_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"JSON root must be an object: {path.name}")
    return value


def _path_value(value: object) -> object:
    if isinstance(value, dict):
        return value.get("path") or value.get("file")
    return value


def _declared_artifact_sha(
    value: object,
    container: object = None,
    *,
    container_keys: tuple[str, ...] = (),
) -> str:
    """Read only hashes explicitly scoped to the selected artifact role.

    A path object may carry its own serialized-file hash.  A surrounding
    container is consulted only through role-specific keys supplied by the
    caller; generic or cross-role hash guessing is forbidden.
    """

    candidates: list[object] = []
    if isinstance(value, dict):
        candidates.extend(value.get(key) for key in ("sha256", "file_sha256"))
    if isinstance(container, dict):
        candidates.extend(container.get(key) for key in container_keys)
    for candidate in candidates:
        normalized = _normalize_sha256(candidate)
        if normalized:
            return normalized
    return ""


def _workspace_path(workspace: Path, value: object) -> Path | None:
    """Resolve an existing workspace file without basename-remapping escapes."""

    text = str(_path_value(value) or "").strip()
    if not text:
        return None
    raw = Path(text)
    candidate = raw if raw.is_absolute() else workspace / raw
    try:
        resolved = candidate.resolve()
        resolved.relative_to(workspace.resolve())
    except (OSError, ValueError):
        return None
    return resolved if resolved.is_file() else None


def _escapes_workspace(workspace: Path, value: object) -> bool:
    text = str(_path_value(value) or "").strip()
    if not text:
        return False
    raw = Path(text)
    candidate = raw if raw.is_absolute() else workspace / raw
    try:
        candidate.resolve().relative_to(workspace.resolve())
    except (OSError, ValueError):
        return True
    return False


def _first_existing(workspace: Path, values: Iterable[object]) -> Path | None:
    for value in values:
        candidate = _workspace_path(workspace, value)
        if candidate is not None:
            return candidate
    return None


def _check_declared_hash(
    path: Path,
    expected: str,
    label: str,
    unresolved: list[dict[str, str]],
) -> None:
    if expected and sha256_file(path) != expected:
        unresolved.append(
            _issue(
                f"{label}_hash_mismatch",
                f"Declared {label} hash does not match {path.name}.",
            )
        )


def _load_parameter_policy() -> tuple[dict[str, Any], dict[str, Any]]:
    skills_root = Path(__file__).resolve().parents[2]
    path = skills_root / "protocol-to-manual-sop" / "contracts" / Path(
        POLICY_RESOURCE
    ).name
    policy = _load_json(path)
    if (
        policy.get("schema_version") != "pca_assembly_v1_parameter_policy.v1"
        or policy.get("workflow_type") != WORKFLOW_TYPE
        or not isinstance(policy.get("parameters"), dict)
    ):
        raise ValueError("invalid PCA_ASSEMBLY_V1 product parameter policy")
    return policy, {
        "resource_path": POLICY_RESOURCE,
        "sha256": sha256_file(path),
        "policy_id": policy.get("policy_id"),
    }


def _resolve_primer_design(
    workspace: Path,
    handoff: dict[str, Any],
) -> tuple[Path | None, list[dict[str, str]], str]:
    issues: list[dict[str, str]] = []
    files = handoff.get("workspace_files") or {}
    gene = handoff.get("gene_info") or {}
    gene_slug = _slug(gene.get("gene_slug") or gene.get("gene_id"))
    pointers = [files.get("primer_design_json"), files.get("primer_design")]
    for pointer in pointers:
        if _escapes_workspace(workspace, pointer):
            issues.append(
                _issue(
                    "primer_design_path_escape",
                    "The declared primer design path escapes the workspace.",
                )
            )
    explicit = _first_existing(
        workspace,
        [*pointers, "primer_design.json", f"{gene_slug}_primer_design.json"],
    )
    if explicit is not None:
        selected_pointer = next(
            (
                pointer
                for pointer in pointers
                if _workspace_path(workspace, pointer) == explicit
            ),
            None,
        )
        expected = _declared_artifact_sha(
            selected_pointer,
            files,
            container_keys=("primer_design_sha256",),
        )
        return explicit, issues, expected

    candidates = sorted(workspace.glob("*_primer_design.json"))
    if len(candidates) == 1:
        return candidates[0].resolve(), issues, ""
    if not candidates:
        issues.append(
            _issue(
                "primer_design_missing",
                "No selected Primerize design artifact was found.",
            )
        )
    else:
        issues.append(
            _issue(
                "primer_design_ambiguous",
                "Multiple Primerize designs exist without an explicit selected artifact.",
            )
        )
    return None, issues, ""


def _fasta_records(path: Path) -> list[tuple[str, str]]:
    records: list[tuple[str, str]] = []
    header = ""
    chunks: list[str] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(">"):
            if chunks:
                records.append((header, "".join(chunks).upper()))
            header = line[1:].strip()
            chunks = []
        else:
            chunks.append("".join(line.split()))
    if chunks:
        records.append((header, "".join(chunks).upper()))
    return records


def _resolve_source_fasta(
    workspace: Path,
    handoff: dict[str, Any],
    primer_design: dict[str, Any],
) -> tuple[Path | None, list[dict[str, str]], str]:
    issues: list[dict[str, str]] = []
    files = handoff.get("workspace_files") or {}
    gene = handoff.get("gene_info") or {}
    gene_slug = _slug(gene.get("gene_slug") or gene.get("gene_id"))
    pointer = primer_design.get("source_input")
    if _escapes_workspace(workspace, pointer):
        issues.append(
            _issue(
                "source_fasta_path_escape",
                "Primerize source_input escapes the workspace and was not basename-remapped.",
            )
        )
    candidates = [
        (
            pointer,
            primer_design,
            ("source_input_file_sha256", "source_fasta_sha256"),
        ),
        (files.get("optimized_fasta"), files, ("optimized_fasta_sha256",)),
        (files.get("source_fasta"), files, ("source_fasta_sha256",)),
        (f"{gene_slug}_optimized.fasta", None, ()),
    ]
    explicit = None
    expected = ""
    for candidate, container, allowed_hashes in candidates:
        resolved = _workspace_path(workspace, candidate)
        if resolved is None:
            continue
        explicit = resolved
        expected = _declared_artifact_sha(
            candidate,
            container,
            container_keys=allowed_hashes,
        )
        break
    if explicit is None:
        issues.append(
            _issue(
                "source_fasta_missing",
                "The exact FASTA used by the selected primer design is unavailable.",
            )
        )
    return explicit, issues, expected


def _csv_row_count(path: Path) -> int:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return sum(1 for row in csv.DictReader(handle) if any(row.values()))


def _resolve_error_correction_artifact(
    workspace: Path,
    handoff: dict[str, Any],
) -> tuple[Path | None, list[dict[str, str]], str]:
    correction = handoff.get("error_correction") or {}
    pointers = list(correction.get("correction_plan_artifacts") or [])
    issues: list[dict[str, str]] = []
    if any(_escapes_workspace(workspace, pointer) for pointer in pointers):
        issues.append(
            _issue(
                "error_correction_path_escape",
                "A declared correction-plan path escapes the workspace.",
            )
        )
    gene_slug = _slug((handoff.get("gene_info") or {}).get("gene_slug"))
    path = _first_existing(
        workspace,
        [
            *pointers,
            "correction_plan.json",
            f"{gene_slug}_error_correction_plan.json",
        ],
    )
    expected = ""
    for pointer in pointers:
        if _workspace_path(workspace, pointer) == path:
            expected = _declared_artifact_sha(
                pointer,
                correction if len(pointers) == 1 else None,
                container_keys=("correction_plan_sha256",),
            )
            break
    return path, issues, expected


def _resolve_vector_homology_artifact(
    workspace: Path,
    handoff: dict[str, Any],
) -> tuple[Path | None, list[dict[str, str]], str]:
    """Resolve only an explicit or canonical vector-junction artifact."""

    vector = handoff.get("vector") or {}
    files = handoff.get("workspace_files") or {}
    gene_slug = _slug((handoff.get("gene_info") or {}).get("gene_slug"))
    pointers = [
        vector.get("homology_junction_artifact"),
        vector.get("vector_homology_junction"),
        files.get("vector_homology_junction_json"),
    ]
    issues: list[dict[str, str]] = []
    for pointer in pointers:
        if _escapes_workspace(workspace, pointer):
            issues.append(
                _issue(
                    "vector_homology_path_escape",
                    "The declared vector homology junction path escapes the workspace.",
                )
            )
        elif str(_path_value(pointer) or "").strip() and _workspace_path(
            workspace, pointer
        ) is None:
            issues.append(
                _issue(
                    "vector_homology_pointer_missing",
                    "The declared vector homology junction artifact does not exist.",
                )
            )
    candidates: list[object] = [*pointers]
    if gene_slug and gene_slug not in _PLACEHOLDERS:
        candidates.append(f"{gene_slug}_vector_homology_junction.json")
    path = _first_existing(workspace, candidates)
    expected = ""
    for pointer in pointers:
        if _workspace_path(workspace, pointer) == path:
            expected = _declared_artifact_sha(
                pointer,
                vector,
                container_keys=("homology_junction_sha256",),
            )
            if not expected:
                expected = _declared_artifact_sha(
                    pointer,
                    files,
                    container_keys=("vector_homology_junction_sha256",),
                )
            break
    return path, issues, expected


def _sequence_identity_candidates(
    workspace: Path,
    handoff: dict[str, Any],
    primer_design: dict[str, Any],
) -> tuple[list[Path], list[dict[str, str]]]:
    files = handoff.get("workspace_files") or {}
    provenance = primer_design.get("provenance") or {}
    primer_identity = provenance.get("sequence_identity") or {}
    pointers = [
        primer_identity if isinstance(primer_identity, (dict, str)) else None,
        files.get("sequence_identity_approved"),
        files.get("sequence_identity_approved_json"),
        files.get("sequence_identity"),
        files.get("sequence_identity_json"),
    ]
    issues: list[dict[str, str]] = []
    for pointer in pointers:
        if _escapes_workspace(workspace, pointer):
            issues.append(
                _issue(
                    "sequence_identity_path_escape",
                    "A declared SequenceIdentityV3 path escapes the workspace.",
                )
            )
        elif str(_path_value(pointer) or "").strip() and _workspace_path(
            workspace, pointer
        ) is None:
            issues.append(
                _issue(
                    "sequence_identity_pointer_missing",
                    "A declared SequenceIdentityV3 file does not exist.",
                )
            )
    gene_slug = _slug((handoff.get("gene_info") or {}).get("gene_slug"))
    ordered: list[Path] = []
    fallback = []
    if gene_slug and gene_slug not in _PLACEHOLDERS:
        fallback = [
            f"{gene_slug}_sequence_identity_approved.json",
            f"{gene_slug}_sequence_identity.json",
        ]
    for pointer in [*pointers, *fallback]:
        path = _workspace_path(workspace, pointer)
        if path is not None and path not in ordered:
            ordered.append(path)
    return ordered, issues


def _sequence_identity_declared_hash(
    workspace: Path,
    handoff: dict[str, Any],
    primer_design: dict[str, Any],
    selected_path: Path,
) -> str:
    files = handoff.get("workspace_files") or {}
    provenance = primer_design.get("provenance") or {}
    primer_identity = provenance.get("sequence_identity") or {}
    candidates = [
        (primer_identity if isinstance(primer_identity, dict) else None, None, ()),
        (
            files.get("sequence_identity_approved"),
            files,
            ("sequence_identity_approved_sha256",),
        ),
        (
            files.get("sequence_identity_approved_json"),
            files,
            ("sequence_identity_approved_sha256",),
        ),
        (
            files.get("sequence_identity"),
            files,
            ("sequence_identity_sha256",),
        ),
        (
            files.get("sequence_identity_json"),
            files,
            ("sequence_identity_sha256",),
        ),
    ]
    for pointer, container, allowed_hashes in candidates:
        if _workspace_path(workspace, pointer) == selected_path:
            return _declared_artifact_sha(
                pointer,
                container,
                container_keys=allowed_hashes,
            )
    return ""


def _resolve_sequence_identity_v3(
    workspace: Path,
    handoff: dict[str, Any],
    primer_design: dict[str, Any],
) -> tuple[Path | None, dict[str, Any], list[dict[str, str]], list[str]]:
    candidates, issues = _sequence_identity_candidates(
        workspace, handoff, primer_design
    )
    v3: list[tuple[Path, dict[str, Any]]] = []
    legacy: list[str] = []
    for path in candidates:
        try:
            payload = _load_json(path)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            issues.append(_issue("sequence_identity_invalid_json", str(exc)))
            continue
        if payload.get("schema_version") == "sequence_identity.v3":
            try:
                _ensure_contract_import_path()
                from contracts.sequence_identity import SequenceIdentityV3

                validated = SequenceIdentityV3.model_validate(payload)
                payload = validated.model_dump(mode="json")
            except Exception as exc:
                issues.append(
                    _issue(
                        "sequence_identity_v3_invalid",
                        f"{path.name}: {exc}",
                    )
                )
                continue
            v3.append((path, payload))
        else:
            legacy.append(path.name)

    if not v3:
        return None, {}, issues, legacy
    gene = handoff.get("gene_info") or {}
    gene_slug = _slug(gene.get("gene_slug"))
    target_ids = {
        value
        for value in (
            gene_slug,
            _slug(gene.get("gene_id")),
            _slug(gene.get("accession")),
            _slug(primer_design.get("gene_slug")),
            _slug(primer_design.get("gene_id")),
        )
        if value and value not in _PLACEHOLDERS
    }
    core_insert = primer_design.get("core_insert") or {}
    design_hash = _normalize_sha256(
        core_insert.get("sequence_sha256")
        or primer_design.get("input_sequence_sha256")
        or primer_design.get("sequence_checksum")
        or (primer_design.get("metrics") or {}).get("sequence_checksum")
    )
    eligible = [
        item
        for item in v3
        if _slug(item[1].get("requested_target")) in target_ids
        or _normalize_sha256(
            (item[1].get("selected_sequence") or {}).get("sha256")
        )
        == design_hash
    ]
    if not eligible:
        issues.append(
            _issue(
                "sequence_identity_target_mismatch",
                "SequenceIdentityV3 requested_target/selected hash does not bind "
                "to the requested gene or selected primer input.",
            )
        )
        return None, {}, issues, legacy
    approved = [
        item for item in eligible if item[1].get("selection_status") == "approved"
    ]
    ready_direct = [
        item
        for item in eligible
        if item[1].get("selection_status") == "not_required"
    ]
    pending = [
        item for item in eligible if item[1].get("selection_status") == "pending"
    ]
    pool = approved or ready_direct or pending
    selected = pool[0] if len(pool) == 1 else None
    if selected is None:
        issues.append(
            _issue(
                "sequence_identity_v3_ambiguous",
                "Multiple equally eligible SequenceIdentityV3 artifacts exist; an "
                "explicit unique approved identity is required.",
            )
        )
        return None, {}, issues, legacy
    return selected[0], selected[1], issues, legacy


def _approval_receipt_pointers(
    handoff: dict[str, Any],
    primer_design: dict[str, Any],
) -> list[object]:
    files = handoff.get("workspace_files") or {}
    provenance = primer_design.get("provenance") or {}
    approval = provenance.get("sequence_identity_approval") or {}
    return [
        approval if isinstance(approval, (dict, str)) else None,
        files.get("sequence_identity_approval_receipt"),
        files.get("sequence_identity_approval_receipt_json"),
    ]


def _resolve_approval_receipt(
    workspace: Path,
    handoff: dict[str, Any],
    primer_design: dict[str, Any],
    approved_identity_path: Path,
) -> tuple[Path | None, list[dict[str, str]], str]:
    issues: list[dict[str, str]] = []
    pointers = _approval_receipt_pointers(handoff, primer_design)
    explicit: list[Path] = []
    for pointer in pointers:
        if _escapes_workspace(workspace, pointer):
            issues.append(
                _issue(
                    "sequence_identity_approval_path_escape",
                    "A declared sequence identity approval receipt escapes the workspace.",
                )
            )
            continue
        text = str(_path_value(pointer) or "").strip()
        path = _workspace_path(workspace, pointer)
        if text and path is None:
            issues.append(
                _issue(
                    "sequence_identity_approval_pointer_missing",
                    "A declared sequence identity approval receipt does not exist.",
                )
            )
        elif path is not None and path not in explicit:
            explicit.append(path)

    suffix = "_sequence_identity_approved.json"
    if not approved_identity_path.name.endswith(suffix):
        issues.append(
            _issue(
                "sequence_identity_approved_name_invalid",
                "Approved identity must use <gene>_sequence_identity_approved.json.",
            )
        )
        return None, issues, ""
    stem = approved_identity_path.name[: -len(suffix)]
    expected_name = f"{stem}_sequence_identity_approval_receipt.json"
    fallback = _workspace_path(workspace, expected_name)
    candidates = list(explicit)
    if fallback is not None and fallback not in candidates:
        candidates.append(fallback)
    if len(candidates) != 1:
        issues.append(
            _issue(
                "sequence_identity_approval_receipt_ambiguous"
                if candidates
                else "sequence_identity_approval_receipt_missing",
                "Approved identity requires one same-stem approval receipt.",
            )
        )
        return None, issues, ""
    selected = candidates[0]
    if selected.name != expected_name:
        issues.append(
            _issue(
                "sequence_identity_approval_receipt_name_mismatch",
                "Approval receipt must have the same gene stem as the approved identity.",
            )
        )

    expected_hash = ""
    files = handoff.get("workspace_files") or {}
    provenance = primer_design.get("provenance") or {}
    approval = provenance.get("sequence_identity_approval") or {}
    for pointer, container, keys in (
        (approval if isinstance(approval, dict) else None, None, ()),
        (
            files.get("sequence_identity_approval_receipt"),
            files,
            ("sequence_identity_approval_receipt_sha256",),
        ),
        (
            files.get("sequence_identity_approval_receipt_json"),
            files,
            ("sequence_identity_approval_receipt_sha256",),
        ),
    ):
        if _workspace_path(workspace, pointer) == selected:
            expected_hash = _declared_artifact_sha(
                pointer, container, container_keys=keys
            )
            break
    return selected, issues, expected_hash


def _validate_approval_receipt(
    *,
    workspace: Path,
    receipt_path: Path,
    approved_path: Path,
    approved_payload: dict[str, Any],
    unresolved: list[dict[str, str]],
) -> tuple[dict[str, Any] | None, Path | None]:
    try:
        receipt = _load_json(receipt_path)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        unresolved.append(_issue("sequence_identity_approval_receipt_invalid", str(exc)))
        return None, None
    if receipt.get("schema_version") != "sequence_identity_approval_receipt.v1":
        unresolved.append(
            _issue(
                "sequence_identity_approval_receipt_schema_invalid",
                "Approval receipt must use sequence_identity_approval_receipt.v1.",
            )
        )
    source_ref = receipt.get("source_identity") or {}
    approved_ref = receipt.get("approved_identity") or {}
    source_path = _workspace_path(workspace, source_ref)
    receipt_approved_path = _workspace_path(workspace, approved_ref)
    if source_path is None or receipt_approved_path is None:
        unresolved.append(
            _issue(
                "sequence_identity_approval_receipt_file_missing",
                "Receipt source_identity and approved_identity must resolve inside the workspace.",
            )
        )
        return receipt, source_path
    suffix = "_sequence_identity_approved.json"
    stem = approved_path.name[: -len(suffix)]
    if (
        source_path.name != f"{stem}_sequence_identity.json"
        or receipt_approved_path != approved_path
    ):
        unresolved.append(
            _issue(
                "sequence_identity_approval_pair_mismatch",
                "Receipt must bind the same-stem source and approved identity files.",
            )
        )
    for label, ref, actual_path in (
        ("source", source_ref, source_path),
        ("approved", approved_ref, receipt_approved_path),
    ):
        raw_declared = ref.get("sha256") if isinstance(ref, dict) else None
        declared = _normalize_sha256(raw_declared)
        if (
            not _is_strict_sha256(raw_declared)
            or not declared
            or declared != sha256_file(actual_path)
        ):
            unresolved.append(
                _issue(
                    f"sequence_identity_approval_{label}_hash_mismatch",
                    f"Receipt {label}_identity hash does not match {actual_path.name}.",
                )
            )
    try:
        source_payload = _load_json(source_path)
        _ensure_contract_import_path()
        from contracts.sequence_identity import SequenceIdentityV3

        source_payload = SequenceIdentityV3.model_validate(source_payload).model_dump(
            mode="json"
        )
    except Exception as exc:
        unresolved.append(
            _issue(
                "sequence_identity_approval_source_invalid",
                f"Receipt source identity is invalid: {exc}",
            )
        )
        return receipt, source_path

    approved_selected = approved_payload.get("selected_sequence") or {}
    source_selected = source_payload.get("selected_sequence") or {}
    selected_hash = _normalize_sha256(approved_selected.get("sha256"))
    receipt_hash = _normalize_sha256(receipt.get("selected_sequence_sha256"))
    source_selected_hash = _normalize_sha256(source_selected.get("sha256"))
    if (
        not _is_strict_sha256(receipt.get("selected_sequence_sha256"))
        or not selected_hash
        or receipt_hash != selected_hash
        or source_selected_hash != selected_hash
    ):
        unresolved.append(
            _issue(
                "sequence_identity_approval_selected_hash_mismatch",
                "Receipt, source identity, and approved identity selected sequence hashes differ.",
            )
        )
    requested_target = str(approved_payload.get("requested_target") or "")
    if (
        str(receipt.get("requested_target") or "") != requested_target
        or str(source_payload.get("requested_target") or "") != requested_target
    ):
        unresolved.append(
            _issue(
                "sequence_identity_approval_target_mismatch",
                "Receipt requested_target does not match both identity artifacts.",
            )
        )
    approved_source = approved_payload.get("source") or {}
    source_source = source_payload.get("source") or {}
    accession = str(
        approved_source.get("accession_version")
        or approved_source.get("accession")
        or ""
    )
    source_accession = str(
        source_source.get("accession_version") or source_source.get("accession") or ""
    )
    if not accession or receipt.get("source_accession") != accession or source_accession != accession:
        unresolved.append(
            _issue(
                "sequence_identity_approval_accession_mismatch",
                "Receipt source_accession must match both identity artifacts.",
            )
        )
    if receipt.get("review_type") != "sequence_selection" or receipt.get("decision") != "approved":
        unresolved.append(
            _issue(
                "sequence_identity_approval_decision_invalid",
                "Receipt requires review_type=sequence_selection and decision=approved.",
            )
        )
    if not _is_strict_sha256(receipt.get("review_response_sha256")):
        unresolved.append(
            _issue(
                "sequence_identity_approval_review_hash_invalid",
                "Receipt review_response_sha256 must be a strict sha256 digest.",
            )
        )
    try:
        created_at = str(receipt.get("created_at") or "")
        datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError:
        unresolved.append(
            _issue(
                "sequence_identity_approval_created_at_invalid",
                "Receipt created_at must be an ISO-8601 timestamp.",
            )
        )
    return receipt, source_path


def _optimization_records(payload: dict[str, Any]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for key in ("sequence_lineage", "results", "results_brief"):
        value = payload.get(key)
        if isinstance(value, list):
            records.extend(item for item in value if isinstance(item, dict))
    return records


def _single_verified_optimization_output(
    payload: dict[str, Any],
    unresolved: list[dict[str, str]],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Validate the one-output DNAChisel artifact used by one PCA design."""

    if payload.get("schema_version") != "dnachisel_optimization.v2":
        unresolved.append(
            _issue(
                "optimization_schema_invalid",
                "Optimization lineage must use dnachisel_optimization.v2.",
            )
        )
        return None, None
    lineage = payload.get("sequence_lineage")
    results = payload.get("results")
    lineage_records = (
        [item for item in lineage if isinstance(item, dict)]
        if isinstance(lineage, list)
        else []
    )
    result_records = (
        [item for item in results if isinstance(item, dict)]
        if isinstance(results, list)
        else []
    )
    if len(lineage_records) != 1 or len(result_records) != 1:
        unresolved.append(
            _issue(
                "optimization_output_not_single",
                "One PCA design requires exactly one DNAChisel lineage and result record.",
            )
        )
        return None, None
    for field, expected in (
        ("total_sequences", 1),
        ("optimized_count", 1),
        ("failed_count", 0),
    ):
        value = payload.get(field)
        if value in (None, ""):
            continue
        try:
            observed = int(value)
        except (TypeError, ValueError):
            observed = -1
        if observed != expected:
            unresolved.append(
                _issue(
                    f"optimization_{field}_invalid",
                    f"Optimization {field} must equal {expected} for a single selected target.",
                )
            )
    lineage_record = lineage_records[0]
    result = result_records[0]
    optimized = _normalize_sequence(result.get("optimized_sequence"))
    optimized_hash = (
        _normalize_sha256(_sha256_bytes(optimized.encode("utf-8")))
        if optimized
        else ""
    )
    if (
        result.get("constraints_passed") is not True
        or not optimized
        or _normalize_sha256(result.get("output_sequence_sha256"))
        != optimized_hash
        or _normalize_sha256(lineage_record.get("output_sequence_sha256"))
        != optimized_hash
    ):
        unresolved.append(
            _issue(
                "optimization_result_not_verified",
                "Optimization result must pass constraints and hash-bind its sequence and lineage.",
            )
        )
        return None, None
    for field in ("source_sequence_sha256", "input_sequence_sha256"):
        if (
            not _normalize_sha256(lineage_record.get(field))
            or _normalize_sha256(lineage_record.get(field))
            != _normalize_sha256(result.get(field))
        ):
            unresolved.append(
                _issue(
                    "optimization_lineage_record_mismatch",
                    f"Optimization result and lineage disagree on {field}.",
                )
            )
            return None, None
    return lineage_record, result


def _resolve_optimization_report(
    workspace: Path,
    handoff: dict[str, Any],
    primer_design: dict[str, Any],
) -> tuple[Path | None, list[dict[str, str]]]:
    files = handoff.get("workspace_files") or {}
    provenance = primer_design.get("provenance") or {}
    optimization = provenance.get("optimization_report") or {}
    pointers = [
        optimization.get("path") if isinstance(optimization, dict) else None,
        files.get("optimization_report"),
        files.get("optimization_json"),
    ]
    issues: list[dict[str, str]] = []
    if any(_escapes_workspace(workspace, pointer) for pointer in pointers):
        issues.append(
            _issue(
                "optimization_report_path_escape",
                "A declared optimization-report path escapes the workspace.",
            )
        )
    gene_slug = _slug((handoff.get("gene_info") or {}).get("gene_slug"))
    return (
        _first_existing(
            workspace,
            [
                *pointers,
                f"{gene_slug}_optimized.json",
                "optimization_report.json",
            ],
        ),
        issues,
    )


def _bind_sequence_identity(
    *,
    workspace: Path,
    handoff: dict[str, Any],
    primer_design: dict[str, Any],
    design_length: int,
    design_checksum: str,
    source_artifacts: list[dict[str, Any]],
    unresolved: list[dict[str, str]],
    discrepancies: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any]]:
    path, payload, issues, legacy = _resolve_sequence_identity_v3(
        workspace, handoff, primer_design
    )
    unresolved.extend(issues)
    if legacy:
        discrepancies.append(
            {
                "field": "sequence_identity",
                "source": "workspace",
                "observed": legacy,
                "canonical": "SequenceIdentityV3 only",
                "resolution": "legacy identity was not treated as a V3 binding",
            }
        )
    if path is None:
        unresolved.append(
            _issue(
                "sequence_identity_v3_missing",
                "A hash-bound SequenceIdentityV3 artifact is required for protocol readiness.",
            )
        )
        return None, None, {"status": "not_available"}

    artifact = _artifact(path, "sequence_identity", workspace)
    source_artifacts.append(artifact)
    _check_declared_hash(
        path,
        _sequence_identity_declared_hash(
            workspace, handoff, primer_design, path
        ),
        "sequence_identity",
        unresolved,
    )
    selected = payload.get("selected_sequence") or {}
    selected_hash = _normalize_sha256(selected.get("sha256"))
    selected_length = int(selected.get("length") or 0)
    binding: dict[str, Any] = {
        "status": "unresolved",
        "selected_role": selected.get("role"),
        "selected_kind": selected.get("kind"),
        "selected_length": selected_length,
        "selected_sha256": selected_hash,
        "selection_status": payload.get("selection_status"),
    }
    if (
        payload.get("selection_status") not in {"approved", "not_required"}
        or payload.get("requires_sequence_confirmation") is True
    ):
        unresolved.append(
            _issue(
                "sequence_identity_unconfirmed",
                "SequenceIdentityV3 is pending confirmation and cannot anchor a protocol.",
            )
        )

    approval_artifact: dict[str, Any] | None = None
    if payload.get("selection_status") == "approved":
        receipt_path, receipt_issues, receipt_declared_hash = (
            _resolve_approval_receipt(
                workspace,
                handoff,
                primer_design,
                path,
            )
        )
        unresolved.extend(receipt_issues)
        if receipt_path is not None:
            approval_artifact = _artifact(
                receipt_path, "sequence_identity_approval", workspace
            )
            source_artifacts.append(approval_artifact)
            _check_declared_hash(
                receipt_path,
                receipt_declared_hash,
                "sequence_identity_approval_receipt",
                unresolved,
            )
            before_receipt_errors = len(unresolved)
            receipt, source_identity_path = _validate_approval_receipt(
                workspace=workspace,
                receipt_path=receipt_path,
                approved_path=path,
                approved_payload=payload,
                unresolved=unresolved,
            )
            if source_identity_path is not None and source_identity_path != path:
                source_artifact = _artifact(
                    source_identity_path, "sequence_identity", workspace
                )
                if not any(
                    item.get("path") == source_artifact["path"]
                    and item.get("role") == source_artifact["role"]
                    for item in source_artifacts
                ):
                    source_artifacts.append(source_artifact)
            if receipt is not None and len(unresolved) == before_receipt_errors:
                binding["approval_receipt_status"] = "verified"
                binding["approval_receipt_sha256"] = approval_artifact["sha256"]
            else:
                binding["approval_receipt_status"] = "invalid"
        else:
            binding["approval_receipt_status"] = "missing"
    elif payload.get("selection_status") == "not_required":
        binding["approval_receipt_status"] = "not_required"

    if selected_hash == design_checksum and selected_length == design_length:
        binding["status"] = "direct"
        binding["evidence"] = [
            _artifact_evidence(item)
            for item in (artifact, approval_artifact)
            if item is not None
        ]
        return artifact, approval_artifact, binding

    if payload.get("selection_status") == "not_required":
        unresolved.append(
            _issue(
                "sequence_identity_not_required_not_direct",
                "selection_status=not_required must directly match the Primerize input; "
                "optimization lineage is not accepted.",
            )
        )
        return artifact, None, binding

    report_path, report_issues = _resolve_optimization_report(
        workspace, handoff, primer_design
    )
    unresolved.extend(report_issues)
    if report_path is None:
        unresolved.append(
            _issue(
                "sequence_identity_lineage_missing",
                "SequenceIdentityV3 differs from the primer input and no optimization lineage connects them.",
            )
        )
        return artifact, approval_artifact, binding
    report = _load_json(report_path)
    report_artifact = _artifact(report_path, "optimization_report", workspace)
    source_artifacts.append(report_artifact)
    primer_provenance = primer_design.get("provenance") or {}
    declared_optimization = primer_provenance.get("optimization_report") or {}
    if isinstance(declared_optimization, dict) and isinstance(
        declared_optimization.get("data"), dict
    ) and declared_optimization["data"] != report:
        unresolved.append(
            _issue(
                "optimization_report_provenance_mismatch",
                "Primerize provenance embeds optimization data that differs from the selected report.",
            )
        )
    report_identity_binding = report.get("identity_binding") or {}
    if (
        _normalize_sha256(report_identity_binding.get("selected_sequence_sha256"))
        != selected_hash
        or _normalize_sha256(report_identity_binding.get("identity_artifact_sha256"))
        != artifact["sha256"]
    ):
        unresolved.append(
            _issue(
                "optimization_identity_binding_mismatch",
                "Optimization report does not hash-bind the selected SequenceIdentityV3 artifact.",
            )
        )
    lineage_record, result_record = _single_verified_optimization_output(
        report,
        unresolved,
    )
    matched = False
    for record in [lineage_record] if lineage_record is not None else []:
        output_hash = _normalize_sha256(record.get("output_sequence_sha256"))
        source_hashes = {
            _normalize_sha256(record.get("source_sequence_sha256")),
            _normalize_sha256(record.get("input_sequence_sha256")),
        }
        try:
            optimized_length = int(record.get("optimized_length") or design_length)
        except (TypeError, ValueError):
            optimized_length = 0
        if (
            output_hash == design_checksum
            and selected_hash in source_hashes
            and _normalize_sha256(
                record.get("identity_selected_sequence_sha256")
            )
            in {"", selected_hash}
            and optimized_length == design_length
        ):
            matched = True
            break
    if result_record is not None and (
        _normalize_sha256(result_record.get("output_sequence_sha256"))
        != design_checksum
    ):
        matched = False
    if not matched:
        unresolved.append(
            _issue(
                "sequence_identity_lineage_mismatch",
                "Optimization lineage does not connect SequenceIdentityV3 to the selected primer input.",
            )
        )
    else:
        binding["status"] = "derived_through_optimization"
        binding["evidence"] = [
            _artifact_evidence(artifact),
            _artifact_evidence(report_artifact),
            *(
                [_artifact_evidence(approval_artifact)]
                if approval_artifact is not None
                else []
            ),
        ]
    return artifact, approval_artifact, binding


def build_protocol_parameter_manifest(
    *,
    workspace: Path,
    handoff_path: Path,
    vector_name_override: str = "",
    vector_length_override: int = 0,
) -> dict[str, Any]:
    workspace = workspace.resolve()
    handoff_path = handoff_path.resolve()
    handoff = _load_json(handoff_path)
    unresolved: list[dict[str, str]] = []
    discrepancies: list[dict[str, Any]] = []
    handoff_artifact = _artifact(handoff_path, "design_handoff", workspace)
    source_artifacts = [handoff_artifact]

    try:
        policy, policy_ref = _load_parameter_policy()
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        policy, policy_ref = {}, {}
        unresolved.append(_issue("parameter_policy_invalid", str(exc)))
    policy_parameters = policy.get("parameters") or {}

    gene = handoff.get("gene_info") or {}
    assembly = handoff.get("assembly_design") or {}
    strategy = str(gene.get("assembly_strategy") or "").strip().upper()
    gene_id = str(gene.get("gene_id") or "").strip()
    gene_slug = _slug(gene.get("gene_slug") or gene_id)
    if _slug(gene_id) in _PLACEHOLDERS:
        unresolved.append(_issue("gene_id_missing", "gene_info.gene_id is required."))
    if gene_slug in _PLACEHOLDERS:
        unresolved.append(
            _issue("gene_slug_missing", "gene_info.gene_slug is required.")
        )
    if strategy != "PCA":
        unresolved.append(
            _issue(
                "unsupported_workflow",
                f"PCA_ASSEMBLY_V1 requires assembly_strategy=PCA, got {strategy or 'missing'}.",
            )
        )

    primer_path, primer_issues, primer_declared_hash = _resolve_primer_design(
        workspace, handoff
    )
    unresolved.extend(primer_issues)
    primer_design: dict[str, Any] = {}
    primer_artifact: dict[str, Any] | None = None
    if primer_path is not None:
        try:
            primer_design = _load_json(primer_path)
            primer_artifact = _artifact(primer_path, "primer_design", workspace)
            source_artifacts.append(primer_artifact)
            _check_declared_hash(
                primer_path,
                primer_declared_hash,
                "primer_design",
                unresolved,
            )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            unresolved.append(_issue("primer_design_invalid", str(exc)))

    design_strategy = str(
        primer_design.get("assembly_method") or primer_design.get("strategy") or ""
    ).upper()
    primers = primer_design.get("primers") or []
    if primer_design and (
        design_strategy != "PCA"
        or primer_design.get("success") is not True
        or not isinstance(primers, list)
        or not primers
    ):
        unresolved.append(
            _issue(
                "primer_design_not_successful",
                "Selected primer design must be a successful PCA design with primers.",
            )
        )

    primerize_schema_version = str(
        primer_design.get("schema_version") or "primerize_pca.v1"
    )
    if primerize_schema_version not in {"primerize_pca.v1", "primerize_pca.v2"}:
        unresolved.append(
            _issue(
                "primer_design_schema_unsupported",
                "Selected Primerize design must use primerize_pca.v1 or primerize_pca.v2.",
            )
        )
        primerize_schema_version = "primerize_pca.v1"

    # Primerize v1 aliases the approved core insert at the top level and adds
    # vector homology as terminal oligo tails.  Paper-aligned v2 instead aliases
    # the physical PCA target (left arm + core + right arm) at the top level and
    # carries the biological core as a separately hash-bound subrange.
    design_length = int(
        primer_design.get("gene_length")
        or (primer_design.get("metrics") or {}).get("gene_length")
        or 0
    )
    design_count = int(
        primer_design.get("primer_count")
        or (primer_design.get("metrics") or {}).get("primer_count")
        or len(primers)
        or 0
    )
    design_checksum = _normalize_sha256(
        primer_design.get("sequence_checksum")
        or (primer_design.get("metrics") or {}).get("sequence_checksum")
        or primer_design.get("input_sequence_sha256")
    )
    target_scope = "core_insert"
    core_length = design_length
    core_checksum = design_checksum
    core_start = 0
    core_end = design_length
    if primerize_schema_version == "primerize_pca.v2":
        target_scope = "expected_post_pcr_insert"
        assembly_target_payload = primer_design.get("assembly_target") or {}
        core_insert_payload = primer_design.get("core_insert") or {}
        try:
            declared_assembly_target_length = int(
                assembly_target_payload.get("length_bp") or 0
            )
            core_length = int(core_insert_payload.get("length_bp") or 0)
            core_start = int(core_insert_payload.get("target_start_0_based"))
            core_end = int(core_insert_payload.get("target_end_0_based"))
        except (TypeError, ValueError):
            declared_assembly_target_length = 0
            core_length = 0
            core_start = core_end = -1
        core_checksum = _normalize_sha256(
            core_insert_payload.get("sequence_sha256")
        )
        if (
            assembly_target_payload.get("scope")
            != "expected_post_pcr_insert"
            or assembly_target_payload.get("encoding_mode")
            != "target_encoded_homology"
            or declared_assembly_target_length != design_length
            or _normalize_sha256(
                assembly_target_payload.get("sequence_sha256")
            )
            != design_checksum
            or core_length <= 0
            or not core_checksum
            or core_start < 0
            or core_end - core_start != core_length
            or core_end > design_length
            or _normalize_sha256(primer_design.get("input_sequence_sha256"))
            != core_checksum
        ):
            unresolved.append(
                _issue(
                    "primer_design_v2_scope_invalid",
                    "primerize_pca.v2 must separately bind the physical assembly target and its biological core-insert subrange.",
                )
            )
    if design_length <= 0 or design_count <= 0 or not design_checksum:
        unresolved.append(
            _issue(
                "primer_design_identity_incomplete",
                "Primer design lacks gene_length, primer_count, or sequence_checksum.",
            )
        )
    if primer_design:
        input_binding = primer_design.get("input_binding")
        input_binding = input_binding if isinstance(input_binding, dict) else {}
        if input_binding.get("status") != "verified":
            unresolved.append(
                _issue(
                    "primer_input_binding_unverified",
                    "Primerize input_binding.status must be verified.",
                )
            )
        reconstruction = primer_design.get("sequence_reconstruction")
        reconstruction = reconstruction if isinstance(reconstruction, dict) else {}
        try:
            reconstruction_length = int(reconstruction.get("length") or 0)
        except (TypeError, ValueError):
            reconstruction_length = 0
        if (
            reconstruction.get("status") != "verified"
            or reconstruction_length != design_length
            or _normalize_sha256(reconstruction.get("sha256")) != design_checksum
        ):
            unresolved.append(
                _issue(
                    "primer_reconstruction_unverified",
                    "Primerize must declare a verified reconstruction matching the selected target.",
                )
            )
    if design_count and len(primers) != design_count:
        unresolved.append(
            _issue(
                "primer_count_internal_mismatch",
                f"primer_count={design_count} but primers has {len(primers)} rows.",
            )
        )

    primer_set_sha256 = ""
    primer_order_sequence_sha256 = ""
    if isinstance(primers, list) and primers:
        invalid_rows = [
            index
            for index, primer in enumerate(primers, start=1)
            if not isinstance(primer, dict)
            or not str(primer.get("name") or "").strip()
            or not _normalize_sequence(primer.get("sequence"))
            or _oligo_direction(primer) not in {"F", "R"}
        ]
        if invalid_rows:
            unresolved.append(
                _issue(
                    "primer_semantic_rows_invalid",
                    "Primerize rows require non-empty name/sequence and an F/R direction: "
                    + ", ".join(str(item) for item in invalid_rows),
                )
            )
        typed_primers = [item for item in primers if isinstance(item, dict)]
        primer_set_sha256 = _oligo_set_checksum(typed_primers)
        primer_order_sequence_sha256 = _order_sequence_list_checksum(typed_primers)
        declared_primer_set_sha256 = _normalize_sha256(
            primer_design.get("primer_set_sha256")
        )
        if not declared_primer_set_sha256:
            unresolved.append(
                _issue(
                    "primer_set_sha256_missing",
                    "Primerize artifact must declare primer_set_sha256.",
                )
            )
        elif declared_primer_set_sha256 != primer_set_sha256:
            unresolved.append(
                _issue(
                    "primer_set_sha256_mismatch",
                    "Primerize primer_set_sha256 does not match the ordered primer rows.",
                )
            )

    fasta_path: Path | None = None
    fasta_artifact: dict[str, Any] | None = None
    selected_record_id = ""
    selected_sequence = ""
    if primer_design:
        fasta_path, fasta_issues, fasta_declared_hash = _resolve_source_fasta(
            workspace, handoff, primer_design
        )
        unresolved.extend(fasta_issues)
    else:
        fasta_declared_hash = ""
    if fasta_path is not None:
        fasta_artifact = _artifact(fasta_path, "source_fasta", workspace)
        source_artifacts.append(fasta_artifact)
        _check_declared_hash(
            fasta_path, fasta_declared_hash, "source_fasta", unresolved
        )
        matches = [
            (header, sequence)
            for header, sequence in _fasta_records(fasta_path)
            if _sha256_bytes(sequence.encode("utf-8")) == core_checksum
        ]
        if len(matches) != 1:
            unresolved.append(
                _issue(
                    "fasta_checksum_mismatch",
                    "Exactly one FASTA record must match the selected primer design checksum.",
                )
            )
        else:
            selected_record_id, selected_sequence = matches[0]
            if len(selected_sequence) != core_length:
                unresolved.append(
                    _issue(
                        "fasta_length_mismatch",
                        f"Core insert length={core_length}, FASTA length={len(selected_sequence)}.",
                    )
                )

    identity_artifact, identity_approval_artifact, identity_binding = _bind_sequence_identity(
        workspace=workspace,
        handoff=handoff,
        primer_design=primer_design,
        design_length=core_length,
        design_checksum=core_checksum,
        source_artifacts=source_artifacts,
        unresolved=unresolved,
        discrepancies=discrepancies,
    )

    handoff_length = int(gene.get("gene_length_bp") or 0)
    handoff_count = int(gene.get("oligo_count") or 0)
    assembly_count = int(assembly.get("oligo_count") or 0)
    if handoff_length and design_length and handoff_length != design_length:
        discrepancies.append(
            {
                "field": "gene_length_bp",
                "source": "gene_info.gene_length_bp",
                "observed": handoff_length,
                "canonical": design_length,
                "resolution": "selected Primerize artifact + checksum-matched FASTA",
            }
        )
    for source_name, source_value in (
        ("gene_info.oligo_count", handoff_count),
        ("assembly_design.oligo_count", assembly_count),
    ):
        if source_value != design_count:
            unresolved.append(
                _issue(
                    "oligo_count_mismatch",
                    f"{source_name}={source_value}, selected primer_count={design_count}.",
                )
            )

    order = handoff.get("order_summary") or {}
    order_value = order.get("order_artifact") or order.get("order_file")
    if _escapes_workspace(workspace, order_value):
        unresolved.append(
            _issue("order_path_escape", "The declared order path escapes the workspace.")
        )
    order_path = _workspace_path(workspace, order_value)
    order_artifact: dict[str, Any] | None = None
    order_sequence_list_sha256 = ""
    if order_path is None:
        unresolved.append(
            _issue(
                "order_artifact_missing",
                "The exact order CSV referenced by design_handoff is missing.",
            )
        )
        order_count = 0
    else:
        order_artifact = _artifact(order_path, "oligo_order", workspace)
        source_artifacts.append(order_artifact)
        declared_order_file_sha256 = _declared_artifact_sha(
            order_value,
            order,
            container_keys=("order_file_sha256",),
        )
        if not declared_order_file_sha256:
            unresolved.append(
                _issue(
                    "order_file_sha256_missing",
                    "design_handoff.order_summary must declare order_file_sha256.",
                )
            )
        _check_declared_hash(
            order_path,
            declared_order_file_sha256,
            "oligo_order",
            unresolved,
        )
        try:
            order_rows = _read_order_rows(order_path)
        except (OSError, ValueError, csv.Error) as exc:
            order_rows = []
            unresolved.append(_issue("order_semantic_rows_invalid", str(exc)))
        order_count = len(order_rows)
        if order_count != design_count:
            unresolved.append(
                _issue(
                    "order_count_mismatch",
                    f"Order CSV has {order_count} rows, selected primer_count={design_count}.",
                )
            )
        if order_rows:
            order_primer_set_sha256 = _oligo_set_checksum(order_rows)
            order_sequence_list_sha256 = _order_sequence_list_checksum(order_rows)
            if order_primer_set_sha256 != primer_set_sha256:
                unresolved.append(
                    _issue(
                        "order_primer_set_sha256_mismatch",
                        "Order CSV Name/Sequence/direction rows do not match Primerize.",
                    )
                )
            if order_sequence_list_sha256 != primer_order_sequence_sha256:
                unresolved.append(
                    _issue(
                        "order_sequence_list_sha256_mismatch",
                        "Order CSV ordered Name/Sequence rows do not match Primerize.",
                    )
                )

    design_trace = handoff.get("design_trace") or {}
    semantic_bindings = [
        (
            "assembly_design.primer_set_sha256",
            assembly.get("primer_set_sha256"),
            primer_set_sha256,
        ),
        (
            "assembly_design.order_sequence_list_sha256",
            assembly.get("order_sequence_list_sha256"),
            order_sequence_list_sha256,
        ),
        (
            "order_summary.primer_set_sha256",
            order.get("primer_set_sha256"),
            primer_set_sha256,
        ),
        (
            "order_summary.order_sequence_list_sha256",
            order.get("order_sequence_list_sha256"),
            order_sequence_list_sha256,
        ),
    ]
    if isinstance(design_trace, dict) and design_trace:
        semantic_bindings.extend(
            [
                (
                    "design_trace.primer_set_sha256",
                    design_trace.get("primer_set_sha256"),
                    primer_set_sha256,
                ),
                (
                    "design_trace.order_sequence_list_sha256",
                    design_trace.get("order_sequence_list_sha256"),
                    order_sequence_list_sha256,
                ),
            ]
        )
    for label, declared_value, computed_value in semantic_bindings:
        declared = _normalize_sha256(declared_value)
        if not declared:
            unresolved.append(
                _issue(
                    "semantic_hash_missing",
                    f"{label} must declare a strict sha256 semantic binding.",
                )
            )
        elif not computed_value or declared != computed_value:
            unresolved.append(
                _issue(
                    "semantic_hash_mismatch",
                    f"{label} does not match recomputed Primerize/order semantics.",
                )
            )

    correction = handoff.get("error_correction")
    if not isinstance(correction, dict) or correction.get("assessed") is not True:
        unresolved.append(
            _issue(
                "error_correction_unresolved",
                "An explicit assessed error-correction decision is required.",
            )
        )
        correction = {}
    correction_path, correction_issues, correction_declared_hash = (
        _resolve_error_correction_artifact(workspace, handoff)
    )
    unresolved.extend(correction_issues)
    correction_artifact: dict[str, Any] | None = None
    plan: dict[str, Any] = {}
    if correction_path is None:
        unresolved.append(
            _issue(
                "error_correction_artifact_missing",
                "A hash-bound correction plan artifact is required for a ready manifest.",
            )
        )
    else:
        try:
            plan = _load_json(correction_path)
            correction_artifact = _artifact(
                correction_path, "error_correction_plan", workspace
            )
            source_artifacts.append(correction_artifact)
            _check_declared_hash(
                correction_path,
                correction_declared_hash,
                "error_correction_plan",
                unresolved,
            )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            unresolved.append(_issue("error_correction_artifact_invalid", str(exc)))
    if plan and plan.get("schema_version") != "error_correction_plan.v1":
        unresolved.append(
            _issue(
                "error_correction_schema_invalid",
                "Correction plan must use error_correction_plan.v1.",
            )
        )

    recommended = plan.get("recommended") if plan else correction.get("recommended")
    rounds = plan.get("rounds") if plan else correction.get("rounds")
    round_assessment = _normalize_round_assessment(
        plan,
        recommended=recommended,
        rounds=rounds,
        unresolved=unresolved,
    )
    plan_inputs = plan.get("inputs") or {}
    plan_binding = plan.get("input_binding") or {}
    correction_protocol_values: dict[str, Any] = {}
    if (
        not isinstance(recommended, bool)
        or isinstance(rounds, bool)
        or not isinstance(rounds, int)
        or rounds < 0
    ):
        unresolved.append(
            _issue(
                "error_correction_invalid",
                "Correction plan recommended must be boolean and rounds non-negative.",
            )
        )
    plan_decision = str(plan.get("decision") or "").strip().lower()
    expected_decision = (
        "recommended" if recommended is True else "not_required"
        if recommended is False
        else ""
    )
    if plan and plan_decision != expected_decision:
        unresolved.append(
            _issue(
                "error_correction_decision_inconsistent",
                "Correction-plan decision does not match recommended/rounds.",
            )
        )
    decision_provenance = plan.get("decision_provenance") or {}
    if plan and (
        not isinstance(decision_provenance, dict)
        or decision_provenance.get("basis")
        not in {"threshold_rule", "forced_override"}
    ):
        unresolved.append(
            _issue(
                "error_correction_decision_provenance_invalid",
                "Correction-plan decision provenance must name its threshold or override basis.",
            )
        )
    if recommended is False and rounds not in {0, None}:
        unresolved.append(
            _issue(
                "error_correction_inconsistent",
                "recommended=false requires rounds=0.",
            )
        )
    if recommended is True and rounds is not None and rounds < 1:
        unresolved.append(
            _issue(
                "error_correction_inconsistent",
                "recommended=true requires at least one correction round.",
            )
        )
    if plan and (
        correction.get("recommended") is not recommended
        or correction.get("rounds") != rounds
        or (
            str(correction.get("decision") or "").strip()
            and str(correction.get("decision") or "").strip().lower()
            != plan_decision
        )
    ):
        unresolved.append(
            _issue(
                "error_correction_artifact_mismatch",
                "Correction plan disagrees with the handoff decision.",
            )
        )
    if plan.get("round_assessment") is not None and (
        correction.get("round_assessment") != round_assessment
        or correction.get("downstream_action") != plan.get("downstream_action")
    ):
        unresolved.append(
            _issue(
                "error_correction_round_assessment_mismatch",
                "Correction-plan round disclosure disagrees with the design handoff.",
            )
        )
    for section_name, section in (
        ("inputs", plan_inputs),
        ("input_binding", plan_binding),
    ):
        if not isinstance(section, dict) or section.get("binding_status") != "verified":
            unresolved.append(
                _issue(
                    "error_correction_input_binding_not_verified",
                    f"Correction-plan {section_name} must be hash-bound and verified.",
                )
            )
            continue
        try:
            bound_length = int(section.get("length_bp"))
            bound_count = int(section.get("oligo_count"))
        except (TypeError, ValueError):
            bound_length = bound_count = -1
        if (
            _normalize_sha256(section.get("sequence_sha256")) != design_checksum
            or _normalize_sha256(section.get("primer_set_sha256"))
            != primer_set_sha256
            or bound_length != design_length
            or bound_count != design_count
        ):
            unresolved.append(
                _issue(
                    "error_correction_input_binding_mismatch",
                    f"Correction-plan {section_name} does not bind the selected target and primer set.",
                )
            )
    if recommended is False and plan and plan.get("protocol") is not None:
        unresolved.append(
            _issue(
                "error_correction_protocol_unexpected",
                "recommended=false requires protocol=null.",
            )
        )
    if recommended is True:
        if rounds != 1:
            unresolved.append(
                _issue(
                    "error_correction_rounds_not_supported",
                    "Only one reviewed T7E1 correction round is currently supported; "
                    "a multi-round plan requires an approved intermediate cleanup and re-amplification contract.",
                )
            )
        protocol_errors = _validate_one_round_t7e1_protocol(plan.get("protocol"))
        if protocol_errors:
            unresolved.append(
                _issue(
                    "error_correction_protocol_invalid",
                    "The one-round T7E1 protocol is incomplete or differs from the reviewed contract: "
                    + "; ".join(protocol_errors),
                )
            )
        elif rounds == 1:
            correction_protocol_values = dict(plan["protocol"])

    vector = handoff.get("vector") or {}
    # Kept in the function signature for callers that still pass the legacy
    # arguments, but never interpreted as a confirmation receipt.  A model can
    # author CLI text; only the hash-bound handoff/junction chain is trusted.
    if vector_name_override or vector_length_override:
        unresolved.append(
            _issue(
                "vector_cli_override_untrusted",
                "Invocation-time vector overrides are not accepted as user confirmation.",
            )
        )
    vector_name = str(vector.get("name") or "").strip()
    vector_length = int(vector.get("length_bp") or 0)
    vector_origin = "source"
    if not vector_name or vector_length <= 0:
        unresolved.append(
            _issue(
                "vector_unresolved",
                "Explicit vector name and length_bp are required; no scientific default is allowed.",
            )
        )

    vector_junction_path, vector_junction_issues, vector_junction_declared_hash = (
        _resolve_vector_homology_artifact(workspace, handoff)
    )
    unresolved.extend(vector_junction_issues)
    vector_junction_artifact: dict[str, Any] | None = None
    vector_sequence_sha256 = ""
    linearized_sequence_sha256 = ""
    vector_linearization: dict[str, Any] = {}
    vector_homology_arms: dict[str, Any] = {}
    vector_primer_binding: dict[str, Any] = {}
    post_pcr_insert: dict[str, Any] = {}
    assembled_construct: dict[str, Any] = {}
    vector_selection: dict[str, Any] = {}
    if vector_junction_path is None:
        unresolved.append(
            _issue(
                "vector_homology_unresolved",
                "A hash-bound vector sequence/linearization junction artifact with "
                "15-20 bp homology arms and selectable-marker evidence is required; "
                "vector name/length alone is insufficient.",
            )
        )
    else:
        try:
            junction = _load_json(vector_junction_path)
            vector_junction_artifact = _artifact(
                vector_junction_path, "vector_homology_junction", workspace
            )
            source_artifacts.append(vector_junction_artifact)
            if not vector_junction_declared_hash:
                unresolved.append(
                    _issue(
                        "vector_homology_junction_sha256_missing",
                        "design_handoff.vector must hash-bind the selected vector junction artifact.",
                    )
                )
            _check_declared_hash(
                vector_junction_path,
                vector_junction_declared_hash,
                "vector_homology_junction",
                unresolved,
            )
            vector_payload = junction.get("vector") or {}
            linearization_payload = junction.get("linearization") or {}
            arms_payload = junction.get("homology_arms") or {}
            primer_binding_payload = junction.get("primer_binding") or {}
            insert_payload = junction.get("insert") or {}
            post_payload = junction.get("expected_post_pcr_insert") or {}
            assembled_payload = junction.get("expected_assembled_construct") or {}
            selection_payload = junction.get("selection") or {}
            vector_sequence = _normalize_sequence(vector_payload.get("sequence"))
            declared_vector_sequence_sha256 = _normalize_sha256(
                vector_payload.get("sequence_sha256")
            )
            expected_junction_schema = (
                "vector_homology_junction.v2"
                if primerize_schema_version == "primerize_pca.v2"
                else "vector_homology_junction.v1"
            )
            if (
                junction.get("schema_version") != expected_junction_schema
                or vector_payload.get("topology") != "circular"
                or not vector_sequence
                or not re.fullmatch(r"[ACGT]+", vector_sequence)
                or str(vector_payload.get("name") or "") != vector_name
                or int(vector_payload.get("length_bp") or 0) != vector_length
                or len(vector_sequence) != vector_length
            ):
                unresolved.append(
                    _issue(
                        "vector_homology_identity_mismatch",
                        "Vector junction artifact schema/name/length/topology/sequence is invalid.",
                    )
                )
            vector_sequence_sha256 = _sha256_bytes(
                vector_sequence.encode("ascii")
            )
            if declared_vector_sequence_sha256 != vector_sequence_sha256:
                unresolved.append(
                    _issue(
                        "vector_sequence_sha256_mismatch",
                        "Vector sequence sha256 does not match the embedded circular sequence.",
                    )
                )

            # The junction's core-insert declaration is part of the same
            # provenance chain as its terminal homology tails.  Rebuild it
            # from the identity-bound optimized FASTA instead of trusting the
            # metadata emitted by the vector/Primerize stages.
            if (
                not isinstance(insert_payload, dict)
                or int(insert_payload.get("length_bp") or 0)
                != len(selected_sequence)
                or _normalize_sha256(insert_payload.get("sequence_sha256"))
                != core_checksum
            ):
                unresolved.append(
                    _issue(
                        "vector_insert_core_mismatch",
                        "Vector junction insert hash/length does not match the identity-bound optimized core FASTA.",
                    )
                )

            method = str(linearization_payload.get("method") or "")
            cut_positions = linearization_payload.get("cut_positions_0_based")
            valid_cuts = (
                isinstance(cut_positions, list)
                and len(cut_positions) in {1, 2}
                and len(set(cut_positions)) == len(cut_positions)
                and all(
                    isinstance(position, int)
                    and not isinstance(position, bool)
                    and 0 <= position < len(vector_sequence)
                    for position in cut_positions
                )
            )
            linearized_sequence = ""
            if valid_cuts and len(cut_positions) == 1:
                start = cut_positions[0]
                linearized_sequence = vector_sequence[start:] + vector_sequence[:start]
            elif valid_cuts:
                start, end = cut_positions
                linearized_sequence = (
                    vector_sequence[start:end]
                    if start < end
                    else vector_sequence[start:] + vector_sequence[:end]
                )
            linearized_sequence_sha256 = _sha256_bytes(
                linearized_sequence.encode("ascii")
            )
            if (
                method not in {"pcr", "inverse_pcr", "restriction_digest"}
                or not valid_cuts
                or not str(linearization_payload.get("site_label") or "").strip()
                or int(linearization_payload.get("linearized_length_bp") or 0)
                != len(linearized_sequence)
                or _normalize_sha256(
                    linearization_payload.get("linearized_sequence_sha256")
                )
                != linearized_sequence_sha256
                or linearization_payload.get("material_requirement")
                != "prelinearized_vector"
                or linearization_payload.get("ready_confirmation_required") is not True
                or linearization_payload.get("confirmation_step_id") != "S0-VECTOR"
                or linearization_payload.get("concentration_measurement_required")
                is not True
                or linearization_payload.get("integrity_confirmation_required")
                is not True
            ):
                unresolved.append(
                    _issue(
                        "vector_linearization_mismatch",
                        "Vector linearization site/hash or physical-material confirmation gate is invalid.",
                    )
                )
            vector_linearization = {
                "method": method,
                "site_label": str(linearization_payload.get("site_label") or ""),
                "cut_positions_0_based": cut_positions if valid_cuts else [],
                "linearized_length_bp": len(linearized_sequence),
                "material_requirement": linearization_payload.get(
                    "material_requirement"
                ),
                "ready_confirmation_required": linearization_payload.get(
                    "ready_confirmation_required"
                ),
                "confirmation_step_id": linearization_payload.get(
                    "confirmation_step_id"
                ),
                "concentration_measurement_required": linearization_payload.get(
                    "concentration_measurement_required"
                ),
                "integrity_confirmation_required": linearization_payload.get(
                    "integrity_confirmation_required"
                ),
            }

            def validate_arm(
                side: str,
                *,
                expected_vector_end: str,
                expected_insert_end: str,
            ) -> tuple[str, dict[str, Any]]:
                arm = arms_payload.get(side) or {}
                sequence = _normalize_sequence(arm.get("sequence"))
                length = arm.get("length_bp")
                expected_sequence = (
                    linearized_sequence[-len(sequence) :]
                    if side == "left" and sequence
                    else linearized_sequence[: len(sequence)]
                )
                digest = _sha256_bytes(sequence.encode("ascii"))
                primer_name = str(
                    (primers[0] if side == "left" and primers else primers[-1] if primers else {}).get(
                        "name"
                    )
                    or ""
                )
                if (
                    not re.fullmatch(r"[ACGT]+", sequence)
                    or not isinstance(length, int)
                    or isinstance(length, bool)
                    or length != len(sequence)
                    or not 15 <= len(sequence) <= 20
                    or arm.get("sequence_sha256") != digest
                    or arm.get("vector_end") != expected_vector_end
                    or arm.get("insert_end") != expected_insert_end
                    or sequence != expected_sequence
                    or str(arm.get("primer_name") or "") != primer_name
                ):
                    unresolved.append(
                        _issue(
                            f"vector_{side}_homology_arm_mismatch",
                            f"{side.title()} homology arm does not match the declared vector end/orientation.",
                        )
                    )
                return sequence, {
                    "sequence": sequence,
                    "length_bp": len(sequence),
                    "sequence_sha256": digest,
                    "vector_end": expected_vector_end,
                    "insert_end": expected_insert_end,
                    "primer_name": primer_name,
                }

            left_arm, left_binding = validate_arm(
                "left",
                expected_vector_end="linearized_3_prime",
                expected_insert_end="5_prime",
            )
            right_arm, right_binding = validate_arm(
                "right",
                expected_vector_end="linearized_5_prime",
                expected_insert_end="3_prime",
            )
            vector_homology_arms = {
                "left": left_binding,
                "right": right_binding,
            }
            forward_primer_sequence = _normalize_sequence(
                (primers[0] if primers else {}).get("sequence")
            )
            reverse_primer_sequence = _normalize_sequence(
                (primers[-1] if primers else {}).get("sequence")
            )
            expected_first_binding = {
                "name": str((primers[0] if primers else {}).get("name") or ""),
                "sequence_sha256": _sha256_bytes(
                    forward_primer_sequence.encode("ascii")
                ),
            }
            expected_last_binding = {
                "name": str((primers[-1] if primers else {}).get("name") or ""),
                "sequence_sha256": _sha256_bytes(
                    reverse_primer_sequence.encode("ascii")
                ),
            }
            if (
                primer_binding_payload.get("first") != expected_first_binding
                or primer_binding_payload.get("last") != expected_last_binding
                or _normalize_sha256(
                    primer_binding_payload.get("primer_set_sha256")
                )
                != primer_set_sha256
                or (
                    primerize_schema_version == "primerize_pca.v2"
                    and (
                        primer_binding_payload.get("mode") != "target_encoded"
                        or primer_binding_payload.get("status") != "hash_bound"
                        or _normalize_sha256(
                            primer_binding_payload.get("assembly_target_sha256")
                        )
                        != design_checksum
                        or _normalize_sha256(
                            primer_binding_payload.get("core_insert_sha256")
                        )
                        != core_checksum
                    )
                )
            ):
                unresolved.append(
                    _issue(
                        "vector_primer_binding_mismatch",
                        "Vector junction primer_binding does not match the hash-bound first/last Primerize rows and primer set.",
                    )
                )
            vector_primer_binding = {
                "first": expected_first_binding,
                "last": expected_last_binding,
                "primer_set_sha256": primer_set_sha256,
            }
            reverse_arm_primer_orientation = _reverse_complement(right_arm)
            expected_insert_sequence = left_arm + selected_sequence + right_arm
            if primerize_schema_version == "primerize_pca.v2":
                terminal_homology_conflict = (
                    _oligo_direction(primers[0] if primers else {}) != "F"
                    or _oligo_direction(primers[-1] if primers else {}) != "R"
                    or len(forward_primer_sequence) < 15
                    or len(reverse_primer_sequence) < 15
                    or not forward_primer_sequence.startswith(left_arm)
                    or not reverse_primer_sequence.startswith(
                        reverse_arm_primer_orientation
                    )
                    or forward_primer_sequence
                    != expected_insert_sequence[: len(forward_primer_sequence)]
                    or _reverse_complement(reverse_primer_sequence)
                    != expected_insert_sequence[-len(reverse_primer_sequence) :]
                    or (primers[0] if primers else {}).get("target_start") != 0
                    or (primers[0] if primers else {}).get("target_end")
                    != len(forward_primer_sequence)
                    or (primers[-1] if primers else {}).get("target_start")
                    != len(expected_insert_sequence) - len(reverse_primer_sequence)
                    or (primers[-1] if primers else {}).get("target_end")
                    != len(expected_insert_sequence)
                )
            else:
                forward_annealing = forward_primer_sequence[len(left_arm) :]
                reverse_annealing = reverse_primer_sequence[len(right_arm) :]
                terminal_homology_conflict = (
                    _oligo_direction(primers[0] if primers else {}) != "F"
                    or _oligo_direction(primers[-1] if primers else {}) != "R"
                    or not forward_primer_sequence.startswith(left_arm)
                    or not reverse_primer_sequence.startswith(
                        reverse_arm_primer_orientation
                    )
                    or len(forward_annealing) < 15
                    or len(reverse_annealing) < 15
                    or not selected_sequence.startswith(forward_annealing)
                    or not selected_sequence.endswith(
                        _reverse_complement(reverse_annealing)
                    )
                )
            if terminal_homology_conflict:
                unresolved.append(
                    _issue(
                        "primer_vector_homology_mismatch",
                        (
                            "Target-encoded terminal primers do not match the full reviewed composite target and vector-arm orientation."
                            if primerize_schema_version == "primerize_pca.v2"
                            else "First/last primers do not encode the vector-matched 5'/3' homology arms in the required tail orientation."
                        ),
                    )
                )
            expected_insert_sha256 = _sha256_bytes(
                expected_insert_sequence.encode("ascii")
            )
            if (
                int(post_payload.get("length_bp") or 0)
                != len(expected_insert_sequence)
                or _normalize_sha256(post_payload.get("sequence_sha256"))
                != expected_insert_sha256
                or (
                    primerize_schema_version == "primerize_pca.v2"
                    and (
                        len(expected_insert_sequence) != design_length
                        or expected_insert_sha256 != design_checksum
                        or core_start != len(left_arm)
                        or core_end != len(left_arm) + len(selected_sequence)
                    )
                )
            ):
                unresolved.append(
                    _issue(
                        "post_pcr_insert_homology_mismatch",
                        "Expected Post-PCR insert hash/length does not match left_arm + selected sequence + right_arm.",
                    )
                )
            post_pcr_insert = {
                "length_bp": len(expected_insert_sequence),
                "sequence_sha256": expected_insert_sha256,
                "core_sequence_sha256": core_checksum,
                "left_arm_sha256": left_binding["sequence_sha256"],
                "right_arm_sha256": right_binding["sequence_sha256"],
            }
            expected_assembled_sequence = linearized_sequence + selected_sequence
            expected_assembled_sha256 = _sha256_bytes(
                expected_assembled_sequence.encode("ascii")
            )
            if (
                int(assembled_payload.get("length_bp") or 0)
                != len(expected_assembled_sequence)
                or _normalize_sha256(assembled_payload.get("sequence_sha256"))
                != expected_assembled_sha256
                or assembled_payload.get("canonical_origin")
                != "linearized_vector_5_prime"
            ):
                unresolved.append(
                    _issue(
                        "assembled_construct_hash_mismatch",
                        "Expected assembled construct hash/length does not match linearized vector + selected insert (overlaps merged).",
                    )
                )
            assembled_construct = {
                "length_bp": len(expected_assembled_sequence),
                "sequence_sha256": expected_assembled_sha256,
                "canonical_origin": "linearized_vector_5_prime",
            }
            concentration = selection_payload.get(
                "working_plate_concentration_ug_ml"
            )
            if (
                not str(selection_payload.get("marker_gene") or "").strip()
                or not str(selection_payload.get("antibiotic") or "").strip()
                or not isinstance(concentration, (int, float))
                or isinstance(concentration, bool)
                or float(concentration) <= 0
                or selection_payload.get("confirmation_status") != "confirmed"
                or selection_payload.get("confirmation_basis")
                not in {"vector_map", "user_confirmed"}
            ):
                unresolved.append(
                    _issue(
                        "vector_selection_unresolved",
                        "A confirmed selectable marker, antibiotic, and positive plate concentration are required.",
                    )
                )
            vector_selection = {
                "marker_gene": str(selection_payload.get("marker_gene") or ""),
                "antibiotic": str(selection_payload.get("antibiotic") or ""),
                "working_plate_concentration_ug_ml": concentration or 0,
                "confirmation_status": selection_payload.get(
                    "confirmation_status"
                ),
                "confirmation_basis": selection_payload.get("confirmation_basis"),
            }
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            unresolved.append(_issue("vector_homology_artifact_invalid", str(exc)))

    forward_tm = float((primers[0] if primers else {}).get("tm") or 0)
    reverse_tm = float((primers[-1] if primers else {}).get("tm") or 0)
    if forward_tm <= 0 or reverse_tm <= 0:
        unresolved.append(
            _issue(
                "flanking_primer_tm_missing",
                "First and last selected primers require numeric Tm values.",
            )
        )
    mean_tm = round((forward_tm + reverse_tm) / 2, 1) if forward_tm and reverse_tm else 0

    required_policy_fields = {
        "oligo_pool": {
            "source_concentration_um",
            "working_concentration_um",
            "working_solution_volume_per_oligo_ul",
            "aliquot_per_oligo_ul",
            "target_concentration_um",
            "target_concentration_basis",
            "stock_preparation_mode",
            "stock_target_concentration_um",
            "stock_reconstitution_ul_per_label_nmole",
            "stock_confirmation_required",
            "stock_confirmation_manual_only",
            "stock_confirmation_step_id",
            "requested_working_aliquot_ul",
            "pool_container_nominal_capacity_ul",
            "pool_container_max_fill_fraction",
            "pool_container_working_capacity_ul",
            "storage_temperature_c",
        },
        "pca": {
            "master_mix_vendor",
            "master_mix_name",
            "master_mix_catalog",
            "master_mix_variant",
            "master_mix_manual_version",
            "master_mix_product_url",
            "reaction_volume_ul",
            "master_mix_ul",
            "oligo_pool_input_ul",
            "cycles",
            "initial_denaturation_temperature_c",
            "initial_denaturation_seconds",
            "denaturation_temperature_c",
            "denaturation_seconds",
            "annealing_temperature_c",
            "annealing_seconds",
            "extension_temperature_c",
            "extension_seconds_per_kb",
            "minimum_extension_seconds",
            "final_extension_temperature_c",
            "final_extension_seconds",
            "hold_temperature_c",
        },
        "bead_cleanup": {
            "bead_vendor",
            "bead_product_name",
            "bead_catalog",
            "bead_specification",
            "bead_manual_version",
            "bead_manual_url",
            "bead_ratio_evidence_url",
            "bead_to_sample_ratio",
            "equilibrate_minutes",
            "binding_minutes",
            "magnet_minutes",
            "ethanol_percent",
            "wash_volume_ul",
            "wash_count",
            "wash_wait_seconds",
            "dry_min_minutes",
            "dry_max_minutes",
            "elution_incubation_minutes",
            "pca_elution_volume_ul",
            "pca_recovery_volume_ul",
            "post_pcr_elution_volume_ul",
            "post_pcr_recovery_volume_ul",
            "product_storage_temperature_c",
            "product_storage_max_days",
        },
        "post_pcr": {
            "master_mix_vendor",
            "master_mix_name",
            "master_mix_catalog",
            "master_mix_variant",
            "master_mix_manual_version",
            "master_mix_product_url",
            "reaction_volume_ul",
            "master_mix_ul",
            "primer_concentration_um",
            "primer_working_source",
            "forward_primer_ul",
            "reverse_primer_ul",
            "template_ul",
        },
        "colony_pcr": {
            "master_mix_vendor",
            "master_mix_name",
            "master_mix_catalog",
            "master_mix_variant",
            "master_mix_manual_version",
            "master_mix_product_url",
            "screen_count_status",
            "screen_count_confirmation_step_id",
            "screen_count_manual_only",
            "positive_control_required",
            "negative_control_required",
            "reaction_count_formula",
            "master_mix_dead_volume_status",
            "reaction_volume_ul",
            "rapid_taq_master_mix_ul",
            "primer_concentration_um",
            "forward_primer_ul",
            "reverse_primer_ul",
            "water_ul",
            "initial_denaturation_temperature_c",
            "initial_denaturation_seconds",
            "denaturation_temperature_c",
            "denaturation_seconds",
            "cycles",
            "annealing_delta_from_mean_flanking_tm_c",
            "annealing_seconds",
            "extension_temperature_c",
            "extension_seconds_per_kb",
            "minimum_extension_seconds",
            "final_extension_temperature_c",
            "final_extension_seconds",
            "hold_temperature_c",
        },
        "gibson": {
            "assembly_method",
            "kit_vendor",
            "kit_name",
            "kit_catalog",
            "kit_manual_version",
            "kit_product_url",
            "kit_manual_url",
            "reaction_volume_ul",
            "buffer_ul",
            "enzyme_ul",
            "vector_target_pmol",
            "insert_target_pmol",
            "dsdna_mass_ng_per_pmol_bp",
            "incubation_temperature_c",
            "incubation_minutes",
            "post_reaction_ice_cooling_minutes",
            "transformation_deadline_minutes",
        },
        "transformation": {
            "competent_cell_vendor",
            "competent_cell_name",
            "competent_cell_catalog",
            "competent_cell_manual_version",
            "competent_cell_product_url",
            "competent_cell_manual_url",
            "protocol_variant",
            "protocol_variant_note",
            "mixing_method",
            "vortex_allowed",
            "manual_only",
            "automation_mode",
            "competent_cells_ul",
            "assembly_product_ul",
            "max_assembly_product_fraction",
            "ice_incubation_minutes",
            "heat_shock_temperature_c",
            "heat_shock_seconds",
            "post_shock_ice_minutes",
            "recovery_medium_ul",
            "recovery_temperature_c",
            "recovery_rpm",
            "recovery_minutes",
            "plate_volume_ul",
            "plate_incubation_temperature_c",
            "plate_incubation_min_hours",
            "plate_incubation_max_hours",
        },
        "handling": {
            "short_spin_seconds",
            "pool_flick_count",
            "pool_mix_count",
            "pool_mix_fraction",
            "pool_mix_volume_cap_ul",
            "pca_mix_count",
            "pca_mix_volume_ul",
            "bead_vortex_seconds",
            "bead_mix_count",
            "bead_mix_volume_ul",
            "pca_elution_mix_volume_ul",
            "post_pcr_mix_count",
            "post_pcr_mix_volume_ul",
            "post_pcr_elution_mix_volume_ul",
            "gibson_mix_count",
            "gibson_mix_volume_ul",
            "colony_mix_count",
            "colony_mix_volume_ul",
        },
    }
    for group, required_fields in required_policy_fields.items():
        values = policy_parameters.get(group)
        missing = required_fields - (values.keys() if isinstance(values, dict) else set())
        if missing:
            unresolved.append(
                _issue(
                    "parameter_policy_incomplete",
                    f"Policy group {group} is missing: {', '.join(sorted(missing))}.",
                )
            )

    oligo_policy = policy_parameters.get("oligo_pool") or {}
    pca_policy = policy_parameters.get("pca") or {}
    bead_policy = policy_parameters.get("bead_cleanup") or {}
    post_policy = policy_parameters.get("post_pcr") or {}
    colony_policy = policy_parameters.get("colony_pcr") or {}
    gibson_policy = policy_parameters.get("gibson") or {}
    handling_policy = policy_parameters.get("handling") or {}
    try:
        aliquot_per_oligo = float(oligo_policy["aliquot_per_oligo_ul"])
        source_concentration_um = float(oligo_policy["source_concentration_um"])
        working_concentration_um = float(
            oligo_policy["working_concentration_um"]
        )
        working_solution_volume_per_oligo_ul = float(
            oligo_policy["working_solution_volume_per_oligo_ul"]
        )
        target_concentration_um = float(oligo_policy["target_concentration_um"])
        stock_target_concentration_um = float(
            oligo_policy["stock_target_concentration_um"]
        )
        stock_reconstitution_ul_per_label_nmole = float(
            oligo_policy["stock_reconstitution_ul_per_label_nmole"]
        )
        requested_working_aliquot_ul = float(
            oligo_policy["requested_working_aliquot_ul"]
        )
        pool_container_nominal_capacity_ul = float(
            oligo_policy["pool_container_nominal_capacity_ul"]
        )
        pool_container_max_fill_fraction = float(
            oligo_policy["pool_container_max_fill_fraction"]
        )
        pool_container_working_capacity_ul = float(
            oligo_policy["pool_container_working_capacity_ul"]
        )
        pool_mix_fraction = float(handling_policy["pool_mix_fraction"])
        pool_mix_volume_cap_ul = float(
            handling_policy["pool_mix_volume_cap_ul"]
        )
        pca_volume = float(pca_policy["reaction_volume_ul"])
        pca_cycles = int(pca_policy["cycles"])
        pca_annealing = float(pca_policy["annealing_temperature_c"])
        pca_extension_per_kb = int(pca_policy["extension_seconds_per_kb"])
        pca_min_extension = int(pca_policy["minimum_extension_seconds"])
        colony_cycles = int(colony_policy["cycles"])
        colony_delta = float(
            colony_policy["annealing_delta_from_mean_flanking_tm_c"]
        )
        colony_extension_per_kb = int(colony_policy["extension_seconds_per_kb"])
        colony_min_extension = int(colony_policy["minimum_extension_seconds"])
        vector_target_pmol = float(gibson_policy["vector_target_pmol"])
        insert_target_pmol = float(gibson_policy["insert_target_pmol"])
        mass_factor = float(gibson_policy["dsdna_mass_ng_per_pmol_bp"])
        if min(
            aliquot_per_oligo,
            source_concentration_um,
            working_concentration_um,
            working_solution_volume_per_oligo_ul,
            target_concentration_um,
            stock_target_concentration_um,
            stock_reconstitution_ul_per_label_nmole,
            requested_working_aliquot_ul,
            pool_container_nominal_capacity_ul,
            pool_container_max_fill_fraction,
            pool_container_working_capacity_ul,
            pool_mix_fraction,
            pool_mix_volume_cap_ul,
            pca_volume,
            pca_cycles,
            pca_annealing,
            pca_extension_per_kb,
            colony_cycles,
            colony_extension_per_kb,
            vector_target_pmol,
            insert_target_pmol,
            mass_factor,
        ) <= 0:
            raise ValueError("policy parameters must be positive")
        if (
            working_concentration_um >= source_concentration_um
            or not math.isclose(
                target_concentration_um, working_concentration_um, abs_tol=1e-9
            )
            or working_solution_volume_per_oligo_ul <= aliquot_per_oligo
        ):
            raise ValueError(
                "oligo working/pool concentration or volume policy is invalid"
            )
        if oligo_policy.get("target_concentration_basis") != "aggregate_total_oligo":
            raise ValueError(
                "oligo pool target concentration must use aggregate_total_oligo basis"
            )
        if (
            oligo_policy.get("stock_preparation_mode")
            != "label_nmole_or_confirmed_stock"
            or oligo_policy.get("stock_confirmation_required") is not True
            or oligo_policy.get("stock_confirmation_manual_only") is not True
            or oligo_policy.get("stock_confirmation_step_id") != "S1-2"
            or not math.isclose(
                stock_target_concentration_um,
                source_concentration_um,
                abs_tol=1e-9,
            )
            or not math.isclose(
                stock_reconstitution_ul_per_label_nmole,
                1000.0 / stock_target_concentration_um,
                abs_tol=1e-9,
            )
        ):
            raise ValueError("oligo stock preparation/confirmation policy is invalid")
        if not 0 < pool_mix_fraction <= 1:
            raise ValueError("pool_mix_fraction must be within (0, 1]")
        if (
            not 0 < pool_container_max_fill_fraction < 1
            or not math.isclose(
                pool_container_working_capacity_ul,
                pool_container_nominal_capacity_ul
                * pool_container_max_fill_fraction,
                abs_tol=1e-9,
            )
        ):
            raise ValueError("oligo pool working-capacity policy is invalid")
    except (KeyError, TypeError, ValueError) as exc:
        unresolved.append(_issue("parameter_policy_incomplete", str(exc)))
        aliquot_per_oligo = pca_volume = pca_annealing = 0.0
        source_concentration_um = target_concentration_um = 0.0
        working_concentration_um = working_solution_volume_per_oligo_ul = 0.0
        stock_target_concentration_um = 0.0
        stock_reconstitution_ul_per_label_nmole = 0.0
        requested_working_aliquot_ul = 0.0
        pool_container_nominal_capacity_ul = 0.0
        pool_container_max_fill_fraction = 0.0
        pool_container_working_capacity_ul = 0.0
        pool_mix_fraction = pool_mix_volume_cap_ul = 0.0
        pca_cycles = colony_cycles = 0
        pca_extension_per_kb = pca_min_extension = 0
        colony_delta = 0.0
        colony_extension_per_kb = colony_min_extension = 0
        vector_target_pmol = insert_target_pmol = mass_factor = 0.0

    pca_extension = max(
        pca_min_extension,
        math.ceil(design_length / 1000) * pca_extension_per_kb,
    )
    colony_extension = max(
        colony_min_extension,
        math.ceil(design_length / 1000) * colony_extension_per_kb,
    )
    annealing_c = round(mean_tm + colony_delta) if mean_tm else 0
    linearized_vector_length = int(
        vector_linearization.get("linearized_length_bp") or 0
    )
    vector_mass_ng = round(
        vector_target_pmol * linearized_vector_length * mass_factor, 3
    )
    post_pcr_insert_length = int(post_pcr_insert.get("length_bp") or 0)
    insert_mass_ng = round(
        insert_target_pmol * post_pcr_insert_length * mass_factor, 3
    )
    stock_input_per_oligo_ul = round(
        working_solution_volume_per_oligo_ul
        * working_concentration_um
        / source_concentration_um
        if source_concentration_um
        else 0,
        3,
    )
    working_dilution_water_per_oligo_ul = round(
        working_solution_volume_per_oligo_ul - stock_input_per_oligo_ul, 3
    )
    stock_input_total_ul = round(design_count * stock_input_per_oligo_ul, 3)
    working_dilution_water_total_ul = round(
        design_count * working_dilution_water_per_oligo_ul, 3
    )
    working_solution_total_ul = round(
        design_count * working_solution_volume_per_oligo_ul, 3
    )
    working_solution_remaining_per_oligo_ul = round(
        working_solution_volume_per_oligo_ul - aliquot_per_oligo, 3
    )
    pool_final_total_ul = round(design_count * aliquot_per_oligo, 3)
    pool_per_oligo_final_um = round(
        target_concentration_um / design_count if design_count else 0, 6
    )
    pool_working_aliquot_ul = round(
        min(requested_working_aliquot_ul, pool_final_total_ul), 3
    )
    pool_remaining_ul = round(
        pool_final_total_ul - pool_working_aliquot_ul, 3
    )
    pool_mix_volume_ul = round(
        min(pool_final_total_ul * pool_mix_fraction, pool_mix_volume_cap_ul), 3
    )
    pool_mix_pipette = (
        "P20" if pool_mix_volume_ul <= 20 else "P200" if pool_mix_volume_ul <= 200 else "P1000"
    )
    if pool_final_total_ul > pool_container_working_capacity_ul:
        unresolved.append(
            _issue(
                "oligo_pool_container_capacity_exceeded",
                f"Derived oligo pool volume {pool_final_total_ul:g} μL exceeds "
                "the validated working capacity "
                f"{pool_container_working_capacity_ul:g} μL "
                f"({pool_container_max_fill_fraction:g} of nominal "
                f"{pool_container_nominal_capacity_ul:g} μL).",
            )
        )
    workflow_seed = "|".join(
        [
            gene_slug,
            core_checksum,
            design_checksum,
            str(design_count),
            vector_name,
            str(vector_length),
            vector_sequence_sha256,
            linearized_sequence_sha256,
        ]
    )
    workflow_id = "pca_assembly_" + hashlib.sha256(
        workflow_seed.encode("utf-8")
    ).hexdigest()[:16]

    handoff_ev = _artifact_evidence(handoff_artifact)
    primer_ev = _artifact_evidence(primer_artifact) if primer_artifact else {}
    fasta_ev = _artifact_evidence(fasta_artifact) if fasta_artifact else {}
    order_ev = _artifact_evidence(order_artifact) if order_artifact else {}
    correction_ev = (
        _artifact_evidence(correction_artifact) if correction_artifact else {}
    )
    vector_junction_ev = (
        _artifact_evidence(vector_junction_artifact)
        if vector_junction_artifact
        else {}
    )
    policy_ev = lambda pointer: _policy_evidence(policy_ref, pointer) if policy_ref else {}
    vector_evidence = [handoff_ev, vector_junction_ev]

    correction_protocol_manifest: dict[str, Any] | None = None
    if correction_protocol_values:
        correction_protocol_manifest = {
            **correction_protocol_values,
            "provenance": {
                field: _provenance(
                    "source",
                    [correction_ev],
                    f"error_correction_plan.v1/protocol/{field}",
                )
                for field, value in correction_protocol_values.items()
                if isinstance(value, (str, int, float, bool))
            },
        }

    def policy_group(group: str, values: dict[str, Any]) -> dict[str, Any]:
        result = dict(values)
        result["provenance"] = {
            key: _provenance(
                "source", [policy_ev(f"/parameters/{group}/{key}")]
            )
            for key, value in values.items()
            if isinstance(value, (int, float, str, bool))
        }
        return result

    oligo_manifest = policy_group("oligo_pool", oligo_policy)
    oligo_manifest.update(
        {
            "stock_input_per_oligo_ul": stock_input_per_oligo_ul,
            "working_dilution_water_per_oligo_ul": (
                working_dilution_water_per_oligo_ul
            ),
            "stock_input_total_ul": stock_input_total_ul,
            "working_dilution_water_total_ul": (
                working_dilution_water_total_ul
            ),
            "working_solution_total_ul": working_solution_total_ul,
            "working_solution_remaining_per_oligo_ul": (
                working_solution_remaining_per_oligo_ul
            ),
            "total_volume_ul": pool_final_total_ul,
            "per_oligo_final_concentration_um": pool_per_oligo_final_um,
            "working_aliquot_ul": pool_working_aliquot_ul,
            "remaining_storage_volume_ul": pool_remaining_ul,
        }
    )
    oligo_derivations = {
        "stock_input_per_oligo_ul": (
            "working_solution_volume_per_oligo_ul * working_concentration_um / source_concentration_um",
            [policy_ev("/parameters/oligo_pool")],
        ),
        "working_dilution_water_per_oligo_ul": (
            "working_solution_volume_per_oligo_ul - stock_input_per_oligo_ul",
            [policy_ev("/parameters/oligo_pool")],
        ),
        "stock_input_total_ul": (
            "primer_count * stock_input_per_oligo_ul",
            [primer_ev, policy_ev("/parameters/oligo_pool")],
        ),
        "working_dilution_water_total_ul": (
            "primer_count * working_dilution_water_per_oligo_ul",
            [primer_ev, policy_ev("/parameters/oligo_pool")],
        ),
        "working_solution_total_ul": (
            "primer_count * working_solution_volume_per_oligo_ul",
            [primer_ev, policy_ev("/parameters/oligo_pool")],
        ),
        "working_solution_remaining_per_oligo_ul": (
            "working_solution_volume_per_oligo_ul - aliquot_per_oligo_ul",
            [primer_ev, policy_ev("/parameters/oligo_pool")],
        ),
        "total_volume_ul": (
            "primer_count * aliquot_per_oligo_ul from 10 uM working solutions",
            [primer_ev, order_ev, policy_ev("/parameters/oligo_pool")],
        ),
        "per_oligo_final_concentration_um": (
            "aggregate_target_concentration_um / primer_count",
            [primer_ev, policy_ev("/parameters/oligo_pool/target_concentration_um")],
        ),
        "working_aliquot_ul": (
            "min(requested_working_aliquot_ul, total_volume_ul)",
            [primer_ev, policy_ev("/parameters/oligo_pool/requested_working_aliquot_ul")],
        ),
        "remaining_storage_volume_ul": (
            "total_volume_ul - working_aliquot_ul",
            [primer_ev, policy_ev("/parameters/oligo_pool")],
        ),
    }
    for field, (derivation, evidence) in oligo_derivations.items():
        oligo_manifest["provenance"][field] = _provenance(
            "derived", evidence, derivation
        )

    pca_manifest = policy_group("pca", pca_policy)
    pca_manifest["extension_seconds"] = pca_extension
    pca_manifest["water_ul"] = round(
        pca_volume
        - float(pca_policy.get("master_mix_ul") or 0)
        - float(pca_policy.get("oligo_pool_input_ul") or 0),
        3,
    )
    pca_manifest["provenance"]["extension_seconds"] = _provenance(
        "derived",
        [
            primer_ev,
            vector_junction_ev,
            policy_ev("/parameters/pca/extension_seconds_per_kb"),
        ],
        "max(minimum_extension_seconds, ceil(assembly_target_length_bp/1000) * extension_seconds_per_kb)",
    )
    pca_manifest["provenance"]["water_ul"] = _provenance(
        "derived",
        [policy_ev("/parameters/pca")],
        "reaction_volume_ul - master_mix_ul - oligo_pool_input_ul",
    )

    bead_manifest = policy_group("bead_cleanup", bead_policy)
    bead_manifest["pca_bead_volume_ul"] = round(
        pca_volume * float(bead_policy.get("bead_to_sample_ratio") or 0), 3
    )
    bead_manifest["post_pcr_bead_volume_ul"] = round(
        float(post_policy.get("reaction_volume_ul") or 0)
        * float(bead_policy.get("bead_to_sample_ratio") or 0),
        3,
    )
    bead_manifest["provenance"]["pca_bead_volume_ul"] = _provenance(
        "derived",
        [
            policy_ev("/parameters/pca/reaction_volume_ul"),
            policy_ev("/parameters/bead_cleanup/bead_to_sample_ratio"),
        ],
        "pca.reaction_volume_ul * bead_to_sample_ratio",
    )
    bead_manifest["provenance"]["post_pcr_bead_volume_ul"] = _provenance(
        "derived",
        [
            policy_ev("/parameters/post_pcr/reaction_volume_ul"),
            policy_ev("/parameters/bead_cleanup/bead_to_sample_ratio"),
        ],
        "post_pcr.reaction_volume_ul * bead_to_sample_ratio",
    )

    post_manifest = policy_group("post_pcr", post_policy)
    post_manifest["forward_primer_name"] = str(
        (primers[0] if primers else {}).get("name") or ""
    )
    post_manifest["reverse_primer_name"] = str(
        (primers[-1] if primers else {}).get("name") or ""
    )
    post_manifest["water_ul"] = round(
        float(post_policy.get("reaction_volume_ul") or 0)
        - float(post_policy.get("master_mix_ul") or 0)
        - float(post_policy.get("forward_primer_ul") or 0)
        - float(post_policy.get("reverse_primer_ul") or 0)
        - float(post_policy.get("template_ul") or 0),
        3,
    )
    post_manifest["provenance"]["water_ul"] = _provenance(
        "derived",
        [policy_ev("/parameters/post_pcr")],
        "reaction_volume_ul - master_mix_ul - forward_primer_ul - "
        "reverse_primer_ul - template_ul",
    )
    for field in ("forward_primer_name", "reverse_primer_name"):
        post_manifest["provenance"][field] = _provenance(
            "source",
            [primer_ev, order_ev],
            "first/last hash-bound Primerize and order row",
        )

    colony_manifest = policy_group("colony_pcr", colony_policy)
    colony_manifest["annealing_temperature_c"] = annealing_c
    colony_manifest["extension_seconds"] = colony_extension
    colony_manifest["provenance"]["annealing_temperature_c"] = _provenance(
        "derived",
        [
            primer_ev,
            policy_ev(
                "/parameters/colony_pcr/annealing_delta_from_mean_flanking_tm_c"
            ),
        ],
        "round(mean(first_primer_tm,last_primer_tm) + policy_delta)",
    )
    colony_manifest["provenance"]["extension_seconds"] = _provenance(
        "derived",
        [
            primer_ev,
            vector_junction_ev,
            policy_ev("/parameters/colony_pcr/extension_seconds_per_kb"),
        ],
        "max(minimum_extension_seconds, ceil(assembly_target_length_bp/1000) * extension_seconds_per_kb)",
    )

    gibson_manifest = policy_group("gibson", gibson_policy)
    gibson_manifest.update(
        {
            "vector_target_mass_ng": vector_mass_ng,
            "insert_target_mass_ng": insert_mass_ng,
            "vector_volume_formula": f"{vector_mass_ng:g} / C_vector",
            "insert_volume_formula": f"{insert_mass_ng:g} / C_insert",
            "water_volume_formula": (
                f"{float(gibson_policy.get('reaction_volume_ul') or 0) - float(gibson_policy.get('buffer_ul') or 0) - float(gibson_policy.get('enzyme_ul') or 0):g} - X - Y"
            ),
        }
    )
    gibson_manifest["provenance"].update(
        {
            "vector_target_mass_ng": _provenance(
                "derived",
                [vector_junction_ev, policy_ev("/parameters/gibson")],
                "vector_target_pmol * linearized_vector_length_bp * dsdna_mass_ng_per_pmol_bp",
            ),
            "insert_target_mass_ng": _provenance(
                "derived",
                [fasta_ev, vector_junction_ev, policy_ev("/parameters/gibson")],
                "insert_target_pmol * post_pcr_insert_length_bp * dsdna_mass_ng_per_pmol_bp",
            ),
            "vector_volume_formula": _provenance(
                "derived",
                [handoff_ev, policy_ev("/parameters/gibson")],
                "vector_target_mass_ng / measured C_vector",
            ),
            "insert_volume_formula": _provenance(
                "derived",
                [fasta_ev, policy_ev("/parameters/gibson")],
                "insert_target_mass_ng / measured C_insert",
            ),
            "water_volume_formula": _provenance(
                "derived",
                [policy_ev("/parameters/gibson")],
                "reaction_volume_ul - buffer_ul - enzyme_ul - X - Y",
            ),
        }
    )

    handling_manifest = policy_group("handling", handling_policy)
    handling_manifest.update(
        {
            "pool_mix_volume_ul": pool_mix_volume_ul,
            "pool_mix_pipette": pool_mix_pipette,
        }
    )
    handling_manifest["provenance"].update(
        {
            "pool_mix_volume_ul": _provenance(
                "derived",
                [primer_ev, policy_ev("/parameters/handling")],
                "min(oligo_pool.total_volume_ul * pool_mix_fraction, pool_mix_volume_cap_ul)",
            ),
            "pool_mix_pipette": _provenance(
                "derived",
                [primer_ev, policy_ev("/parameters/handling")],
                "smallest supported pipette whose nominal maximum covers pool_mix_volume_ul",
            ),
        }
    )

    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "workflow_type": WORKFLOW_TYPE,
        "workflow_id": workflow_id,
        "status": "blocked" if unresolved else "ready",
        "identity": {
            "gene_id": gene_id,
            "gene_slug": gene_slug,
            "accession": gene.get("accession"),
            "source_organism": gene.get("source_organism"),
            "expression_host": gene.get("expression_host"),
            "sequence_record_id": selected_record_id
            or primer_design.get("source_record_id"),
            "sequence_length_bp": core_length,
            "sequence_checksum": core_checksum,
            "sequence_identity_artifact": identity_artifact,
            "sequence_identity_approval_artifact": identity_approval_artifact,
            "sequence_identity_binding": identity_binding,
        },
        "design": {
            "assembly_strategy": strategy,
            "primerize_schema_version": primerize_schema_version,
            "target_scope": target_scope,
            "assembly_target_length_bp": design_length,
            "assembly_target_checksum": design_checksum,
            "core_insert_length_bp": core_length,
            "core_insert_checksum": core_checksum,
            "core_start_0_based": core_start,
            "core_end_0_based": core_end,
            "primer_count": design_count,
            "order_row_count": order_count,
            "primer_set_sha256": primer_set_sha256,
            "order_sequence_list_sha256": order_sequence_list_sha256,
            "flanking_primers": {
                "forward_name": (primers[0] if primers else {}).get("name"),
                "forward_tm_c": forward_tm,
                "reverse_name": (primers[-1] if primers else {}).get("name"),
                "reverse_tm_c": reverse_tm,
                "mean_tm_c": mean_tm,
            },
        },
        "vector": {
            "name": vector_name,
            "length_bp": vector_length,
            "source": "design_handoff",
            "sequence_sha256": vector_sequence_sha256,
            "linearized_sequence_sha256": linearized_sequence_sha256,
            "homology_junction_artifact": vector_junction_artifact,
            "linearization": vector_linearization,
            "homology_arms": vector_homology_arms,
            "primer_binding": vector_primer_binding,
            "post_pcr_insert": post_pcr_insert,
            "assembled_construct": assembled_construct,
            "selection": vector_selection,
            "provenance": _provenance(
                vector_origin,
                vector_evidence,
                "design_handoff.vector",
            ),
        },
        "error_correction": {
            "assessed": correction.get("assessed") is True and bool(plan),
            "recommended": recommended,
            "rounds": rounds,
            "round_assessment": round_assessment,
            "reason": plan.get("reason") or correction.get("reason"),
            "downstream_action": plan.get("downstream_action")
            or correction.get("downstream_action"),
            "provenance": _provenance(
                "source" if correction_ev else "unresolved",
                [correction_ev] if correction_ev else [],
                "Hash-bound error_correction_plan.v1 decision",
            ),
        },
        "protocol_parameters": {
            "oligo_pool": oligo_manifest,
            "pca": pca_manifest,
            "bead_cleanup": bead_manifest,
            "post_pcr": post_manifest,
            "colony_pcr": colony_manifest,
            "gibson": gibson_manifest,
            "transformation": policy_group("transformation", policy_parameters.get("transformation") or {}),
            "handling": handling_manifest,
            "selection": {
                **vector_selection,
                "provenance": {
                    field: _provenance(
                        "source",
                        [vector_junction_ev],
                        "hash-bound vector homology junction selection",
                    )
                    for field, value in vector_selection.items()
                    if isinstance(value, (str, int, float, bool))
                },
            },
            **(
                {"error_correction": correction_protocol_manifest}
                if correction_protocol_manifest is not None
                else {}
            ),
        },
        "parameter_policy": policy_ref,
        "source_artifacts": source_artifacts,
        "discrepancies": discrepancies,
        "unresolved": unresolved,
    }
    return manifest


def validated_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    """Validate both blocked and ready payloads against the shared contract."""

    _ensure_contract_import_path()
    from contracts.code_design import ProtocolParameterManifest

    return ProtocolParameterManifest.model_validate(manifest).model_dump(mode="json")


def write_manifest(path: Path, manifest: dict[str, Any]) -> None:
    validated = validated_manifest(manifest)
    if path.is_symlink():
        raise ValueError(f"refusing to overwrite output symlink: {path}")
    parent = path.parent.resolve(strict=True)
    destination = parent / path.name
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(parent)
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(validated, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        if destination.is_symlink():
            raise ValueError(f"refusing to overwrite output symlink: {path}")
        os.replace(temporary, destination)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def require_ready(manifest: dict[str, Any]) -> None:
    validated = validated_manifest(manifest)
    if validated.get("status") != "ready" or validated.get("unresolved"):
        raise ParameterResolutionError(validated)


__all__ = [
    "ParameterResolutionError",
    "POLICY_RESOURCE",
    "SCHEMA_VERSION",
    "WORKFLOW_TYPE",
    "build_protocol_parameter_manifest",
    "require_ready",
    "sha256_file",
    "validated_manifest",
    "write_manifest",
]
