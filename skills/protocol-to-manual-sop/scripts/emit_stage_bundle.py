#!/usr/bin/env python3
"""Emit the complete Stage 1 auxiliary bundle for an existing manual SOP.

This wrapper shares ``emit_stage1_aux_bundle`` with the canonical compiler so
both entry paths produce identical JSON schemas. It creates the rubric,
session log, expert-review form, validation report, review payload, review-input
manifest, and frozen bundle manifest, then advances ``experiment_context.json``
to ``manual_sop_ready``.

Usage:
    python emit_stage_bundle.py --workspace <DIR> [--sop <PATH>] [--stage stage1]
                                [--protocol <PATH>] [--context <PATH>]
                                [--skip-validation]

The workspace must already contain ``experiment_context.json``, the source
protocol Markdown, the generated ``*_manual_sop.md``, and ``context_handoff.md``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

# Reuse compiler helpers directly so parsing, validation, and schemas cannot drift.
import compile_protocol_to_manual_sop as compile_mod


def _resolve_sop_path(workspace: Path, context: dict[str, Any], override: str) -> Path:
    """Resolve the generated manual SOP from the override, context, or newest workspace match."""
    if override:
        candidate = Path(override)
        if not candidate.is_absolute():
            candidate = workspace / override
        if candidate.exists():
            return candidate.resolve()
        raise FileNotFoundError(f"manual SOP not found: {candidate}")

    manual_sop_file = (context.get("manual_sop") or {}).get("file")
    if manual_sop_file:
        candidate = workspace / str(manual_sop_file)
        if candidate.exists():
            return candidate.resolve()

    candidates = sorted(
        workspace.glob("*_manual_sop.md"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if candidates:
        return candidates[0].resolve()

    raise FileNotFoundError(
        "manual SOP markdown not found (expected *_manual_sop.md). "
        "Generate the manual SOP first, then run emit_stage_bundle.py."
    )


def _run_validation(sop_path: Path, protocol_path: Path, skip: bool) -> dict[str, Any]:
    """Run the same family-aware Stage 1 validator used by the compiler.

    The historical generic validator rejected valid reference artifacts because
    it required incompatible headings. Both build paths therefore share this
    single validation authority.
    """
    if skip:
        return {
            "status": "skipped",
            "command": [],
            "exit_code": None,
            "stdout": "",
            "stderr": "",
        }
    return compile_mod._run_prepall_stage1_validation(
        output_path=sop_path,
        protocol_path=protocol_path,
    )


def emit_stage1(
    *,
    workspace: Path,
    sop_override: str,
    protocol_override: str,
    context_override: str,
    skip_validation: bool,
) -> dict[str, Any]:
    context_path, context = compile_mod._find_context(workspace, context_override)
    protocol_path = compile_mod._find_protocol(workspace, context, protocol_override)
    sop_path = _resolve_sop_path(workspace, context, sop_override)
    sop_text = sop_path.read_text(encoding="utf-8")

    protocol_context = context.get("protocol") or {}
    protocol_name = str(
        protocol_context.get("name")
        or protocol_context.get("matched_protocol_name")
        or protocol_path.stem
        or "PrepALL protocol draft"
    )
    sample_count = (
        compile_mod._context_sample_count(context)
        or compile_mod.PREPALL_CASE_SAMPLE_COUNT
    )
    # Reconstruct identifiers exactly as the compiler does so manifest references stay stable.
    workflow_id = str(
        context.get("workflow_id")
        or f"workflow_{workspace.name or 'prepall_llm'}_stage1"
    )
    bundle_id = (
        f"bundle_{workflow_id}_{compile_mod._slug(protocol_path.stem) or 'prepall'}_stage1"
    )

    validation = _run_validation(sop_path, protocol_path, skip_validation)

    return compile_mod.emit_stage1_aux_bundle(
        workspace=workspace,
        context_path=context_path,
        context_seed=context,
        protocol_path=protocol_path,
        output_path=sop_path,
        protocol_name=protocol_name,
        protocol_context=protocol_context,
        workflow_id=workflow_id,
        bundle_id=bundle_id,
        sample_count=sample_count,
        sop_text=sop_text,
        validation=validation,
        sop_meta={"source_mode": "agent_generated"},
        handoff_meta={"source_mode": "agent_generated"},
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Emit Stage 1 aux artifact bundle for an already-generated manual SOP."
    )
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--sop", default="", help="manual SOP path (default: auto-detect)")
    parser.add_argument("--stage", default="stage1", choices=["stage1"])
    parser.add_argument("--protocol", default="")
    parser.add_argument("--context", default="")
    parser.add_argument("--skip-validation", action="store_true")
    args = parser.parse_args()

    workspace = Path(args.workspace).resolve()
    if not workspace.exists():
        print(json.dumps({"status": "error", "error": "workspace not found"}, ensure_ascii=False))
        sys.exit(1)

    try:
        result = emit_stage1(
            workspace=workspace,
            sop_override=args.sop,
            protocol_override=args.protocol,
            context_override=args.context,
            skip_validation=args.skip_validation,
        )
    except FileNotFoundError as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False))
        sys.exit(1)

    print(json.dumps(result, ensure_ascii=False, indent=2))
    # Map status → exit code (siblings emit_stage2/3_bundle.py do the same). Without
    # this the script always exited 0, so a validation-failing SOP (status "warn")
    # was accepted by any harness keying on the exit code and Stage 2 proceeded on an
    # unvalidated manual SOP (fail-open). "skipped" is a legitimate no-op → 0.
    sys.exit(0 if result.get("status") in {"success", "skipped"} else 1)


if __name__ == "__main__":
    main()
