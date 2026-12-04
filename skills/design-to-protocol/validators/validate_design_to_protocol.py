#!/usr/bin/env python3
"""Validate design-to-protocol outputs."""

from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.util
import json
import math
import re
import sys
import tempfile
from pathlib import Path


def _fatal(message: str) -> None:
    print(message)
    sys.exit(1)


def _slug(value: str) -> str:
    safe = "".join(ch.lower() if ch.isalnum() else "_" for ch in value.strip())
    while "__" in safe:
        safe = safe.replace("__", "_")
    return safe.strip("_")


def _is_placeholder(value: object) -> bool:
    return _slug(str(value) if value is not None else "") in {
        "",
        "gene",
        "unknown",
        "unknown_gene",
        "none",
        "none_gene",
        "null",
    }


def _sha256_file(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _normalize_sequence(value: object) -> str:
    return re.sub(r"\s+", "", str(value or "")).upper()


def _oligo_direction(oligo: dict) -> str:
    explicit = str(oligo.get("direction") or "").strip().upper()
    if explicit in {"F", "FORWARD"}:
        return "F"
    if explicit in {"R", "REVERSE"}:
        return "R"
    match = re.search(
        r"(?:^|[-_])(\d+)([FR])$", str(oligo.get("name") or "").upper()
    )
    return match.group(2) if match else ""


def _oligo_set_checksum(oligos: list[dict]) -> str:
    canonical = "".join(
        "\t".join(
            (
                str(index),
                str(oligo.get("name") or ""),
                _oligo_direction(oligo),
                _normalize_sequence(oligo.get("sequence")),
            )
        )
        + "\n"
        for index, oligo in enumerate(oligos, start=1)
    )
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _order_sequence_list_checksum(oligos: list[dict]) -> str:
    canonical = "".join(
        "\t".join(
            (
                str(index),
                str(oligo.get("name") or ""),
                _normalize_sequence(oligo.get("sequence")),
            )
        )
        + "\n"
        for index, oligo in enumerate(oligos, start=1)
    )
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _read_order_rows(path: Path) -> list[dict]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        fields = {str(name).strip().lower(): name for name in reader.fieldnames or []}
        if "name" not in fields or "sequence" not in fields:
            _fatal("FATAL: order CSV requires Name and Sequence columns")
        return [
            {
                "name": row.get(fields["name"]) or "",
                "sequence": row.get(fields["sequence"]) or "",
            }
            for row in reader
            if any(str(value or "").strip() for value in row.values())
        ]


def _workspace_file(workspace: Path, value: object) -> Path:
    candidate = Path(str(value or ""))
    if not candidate.is_absolute():
        candidate = workspace / candidate
    resolved = candidate.resolve()
    try:
        resolved.relative_to(workspace.resolve())
    except ValueError:
        _fatal(f"FATAL: artifact path escapes workspace: {value}")
    if not resolved.is_file():
        _fatal(f"FATAL: artifact file not found: {value}")
    return resolved


def main() -> None:
    parser = argparse.ArgumentParser(description="Validate design-to-protocol outputs")
    parser.add_argument("--workspace", required=True)
    args = parser.parse_args()

    workspace = Path(args.workspace)
    handoff_path = workspace / "design_handoff.json"
    if not handoff_path.exists():
        _fatal("FATAL: design_handoff.json not found")
    handoff = json.loads(handoff_path.read_text(encoding="utf-8"))

    context_path = workspace / "experiment_context.json"
    if not context_path.exists():
        _fatal("FATAL: experiment_context.json not found")

    context = json.loads(context_path.read_text(encoding="utf-8"))
    required_keys = [
        "schema_version",
        "generated_by",
        "stage",
        "assembly_strategy",
        "gene",
        "source_artifacts",
        "protocol",
        "next_skill",
        "next_review",
    ]
    missing = [key for key in required_keys if key not in context]
    if missing:
        _fatal(f"FATAL: experiment_context.json missing keys: {', '.join(missing)}")

    manifest_path = workspace / "protocol_parameter_manifest.json"
    if not manifest_path.exists():
        _fatal("FATAL: protocol_parameter_manifest.json not found")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    project_root = Path(__file__).resolve().parents[3]
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))
    try:
        from contracts.code_design import ProtocolParameterManifest

        manifest = ProtocolParameterManifest.model_validate(manifest).model_dump(
            mode="json"
        )
    except Exception as exc:
        _fatal(f"FATAL: protocol parameter manifest contract violation: {exc}")
    if manifest.get("schema_version") != "protocol_parameter_manifest.v1":
        _fatal("FATAL: unsupported protocol parameter manifest schema")
    if manifest.get("workflow_type") != "PCA_ASSEMBLY_V1":
        _fatal("FATAL: unsupported workflow_type in parameter manifest")
    if manifest.get("status") != "ready" or manifest.get("unresolved"):
        _fatal("FATAL: protocol parameter manifest is blocked or unresolved")

    policy_ref = manifest.get("parameter_policy") or {}
    policy_path_value = str(policy_ref.get("resource_path") or "")
    if policy_path_value != (
        "skills/protocol-to-manual-sop/contracts/"
        "pca_assembly_v1_parameter_policy.json"
    ):
        _fatal("FATAL: parameter manifest does not reference the product PCA policy")
    policy_path = (project_root / policy_path_value).resolve()
    try:
        policy_path.relative_to(project_root)
    except ValueError:
        _fatal("FATAL: parameter policy path escapes project root")
    if not policy_path.is_file() or policy_ref.get("sha256") != _sha256_file(
        policy_path
    ):
        _fatal("FATAL: product PCA parameter policy hash mismatch")
    try:
        policy_payload = json.loads(policy_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _fatal(f"FATAL: product PCA parameter policy is unreadable: {exc}")
    manifest_parameters = manifest.get("protocol_parameters") or {}
    for group, expected_values in (policy_payload.get("parameters") or {}).items():
        actual_values = manifest_parameters.get(group) or {}
        for field, expected in expected_values.items():
            actual = actual_values.get(field)
            if isinstance(expected, (int, float)) and not isinstance(expected, bool):
                matches = isinstance(actual, (int, float)) and math.isclose(
                    float(actual), float(expected), abs_tol=1e-9
                )
            else:
                matches = actual == expected
            if not matches:
                _fatal(
                    "FATAL: manifest parameter drifts from product policy: "
                    f"{group}.{field} expected={expected!r} actual={actual!r}"
                )

    for artifact in manifest.get("source_artifacts") or []:
        artifact_path = _workspace_file(workspace, artifact.get("path"))
        expected_hash = str(artifact.get("sha256") or "")
        if not expected_hash or _sha256_file(artifact_path) != expected_hash:
            _fatal(f"FATAL: source artifact hash mismatch: {artifact_path.name}")

    generator_path = (
        project_root
        / "skills"
        / "design-to-protocol"
        / "scripts"
        / "protocol_parameter_manifest.py"
    )
    try:
        spec = importlib.util.spec_from_file_location(
            "_m4_protocol_parameter_manifest", generator_path
        )
        if spec is None or spec.loader is None:
            raise RuntimeError("cannot load protocol parameter manifest generator")
        generator = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(generator)
        vector = manifest.get("vector") or {}
        if vector.get("source") == "command_line_override":
            _fatal(
                "FATAL: command-line vector overrides are not trusted confirmation evidence"
            )
        rebuilt = generator.build_protocol_parameter_manifest(
            workspace=workspace.resolve(),
            handoff_path=handoff_path.resolve(),
        )
        rebuilt = generator.validated_manifest(rebuilt)
    except Exception as exc:
        _fatal(f"FATAL: cannot independently rebuild parameter manifest: {exc}")
    if rebuilt.get("status") != "ready" or rebuilt != manifest:
        _fatal(
            "FATAL: protocol parameter manifest differs from independently rebuilt source truth"
        )

    artifacts_by_role: dict[str, list[Path]] = {}
    for artifact in manifest.get("source_artifacts") or []:
        artifacts_by_role.setdefault(str(artifact.get("role") or ""), []).append(
            _workspace_file(workspace, artifact.get("path"))
        )
    primer_paths = artifacts_by_role.get("primer_design") or []
    order_paths = artifacts_by_role.get("oligo_order") or []
    if len(primer_paths) != 1 or len(order_paths) != 1:
        _fatal("FATAL: semantic validation requires one Primerize JSON and one order CSV")
    primer_payload = json.loads(primer_paths[0].read_text(encoding="utf-8"))
    primer_rows = primer_payload.get("primers") or []
    if not isinstance(primer_rows, list) or not primer_rows:
        _fatal("FATAL: Primerize artifact has no primer rows")
    order_rows = _read_order_rows(order_paths[0])
    recomputed_primer_hash = _oligo_set_checksum(primer_rows)
    recomputed_primer_order_hash = _order_sequence_list_checksum(primer_rows)
    recomputed_csv_primer_hash = _oligo_set_checksum(order_rows)
    recomputed_order_hash = _order_sequence_list_checksum(order_rows)
    design_hashes = manifest.get("design") or {}
    if not (
        recomputed_primer_hash
        == recomputed_csv_primer_hash
        == design_hashes.get("primer_set_sha256")
        == primer_payload.get("primer_set_sha256")
    ):
        _fatal("FATAL: Primerize/order/manifest primer_set_sha256 mismatch")
    if not (
        recomputed_primer_order_hash
        == recomputed_order_hash
        == design_hashes.get("order_sequence_list_sha256")
    ):
        _fatal("FATAL: Primerize/order/manifest order_sequence_list_sha256 mismatch")
    for container_name, container in (
        ("assembly_design", handoff.get("assembly_design") or {}),
        ("order_summary", handoff.get("order_summary") or {}),
    ):
        if container.get("primer_set_sha256") != recomputed_primer_hash:
            _fatal(f"FATAL: {container_name}.primer_set_sha256 mismatch")
        if container.get("order_sequence_list_sha256") != recomputed_order_hash:
            _fatal(f"FATAL: {container_name}.order_sequence_list_sha256 mismatch")

    identity_binding = (manifest.get("identity") or {}).get(
        "sequence_identity_binding"
    ) or {}
    identity_roles = {
        artifact.get("role") for artifact in manifest.get("source_artifacts") or []
    }
    if "sequence_identity" in identity_roles and identity_binding.get("status") not in {
        "direct",
        "derived_through_optimization",
    }:
        _fatal("FATAL: SequenceIdentityV3 artifact is not bound to primer input")

    gene_info = handoff.get("gene_info") or {}
    required_gene_info = ["gene_id", "gene_slug", "assembly_strategy", "oligo_count"]
    missing_gene_info = [key for key in required_gene_info if _is_placeholder(gene_info.get(key))]
    if missing_gene_info:
        _fatal(f"FATAL: design_handoff.gene_info missing identity keys: {', '.join(missing_gene_info)}")
    optional_gene_info = ["accession", "source_organism", "expression_host"]
    missing_optional = [
        key for key in optional_gene_info if _is_placeholder(gene_info.get(key))
    ]

    context_gene = context.get("gene") or {}
    identity = manifest.get("identity") or {}
    design = manifest.get("design") or {}
    context_slug = context_gene.get("gene_slug")
    if _is_placeholder(context_slug):
        _fatal("FATAL: experiment_context.gene.gene_slug is empty or placeholder")
    handoff_slug = str(gene_info.get("gene_slug") or "")
    if str(context_slug) != handoff_slug or str(context_slug) != identity.get("gene_slug"):
        _fatal(
            "FATAL: gene_slug mismatch across handoff, parameter manifest, and context"
        )

    expected_length = int(identity.get("sequence_length_bp") or 0)
    expected_count = int(design.get("primer_count") or 0)
    if expected_length <= 0 or expected_count <= 0:
        _fatal("FATAL: manifest identity/design counts must be positive")
    if int(context_gene.get("gene_length_bp") or 0) != expected_length:
        _fatal("FATAL: context gene length does not match parameter manifest")
    if int(context_gene.get("oligo_count") or 0) != expected_count:
        _fatal("FATAL: context oligo count does not match parameter manifest")
    if context_gene.get("sequence_checksum") != identity.get("sequence_checksum"):
        _fatal("FATAL: context sequence checksum does not match parameter manifest")
    expected_target_length = int(
        design.get("assembly_target_length_bp") or expected_length
    )
    expected_target_checksum = (
        design.get("assembly_target_checksum")
        or identity.get("sequence_checksum")
    )
    if design.get("primerize_schema_version") == "primerize_pca.v2":
        context_target = context.get("pca_target") or {}
        if (
            context_target.get("scope") != "expected_post_pcr_insert"
            or int(context_target.get("length_bp") or 0)
            != expected_target_length
            or context_target.get("sequence_checksum")
            != expected_target_checksum
            or int(context_target.get("core_insert_length_bp") or 0)
            != expected_length
            or context_target.get("core_insert_checksum")
            != identity.get("sequence_checksum")
        ):
            _fatal(
                "FATAL: context does not preserve the v2 PCA-target/core-insert binding"
            )

    manifest_ref = context.get("parameter_manifest") or {}
    if manifest_ref.get("file") != manifest_path.name:
        _fatal("FATAL: context does not reference protocol_parameter_manifest.json")
    if manifest_ref.get("sha256") != _sha256_file(manifest_path):
        _fatal("FATAL: context parameter manifest hash mismatch")

    protocol_file = context.get("protocol", {}).get("file")
    if not protocol_file:
        _fatal("FATAL: experiment_context.protocol.file is empty")
    if protocol_file == "gene_experiment_protocol.md" or not protocol_file.startswith(f"{handoff_slug}_"):
        _fatal(f"FATAL: protocol filename must start with gene_slug '{handoff_slug}': {protocol_file}")

    protocol_path = _workspace_file(workspace, protocol_file)
    protocol_hash = (context.get("protocol") or {}).get("sha256")
    if protocol_hash != _sha256_file(protocol_path):
        _fatal("FATAL: context protocol hash mismatch")

    protocol_text = protocol_path.read_text(encoding="utf-8")
    date_match = re.search(
        r"^>\s*\*\*Generated\*\*:\s*(\d{4}-\d{2}-\d{2})\s*$",
        protocol_text,
        flags=re.MULTILINE,
    )
    if date_match is None:
        _fatal("FATAL: protocol is missing deterministic generated date")
    fill_script = (
        project_root / "skills" / "pca-protocol-gen" / "scripts" / "fill_protocol.py"
    )
    try:
        spec = importlib.util.spec_from_file_location("_m4_fill_protocol", fill_script)
        if spec is None or spec.loader is None:
            raise RuntimeError("cannot load deterministic protocol renderer")
        fill_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fill_module)
        expected_params = fill_module.compute_params(handoff, manifest)
        with tempfile.TemporaryDirectory(prefix="m4-protocol-validate-") as tmp_dir:
            rendered_path = Path(tmp_dir) / "expected_protocol.md"
            fill_module.write_filled_protocol(
                expected_params,
                str(rendered_path),
                generated_date=date_match.group(1),
            )
            expected_protocol_text = rendered_path.read_text(encoding="utf-8")
    except Exception as exc:
        _fatal(f"FATAL: cannot deterministically re-render protocol: {exc}")
    if protocol_text.rstrip() != expected_protocol_text.rstrip():
        _fatal(
            "FATAL: protocol body differs from deterministic parameter-manifest rendering"
        )

    required_literals = [
        f"{expected_length} bp",
        f"{expected_target_length} bp",
        f"| Oligo count | {expected_count} |",
        str((manifest.get("vector") or {}).get("name") or ""),
        f"{int((manifest.get('vector') or {}).get('length_bp') or 0)} bp",
    ]
    for literal in required_literals:
        if not literal or literal not in protocol_text:
            _fatal(f"FATAL: protocol does not contain canonical parameter: {literal}")

    gibson = (manifest.get("protocol_parameters") or {}).get("gibson") or {}
    for field, expected in {
        "assembly_method": "clonexpress_ii",
        "kit_vendor": "Vazyme",
        "kit_name": "ClonExpress II One Step Cloning Kit",
        "kit_catalog": "C112",
    }.items():
        if gibson.get(field) != expected:
            _fatal(f"FATAL: ClonExpress II product binding mismatch: {field}")
    transformation = (
        (manifest.get("protocol_parameters") or {}).get("transformation") or {}
    )
    for field, expected in {
        "competent_cell_vendor": "Vazyme",
        "competent_cell_name": "Fast-T1 Chemically Competent Cell",
        "competent_cell_catalog": "C505",
    }.items():
        if transformation.get(field) != expected:
            _fatal(f"FATAL: competent-cell product binding mismatch: {field}")
    vector_mass = float(gibson.get("vector_target_mass_ng") or 0)
    insert_mass = float(gibson.get("insert_target_mass_ng") or 0)
    vector_pmol = float(gibson.get("vector_target_pmol") or 0)
    insert_pmol = float(gibson.get("insert_target_pmol") or 0)
    mass_factor = float(gibson.get("dsdna_mass_ng_per_pmol_bp") or 0)
    vector_length = int(
        (((manifest.get("vector") or {}).get("linearization") or {}).get(
            "linearized_length_bp"
        ))
        or 0
    )
    insert_length = int(
        ((manifest.get("vector") or {}).get("post_pcr_insert") or {}).get(
            "length_bp"
        )
        or 0
    )
    if not math.isclose(
        vector_mass, vector_pmol * vector_length * mass_factor, abs_tol=0.001
    ):
        _fatal(
            "FATAL: manifest ClonExpress II vector mass violates "
            "pmol*linearized_backbone_bp*mass_factor"
        )
    if not math.isclose(
        insert_mass, insert_pmol * insert_length * mass_factor, abs_tol=0.001
    ):
        _fatal("FATAL: manifest ClonExpress II insert mass violates pmol*bp*mass_factor")
    for mass in (vector_mass, insert_mass):
        if f"{mass:g}" not in protocol_text:
            _fatal(f"FATAL: protocol is missing ClonExpress II target mass {mass:g} ng")

    pca = (manifest.get("protocol_parameters") or {}).get("pca") or {}
    colony = (manifest.get("protocol_parameters") or {}).get("colony_pcr") or {}
    protocol_literals = [
        f"PCR program ({int(pca.get('cycles') or 0)} cycles)",
        f"{float(pca.get('annealing_temperature_c') or 0):g}°C",
        f"{int(pca.get('extension_seconds') or 0)} sec",
        f"{float(colony.get('annealing_temperature_c') or 0):g}°C",
    ]
    for literal in protocol_literals:
        if literal not in protocol_text:
            _fatal(f"FATAL: protocol is missing provenance-bound parameter {literal}")

    correction = manifest.get("error_correction") or {}
    correction_markers = (
        "T7 Endonuclease",
        "T7 Error-Correction Reaction",
        "Slow-Annealing PCA Product",
    )
    if correction.get("recommended") is False:
        leaked = [marker for marker in correction_markers if marker in protocol_text]
        if leaked:
            _fatal(
                "FATAL: error correction is not recommended but protocol contains: "
                + ", ".join(leaked)
            )
    elif correction.get("recommended") is True:
        if correction.get("rounds") != 1:
            _fatal("FATAL: only one reviewed error-correction round is supported")
        missing = [
            marker for marker in correction_markers if marker not in protocol_text
        ]
        if missing:
            _fatal(
                "FATAL: error correction is required but protocol is missing: "
                + ", ".join(missing)
            )
        if "Phase 4-6: Not Performed" in protocol_text:
            _fatal("FATAL: correction=true protocol contains a skipped-branch marker")
    else:
        _fatal("FATAL: error correction decision must be explicit")

    print(
        json.dumps(
            {
                "status": "success",
                "protocol_file": protocol_file,
                "context_file": str(context_path.name),
                "gene_slug": handoff_slug,
                "workflow_id": manifest.get("workflow_id"),
                "parameter_manifest": manifest_path.name,
                "parameter_manifest_sha256": _sha256_file(manifest_path),
                "protocol_sha256": _sha256_file(protocol_path),
                "gene_length_bp": expected_length,
                "assembly_target_length_bp": expected_target_length,
                "oligo_count": expected_count,
                "error_correction_included": correction.get("recommended") is True,
                "missing_optional_identity_fields": missing_optional,
                "warnings": (
                    [
                        "Optional provenance metadata is incomplete; protocol parameters remain valid."
                    ]
                    if missing_optional
                    else []
                ),
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
