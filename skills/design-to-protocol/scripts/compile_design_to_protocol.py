#!/usr/bin/env python3
"""Compile design_handoff.json into experiment protocol + experiment_context."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from protocol_parameter_manifest import (
    ParameterResolutionError,
    build_protocol_parameter_manifest,
    require_ready,
    sha256_file,
    write_manifest,
)

_REVIEW_CONTRACT_PATH = Path(__file__).resolve().parent.parent / "contracts" / "review_interactions.v1.json"
_REVIEW_CONTRACT_RELATIVE_PATH = "skills/design-to-protocol/contracts/review_interactions.v1.json"
_REVIEW_CONTRACT_ID = "design-to-protocol.review-interactions.v1"


def _review_interaction() -> tuple[dict, dict[str, str]]:
    content = _REVIEW_CONTRACT_PATH.read_bytes()
    payload = json.loads(content.decode("utf-8"))
    interaction = (payload.get("interactions") or {}).get("protocol_complete")
    if (
        payload.get("schema_version") != "skill_interaction_contract.v1"
        or payload.get("contract_id") != _REVIEW_CONTRACT_ID
        or payload.get("owner_skill") != "design-to-protocol"
        or not isinstance(interaction, dict)
        or interaction.get("kind") != "review"
        or interaction.get("review_type") != "protocol_review"
    ):
        raise ValueError("protocol_review_contract_invalid")
    binding = {
        "schema_version": "skill_interaction_binding.v1",
        "contract_id": _REVIEW_CONTRACT_ID,
        "interaction_id": "protocol_complete",
        "owner_skill": "design-to-protocol",
        "path": _REVIEW_CONTRACT_RELATIVE_PATH,
        "sha256": "sha256:" + hashlib.sha256(content).hexdigest(),
    }
    return interaction, binding


def _slug(value: str) -> str:
    safe = "".join(ch.lower() if ch.isalnum() else "_" for ch in value.strip())
    while "__" in safe:
        safe = safe.replace("__", "_")
    return safe.strip("_")


_PLACEHOLDER_SLUGS = {"", "gene", "unknown", "unknown_gene", "none", "none_gene", "null"}


def _is_placeholder(value: object) -> bool:
    return _slug(str(value) if value is not None else "") in _PLACEHOLDER_SLUGS


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _workspace_file(workspace: Path, value: str | Path) -> Path:
    raw = Path(value)
    candidate = raw if raw.is_absolute() else workspace / raw
    try:
        resolved = candidate.resolve(strict=True)
        resolved.relative_to(workspace)
    except (OSError, ValueError) as exc:
        raise ValueError(f"input path escapes workspace or is missing: {value}") from exc
    if not resolved.is_file():
        raise ValueError(f"input is not a file: {value}")
    return resolved


def _workspace_output(workspace: Path, value: str, default: Path) -> Path:
    workspace = workspace.resolve(strict=True)
    raw = Path(value) if value else default
    candidate = raw if raw.is_absolute() else workspace / raw
    candidate = Path(os.path.abspath(candidate))
    try:
        relative_parent = candidate.parent.relative_to(workspace)
    except ValueError as exc:
        raise ValueError(f"output path must stay inside workspace: {candidate}") from exc
    cursor = workspace
    for part in relative_parent.parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise ValueError(f"output parent must not be a symlink: {cursor}")
        if cursor.exists():
            if not cursor.is_dir():
                raise ValueError(f"output parent is not a directory: {cursor}")
        else:
            cursor.mkdir()
    if candidate.is_symlink():
        raise ValueError(f"refusing to overwrite output symlink: {candidate}")
    if candidate.exists() and not candidate.is_file():
        raise ValueError(f"output is not a regular file: {candidate}")
    return candidate


def _atomic_write_json(path: Path, payload: dict) -> None:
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
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        if destination.is_symlink():
            raise ValueError(f"refusing to overwrite output symlink: {path}")
        os.replace(temporary, destination)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def _resolve_fill_script() -> Path:
    skills_root = Path(__file__).resolve().parents[2]
    return skills_root / "pca-protocol-gen" / "scripts" / "fill_protocol.py"


def _resolve_validator_script() -> Path:
    return Path(__file__).resolve().parents[1] / "validators" / "validate_design_to_protocol.py"


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Compile design_handoff.json into protocol/context outputs"
    )
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--output", default="")
    parser.add_argument("--context-output", default="")
    parser.add_argument("--vector-name", default="")
    parser.add_argument("--vector-length", type=int, default=0)
    args = parser.parse_args()

    try:
        workspace = Path(args.workspace).resolve(strict=True)
    except FileNotFoundError:
        print(json.dumps({"status": "error", "error": "workspace not found"}, ensure_ascii=False))
        sys.exit(1)
    if not workspace.is_dir():
        print(json.dumps({"status": "error", "error": "workspace is not a directory"}, ensure_ascii=False))
        sys.exit(1)
    if args.vector_name.strip() or args.vector_length:
        print(
            json.dumps(
                {
                    "status": "requires_input",
                    "error": (
                        "Invocation-time vector overrides are not trusted user "
                        "confirmation. Put the exact vector identity and its "
                        "hash-bound junction evidence in design_handoff.json."
                    ),
                },
                ensure_ascii=False,
            )
        )
        sys.exit(1)
    try:
        handoff_path = _workspace_file(workspace, "design_handoff.json")
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        sys.exit(1)

    handoff = _load_json(handoff_path)
    try:
        manifest_path = _workspace_output(
            workspace,
            "protocol_parameter_manifest.json",
            workspace / "protocol_parameter_manifest.json",
        )
    except ValueError as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False))
        sys.exit(1)
    manifest = build_protocol_parameter_manifest(
        workspace=workspace,
        handoff_path=handoff_path,
    )
    write_manifest(manifest_path, manifest)
    try:
        require_ready(manifest)
    except ParameterResolutionError:
        print(
            json.dumps(
                {
                    "status": "requires_input",
                    "error": "Protocol parameters are unresolved; protocol generation was blocked.",
                    "workflow_type": manifest.get("workflow_type"),
                    "parameter_manifest": str(manifest_path),
                    "unresolved": manifest.get("unresolved") or [],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        sys.exit(1)

    identity = manifest["identity"]
    design = manifest["design"]
    optional_missing = [
        key
        for key in ("accession", "source_organism", "expression_host")
        if not identity.get(key)
    ]
    design_trace = handoff.get("design_trace") if isinstance(handoff.get("design_trace"), dict) else {}
    assembly_strategy = str(design.get("assembly_strategy") or "").upper()
    if assembly_strategy != "PCA":
        print(
            json.dumps(
                {
                    "error": f"Unsupported assembly_strategy: {assembly_strategy}",
                    "hint": "design-to-protocol v1 currently supports PCA only",
                },
                ensure_ascii=False,
            )
        )
        sys.exit(1)

    gene_name = str(identity["gene_id"])
    gene_slug = str(identity["gene_slug"])
    try:
        protocol_output = _workspace_output(
            workspace,
            args.output,
            workspace / f"{gene_slug}_experiment_protocol.md",
        )
        context_output = _workspace_output(
            workspace,
            args.context_output,
            workspace / "experiment_context.json",
        )
    except ValueError as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False))
        sys.exit(1)

    fill_script = _resolve_fill_script()
    if not fill_script.exists():
        print(
            json.dumps(
                {"error": f"fill_protocol.py not found: {fill_script}"},
                ensure_ascii=False,
            )
        )
        sys.exit(1)

    cmd = [
        sys.executable,
        str(fill_script),
        "--workspace",
        str(workspace),
        "--output",
        str(protocol_output),
        "--parameter-manifest",
        str(manifest_path),
    ]

    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        print(proc.stdout or proc.stderr)
        sys.exit(proc.returncode)

    try:
        result = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        print(
            json.dumps(
                {
                    "error": f"Failed to parse fill_protocol output: {exc}",
                    "stdout": proc.stdout,
                },
                ensure_ascii=False,
            )
        )
        sys.exit(1)

    context = {
        "schema_version": "2.0",
        "generated_by": "design-to-protocol",
        "stage": "protocol_ready",
        "workflow_id": manifest["workflow_id"],
        "workflow_type": manifest["workflow_type"],
        "assembly_strategy": assembly_strategy,
        "design_trace": design_trace,
        "gene": {
            "gene_id": gene_name,
            "gene_name": result.get("gene_name") or gene_name,
            "gene_slug": gene_slug,
            "accession": identity.get("accession"),
            "source_organism": identity.get("source_organism"),
            "expression_host": identity.get("expression_host"),
            "assembly_strategy": assembly_strategy,
            "identity_confidence": (handoff.get("gene_info") or {}).get("identity_confidence"),
            "missing_optional_identity_fields": optional_missing,
            "gene_length_bp": identity["sequence_length_bp"],
            "sequence_checksum": identity["sequence_checksum"],
            "sequence_record_id": identity.get("sequence_record_id"),
            "oligo_count": design["primer_count"],
            "selected_strategy_id": design_trace.get("selected_strategy_id")
            or (handoff.get("gene_info") or {}).get("selected_strategy_id"),
            "evidence_pack_id": design_trace.get("evidence_pack_id")
            or (handoff.get("gene_info") or {}).get("evidence_pack_id"),
        },
        "pca_target": {
            "scope": design.get("target_scope") or "core_insert",
            "primerize_schema_version": design.get("primerize_schema_version")
            or "primerize_pca.v1",
            "length_bp": design.get("assembly_target_length_bp")
            or identity["sequence_length_bp"],
            "sequence_checksum": design.get("assembly_target_checksum")
            or identity["sequence_checksum"],
            "core_insert_length_bp": identity["sequence_length_bp"],
            "core_insert_checksum": identity["sequence_checksum"],
        },
        "source_artifacts": {
            "design_handoff": handoff_path.name,
            "protocol_parameter_manifest": manifest_path.name,
            "resolved": manifest["source_artifacts"],
        },
        "parameter_manifest": {
            "file": manifest_path.name,
            "sha256": sha256_file(manifest_path),
            "status": manifest["status"],
            "discrepancies": manifest.get("discrepancies") or [],
        },
        "protocol": {
            "file": protocol_output.name,
            "sha256": sha256_file(protocol_output),
            "summary": result.get("summary", ""),
            "static_params": result.get("static_params", {}),
            "dynamic_params": result.get("dynamic_params", {}),
            "error_correction": result.get("error_correction", {}),
        },
        "next_skill": "protocol-to-manual-sop",
        "next_review": "protocol_review",
    }
    _atomic_write_json(context_output, context)

    # The review gate requires proof that the canonical validator inspected the
    # exact generated bytes. Run it inside the product entrypoint so the model
    # cannot accidentally request review after compilation alone.
    validator_script = _resolve_validator_script()
    if not validator_script.is_file():
        print(
            json.dumps(
                {
                    "status": "error",
                    "error": f"canonical validator not found: {validator_script}",
                },
                ensure_ascii=False,
            )
        )
        sys.exit(1)
    validation_proc = subprocess.run(
        [
            sys.executable,
            str(validator_script),
            "--workspace",
            str(workspace),
        ],
        capture_output=True,
        text=True,
    )
    if validation_proc.returncode != 0:
        print(
            json.dumps(
                {
                    "status": "error",
                    "error": "canonical design-to-protocol validation failed",
                    "validator_stdout": validation_proc.stdout,
                    "validator_stderr": validation_proc.stderr,
                },
                ensure_ascii=False,
            )
        )
        sys.exit(validation_proc.returncode or 1)
    try:
        validation_result = json.loads(validation_proc.stdout)
    except json.JSONDecodeError as exc:
        print(
            json.dumps(
                {
                    "status": "error",
                    "error": f"failed to parse canonical validator output: {exc}",
                    "validator_stdout": validation_proc.stdout,
                },
                ensure_ascii=False,
            )
        )
        sys.exit(1)
    if str(validation_result.get("status") or "").lower() != "success":
        print(
            json.dumps(
                {
                    "status": "error",
                    "error": "canonical validator did not return success",
                    "validator_result": validation_result,
                },
                ensure_ascii=False,
            )
        )
        sys.exit(1)

    output_artifacts = [
        {
            "role": "source_protocol",
            "path": str(protocol_output),
            "sha256": sha256_file(protocol_output),
        },
        {
            "role": "experiment_context",
            "path": str(context_output),
            "sha256": sha256_file(context_output),
        },
        {
            "role": "protocol_parameter_manifest",
            "path": str(manifest_path),
            "sha256": sha256_file(manifest_path),
        },
    ]

    interaction, binding = _review_interaction()
    result_payload = {
                "status": "success",
                "validation_status": "pass",
                "validator_result": validation_result,
                "summary": result.get("summary", ""),
                "artifacts": output_artifacts,
                "output_files": {
                    "protocol_md": str(protocol_output),
                    "experiment_context": str(context_output),
                    "protocol_parameter_manifest": str(manifest_path),
                },
                "gene_name": context["gene"]["gene_name"],
                "gene_slug": gene_slug,
                "gene_length_bp": context["gene"]["gene_length_bp"],
                "assembly_target_length_bp": context["pca_target"]["length_bp"],
                "oligo_count": context["gene"]["oligo_count"],
                "static_params": context["protocol"]["static_params"],
                "dynamic_params": context["protocol"]["dynamic_params"],
                "error_correction": context["protocol"]["error_correction"],
                "parameter_manifest_sha256": context["parameter_manifest"]["sha256"],
                "resolved_discrepancies": manifest.get("discrepancies") or [],
                "missing_optional_identity_fields": optional_missing,
                "warnings": (
                    [
                        "Protocol generated with partial provenance metadata; "
                        "missing optional identity fields do not affect protocol parameters."
                    ]
                    if optional_missing
                    else []
                )
                + (
                    [
                        "The correction risk assessment indicated more rounds than "
                        "the controlled protocol executes. The additional round is "
                        "not executed; protocol review must explicitly accept the "
                        "residual fidelity risk or stop for an expert-defined "
                        "multi-round workflow."
                    ]
                    if (
                        (
                            context["protocol"]["error_correction"].get(
                                "round_assessment"
                            )
                            or {}
                        ).get("residual_risk_review_required")
                        is True
                    )
                    else []
                ),
            }
    result_payload["next_review"] = {
        "tool": "request_expert_review",
        "review_type": interaction["review_type"],
        "summary": interaction["summary"],
        "reasoning": interaction["reasoning"],
        "data": {
            **result_payload,
            "decision": "requires_review",
            "review_contract_required": True,
            "review_contract_id": binding["contract_id"],
            "review_contract": binding,
            "interaction_contract": binding,
        },
        "options": interaction["actions"],
        "review_contract_required": True,
        "review_contract_id": binding["contract_id"],
        "review_contract": binding,
    }
    print(
        json.dumps(
            result_payload,
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
