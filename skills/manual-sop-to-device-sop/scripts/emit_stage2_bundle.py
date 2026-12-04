#!/usr/bin/env python3
"""Legacy Stage 2 bundle emitter (product entrypoints are disabled).

Pure path helpers remain importable for historical regression tests. Product
callers must use ``compile_strict_pca_action_manifest.py``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import compile_manual_sop_to_device_sop as compile_mod


def _resolve_workspace_path(workspace: Path, value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else workspace / path


def _resolve_device_sop_path(
    workspace: Path,
    context: dict,
    override: str,
) -> Path:
    if override:
        candidate = _resolve_workspace_path(workspace, override)
        if candidate.exists():
            return candidate.resolve()
        raise FileNotFoundError(f"device SOP not found: {candidate}")

    device_sop_file = (context.get("device_sop") or {}).get("file")
    if device_sop_file:
        candidate = workspace / str(device_sop_file)
        if candidate.exists():
            return candidate.resolve()

    # The stage agent may write the device SOP in the workspace root or in
    # output/, using either *_device_sop.md or step2-*.md. Search both
    # locations and both naming patterns so live artifacts are not missed.
    candidates: list[Path] = []
    for pattern in (
        "*_device_sop.md",
        "step2-*.md",
        "output/*_device_sop.md",
        "output/step2-*.md",
    ):
        candidates.extend(workspace.glob(pattern))
    candidates = [item for item in candidates if item.is_file()]
    if candidates:
        return max(candidates, key=lambda item: item.stat().st_mtime).resolve()

    raise FileNotFoundError(
        "AlphaTool device SOP markdown not found (expected *_device_sop.md or "
        "step2-*.md in workspace root or output/, or --device-sop). "
        "Generate the device SOP first."
    )


def emit_stage2(
    *,
    workspace: Path,
    device_sop_override: str,
    manual_sop_override: str,
    context_override: str,
    skip_validation: bool,
) -> dict:
    compile_mod.raise_legacy_disabled(entrypoint="emit_stage2_bundle.emit_stage2")

    context_path, context = compile_mod._find_context(workspace, context_override)
    manual_sop_path = compile_mod._find_manual_sop(
        workspace,
        context,
        manual_sop_override,
    )
    upstream_context_handoff_path = compile_mod._find_upstream_context_handoff(
        workspace,
        context,
    )
    upstream_context_handoff = compile_mod._validate_stage1_context_handoff(
        upstream_context_handoff_path,
    )
    manual_text = manual_sop_path.read_text(encoding="utf-8")
    gene_name, gene_slug, gene_length, oligo_count = compile_mod._gene_info(
        context,
        manual_text,
    )
    device_sop_path = _resolve_device_sop_path(
        workspace,
        context,
        device_sop_override,
    )
    validation = compile_mod._run_validation(
        output_path=device_sop_path,
        manual_sop_path=manual_sop_path,
        skip_validation=skip_validation,
    )
    if validation.get("status") not in {"pass", "skipped"}:
        return {
            "status": "failed",
            "summary": "device SOP generated but validator failed",
            "output_files": {"device_sop": str(device_sop_path)},
            "gene_slug": gene_slug,
            "validation": validation,
        }

    workflow_id = str(
        context.get("workflow_id") or f"workflow_{workspace.name or 'stage2'}"
    )
    bundle_id = f"bundle_{workflow_id}_{device_sop_path.stem}"
    handoff_path = workspace / "automation_handoff.json"

    return compile_mod.emit_stage2_aux_bundle(
        workspace=workspace,
        output_path=device_sop_path,
        handoff_path=handoff_path,
        manual_sop_path=manual_sop_path,
        context_path=context_path,
        context=context,
        upstream_context_handoff=upstream_context_handoff,
        upstream_context_handoff_path=upstream_context_handoff_path,
        gene_name=gene_name,
        gene_slug=gene_slug,
        gene_length=gene_length,
        oligo_count=oligo_count,
        workflow_id=workflow_id,
        bundle_id=bundle_id,
        validation=validation,
        source_mode="agent_generated",
    )


def main() -> None:
    compile_mod.exit_legacy_disabled(entrypoint=Path(__file__).name)

    parser = argparse.ArgumentParser(
        description="Emit Stage 2 AlphaTool aux artifacts for an existing device SOP."
    )
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--device-sop", default="")
    parser.add_argument("--manual-sop", default="")
    parser.add_argument("--context", default="")
    parser.add_argument("--skip-validation", action="store_true")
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
        result = emit_stage2(
            workspace=workspace,
            device_sop_override=args.device_sop,
            manual_sop_override=args.manual_sop,
            context_override=args.context,
            skip_validation=args.skip_validation,
        )
    except FileNotFoundError as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False))
        sys.exit(1)

    print(json.dumps(result, ensure_ascii=False, indent=2))
    sys.exit(0 if result.get("status") == "success" else 1)


if __name__ == "__main__":
    main()
