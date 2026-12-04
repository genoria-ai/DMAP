#!/usr/bin/env python3
"""Legacy Stage 3 bundle emitter (product entrypoints are disabled).

Pure path helpers remain importable for historical regression tests. Product
callers must use ``build_strict_pca_offline_bundle.py``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import compile_device_sop_to_alphatool as compile_mod


def _resolve_workspace_path(workspace: Path, value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else workspace / path


def _file_ref(value: Any) -> str:
    if isinstance(value, dict):
        return str(value.get("file") or value.get("path") or value.get("script") or "")
    if isinstance(value, str):
        return value
    return ""


def _first_existing(candidates: list[Path]) -> Path | None:
    seen: set[Path] = set()
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        if resolved.exists() and resolved.is_file():
            return resolved
    return None


def _resolve_script_path(
    *,
    workspace: Path,
    context: dict[str, Any],
    handoff: dict[str, Any],
    override: str,
) -> Path:
    if override:
        candidate = _resolve_workspace_path(workspace, override)
        if candidate.exists():
            return candidate.resolve()
        raise FileNotFoundError(f"AlphaTool script not found: {candidate}")

    candidates: list[Path] = []
    for value in (
        _file_ref(context.get("alphatool_script")),
        _file_ref(context.get("script")),
        _file_ref((context.get("automation_build") or {}).get("script")),
        _file_ref(handoff.get("script")),
        _file_ref((handoff.get("automation_build") or {}).get("script")),
    ):
        if value:
            candidates.append(_resolve_workspace_path(workspace, value))

    for pattern in (
        "output/step3*.py",
        "output/*alphatool*.py",
        "step3*.py",
        "*alphatool*_v*.py",
        "*alphatool*.py",
    ):
        candidates.extend(workspace.glob(pattern))

    existing = _first_existing(candidates)
    if existing is not None:
        return existing
    raise FileNotFoundError(
        "AlphaTool Stage 3 script not found. Generate the script first or pass --script."
    )


def _resolve_output_json_path(
    *,
    workspace: Path,
    context: dict[str, Any],
    handoff: dict[str, Any],
    script_path: Path,
    override: str,
) -> Path:
    if override:
        path = _resolve_workspace_path(workspace, override).resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    candidates: list[Path] = []
    for value in (
        _file_ref(context.get("output_protocol")),
        _file_ref((context.get("automation_build") or {}).get("output_protocol")),
        _file_ref(handoff.get("output_protocol")),
        _file_ref((handoff.get("automation_build") or {}).get("output_protocol")),
    ):
        if value:
            candidates.append(_resolve_workspace_path(workspace, value))
    candidates.extend(
        [
            workspace / "output_protocol.json",
            workspace / "output" / "output_protocol.json",
            script_path.parent / "output_protocol.json",
        ]
    )

    existing = _first_existing(candidates)
    if existing is not None:
        return existing

    default = (
        script_path.parent / "output_protocol.json"
        if script_path.parent.resolve() != workspace.resolve()
        else workspace / "output_protocol.json"
    )
    default.parent.mkdir(parents=True, exist_ok=True)
    return default


def emit_stage3(
    *,
    workspace: Path,
    script_override: str,
    output_json_override: str,
    report_override: str,
    context_override: str,
    handoff_override: str,
    device_sop_override: str,
    no_install_if_missing: bool,
) -> dict[str, Any]:
    compile_mod.raise_legacy_disabled(entrypoint="emit_stage3_bundle.emit_stage3")

    context_path, context = compile_mod._find_context(
        workspace,
        str(_resolve_workspace_path(workspace, context_override)) if context_override else "",
    )
    handoff_path, handoff = compile_mod._find_handoff(
        workspace,
        str(_resolve_workspace_path(workspace, handoff_override)) if handoff_override else "",
    )
    device_sop_path = compile_mod._find_device_sop(
        workspace,
        context,
        handoff,
        str(_resolve_workspace_path(workspace, device_sop_override))
        if device_sop_override
        else "",
    )
    stage2_context_handoff_path = compile_mod._find_stage2_context_handoff(
        workspace,
        context,
        handoff,
    )
    stage2_context_handoff = compile_mod._validate_stage2_context_handoff(
        stage2_context_handoff_path
    )
    device_sop_text = device_sop_path.read_text(encoding="utf-8")
    compile_mod._classify_supported_stage3_workflow(
        device_sop_text=device_sop_text,
        context=context,
        handoff=handoff,
    )
    gene_name, gene_slug = compile_mod._gene_identity(
        context,
        handoff,
        device_sop_text,
    )
    workflow_id = compile_mod._workflow_id(
        workspace=workspace,
        context=context,
        handoff=handoff,
    )
    script_path = _resolve_script_path(
        workspace=workspace,
        context=context,
        handoff=handoff,
        override=script_override,
    )
    output_json = _resolve_output_json_path(
        workspace=workspace,
        context=context,
        handoff=handoff,
        script_path=script_path,
        override=output_json_override,
    )
    report_path = (
        _resolve_workspace_path(workspace, report_override).resolve()
        if report_override
        else workspace / "automation_build_report.json"
    )
    authorized_overrides = list(
        handoff.get("authorized_overrides")
        or context.get("authorized_overrides")
        or []
    )

    # The validation above intentionally reads the Stage 2 handoff before this
    # emit step overwrites context_handoff.md with the Stage 3 handoff.
    _ = stage2_context_handoff
    return compile_mod.emit_stage3_aux_bundle(
        workspace=workspace,
        script_path=script_path,
        output_json=output_json,
        report_path=report_path,
        context_path=context_path,
        context=context,
        handoff_path=handoff_path,
        handoff=handoff,
        device_sop_path=device_sop_path,
        gene_name=gene_name,
        gene_slug=gene_slug,
        workflow_id=workflow_id,
        authorized_overrides=authorized_overrides,
        install_if_missing=not no_install_if_missing,
        source_mode="agent_generated",
    )


def main() -> None:
    compile_mod.exit_legacy_disabled(entrypoint=Path(__file__).name)

    parser = argparse.ArgumentParser(
        description="Emit Stage 3 AlphaTool aux artifacts for an existing script."
    )
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--script", default="")
    parser.add_argument("--output-json", default="")
    parser.add_argument("--report", default="")
    parser.add_argument("--context", default="")
    parser.add_argument("--handoff", default="")
    parser.add_argument("--device-sop", default="")
    parser.add_argument("--no-install-if-missing", action="store_true")
    args = parser.parse_args()

    workspace = Path(args.workspace).resolve()
    if not workspace.exists():
        print(
            json.dumps(
                {"status": "error", "error": "workspace not found"},
                ensure_ascii=False,
            )
        )
        sys.exit(1)

    try:
        result = emit_stage3(
            workspace=workspace,
            script_override=args.script,
            output_json_override=args.output_json,
            report_override=args.report,
            context_override=args.context,
            handoff_override=args.handoff,
            device_sop_override=args.device_sop,
            no_install_if_missing=args.no_install_if_missing,
        )
    except FileNotFoundError as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False))
        sys.exit(1)

    print(json.dumps(result, ensure_ascii=False, indent=2))
    sys.exit(0 if result.get("status") == "success" else 1)


if __name__ == "__main__":
    main()
