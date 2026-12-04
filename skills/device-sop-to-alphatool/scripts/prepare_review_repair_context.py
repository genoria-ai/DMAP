#!/usr/bin/env python3
"""Prepare isolated Stage 3 review and repair manifests.

The generated files are artifacts for downstream runs. They intentionally
contain no chat transcript; reviewer and repair contexts read only the declared
files and structured findings.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


STAGE = "stage3_device_sop_to_script"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _artifact(path: Path, role: str, *, required: bool = True) -> dict[str, Any]:
    return {
        "path": str(path),
        "role": role,
        "stage": STAGE,
        "required": required,
    }


def _latest_script(workspace: Path) -> Path:
    pattern = re.compile(r"_alphatool_v(\d{3})\.py$")
    candidates: list[tuple[int, Path]] = []
    for candidate in workspace.glob("*_alphatool_v*.py"):
        match = pattern.search(candidate.name)
        if match:
            candidates.append((int(match.group(1)), candidate))
    if not candidates:
        raise FileNotFoundError("Stage 3 AlphaTool script not found")
    return sorted(candidates)[-1][1]


def _workflow_id(
    *,
    workspace: Path,
    context_path: Path,
    handoff_path: Path,
    override: str,
) -> str:
    if override:
        return override
    for path in (context_path, handoff_path):
        if not path.exists():
            continue
        try:
            payload = _load_json(path)
        except Exception:
            continue
        workflow_id = payload.get("workflow_id")
        if workflow_id:
            return str(workflow_id)
    return f"workflow_{workspace.name or 'stage3'}"


def _bundle_id(workflow_id: str, script_path: Path, override: str) -> str:
    if override:
        return override
    return f"bundle_{workflow_id}_{script_path.stem}"


def _finding(
    *,
    title: str,
    description: str,
    evidence_artifact: dict[str, Any],
    required_fix: str,
    severity: str = "major",
    criterion_id: str | None = None,
) -> dict[str, Any]:
    return {
        "severity": severity,
        "title": title,
        "description": description,
        "criterion_id": criterion_id,
        "evidence_artifacts": [evidence_artifact],
        "required_fix": required_fix,
    }


def _findings_from_build_report(
    *,
    report: dict[str, Any],
    build_report_artifact: dict[str, Any],
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for step in report.get("steps") or []:
        if not isinstance(step, dict):
            continue
        name = str(step.get("name") or "validation_step")
        status = str(step.get("status") or "")
        ok = bool(step.get("ok"))
        if ok or status == "pass":
            continue
        severity = "major" if status in {"fail", "error", "missing"} else "minor"
        findings.append(
            _finding(
                title=f"Validation step not passing: {name}",
                description=f"{name} returned status={status or 'unknown'} ok={ok}.",
                evidence_artifact=build_report_artifact,
                required_fix=f"Repair the Stage 3 artifacts until {name} passes, then regenerate the build report.",
                severity=severity,
                criterion_id=name,
            )
        )
    if report.get("status") not in {"success", "pass"}:
        findings.append(
            _finding(
                title="Automation build is not fully validated",
                description=f"automation_build_report status={report.get('status')}.",
                evidence_artifact=build_report_artifact,
                required_fix="Run the complete Stage 3 build validation suite and update automation_build_report.json.",
                severity="major",
                criterion_id="automation_build_status",
            )
        )
    return findings


def _findings_from_preflight_report(
    *,
    report: dict[str, Any],
    preflight_artifact: dict[str, Any],
) -> list[dict[str, Any]]:
    result = report.get("preflight_result") or {}
    findings: list[dict[str, Any]] = []
    if result.get("status") == "pass":
        return findings
    for check in result.get("checks") or []:
        if not isinstance(check, dict):
            continue
        if check.get("status") == "pass":
            continue
        check_name = str(check.get("name") or "static_preflight")
        check_findings = check.get("findings") or []
        if not check_findings:
            findings.append(
                _finding(
                    title=f"Static preflight not passing: {check_name}",
                    description=str(check.get("summary") or "Static preflight check failed."),
                    evidence_artifact=preflight_artifact,
                    required_fix=f"Repair Stage 3 artifacts until {check_name} passes.",
                    criterion_id=check_name,
                )
            )
            continue
        for item in check_findings:
            if not isinstance(item, dict):
                continue
            findings.append(
                _finding(
                    title=str(item.get("title") or f"Static preflight finding: {check_name}"),
                    description=str(item.get("description") or check.get("summary") or check_name),
                    evidence_artifact=preflight_artifact,
                    required_fix=str(item.get("required_fix") or f"Repair {check_name}."),
                    severity=str(item.get("severity") or "major"),
                    criterion_id=check_name,
                )
            )
    return findings


def main() -> None:
    parser = argparse.ArgumentParser(description="Prepare isolated Stage 3 review/repair artifacts")
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--workflow-id", default="")
    parser.add_argument("--bundle-id", default="")
    parser.add_argument("--script", default="")
    parser.add_argument("--output-json", default="")
    parser.add_argument("--build-report", default="")
    parser.add_argument("--preflight-report", default="")
    parser.add_argument("--rubric-json", default="")
    parser.add_argument("--rubric-report", default="")
    parser.add_argument("--context-handoff", default="")
    parser.add_argument("--review-payload", default="")
    parser.add_argument("--automation-handoff", default="")
    parser.add_argument("--experiment-context", default="")
    parser.add_argument("--review-input-manifest", default="")
    parser.add_argument("--review-result", default="")
    parser.add_argument("--repair-input-manifest", default="")
    args = parser.parse_args()

    workspace = Path(args.workspace).resolve()
    script_path = Path(args.script).resolve() if args.script else _latest_script(workspace)
    output_json_path = Path(args.output_json).resolve() if args.output_json else workspace / "output_protocol.json"
    build_report_path = Path(args.build_report).resolve() if args.build_report else workspace / "automation_build_report.json"
    preflight_report_path = Path(args.preflight_report).resolve() if args.preflight_report else workspace / "static_preflight_report.json"
    rubric_json_path = Path(args.rubric_json).resolve() if args.rubric_json else workspace / "rubric_eval_L4.json"
    rubric_report_path = Path(args.rubric_report).resolve() if args.rubric_report else workspace / "rubric_eval_L4_report.md"
    context_handoff_path = Path(args.context_handoff).resolve() if args.context_handoff else workspace / "context_handoff.md"
    review_payload_path = Path(args.review_payload).resolve() if args.review_payload else workspace / "automation_build_review_payload.json"
    handoff_path = Path(args.automation_handoff).resolve() if args.automation_handoff else workspace / "automation_handoff.json"
    context_path = Path(args.experiment_context).resolve() if args.experiment_context else workspace / "experiment_context.json"
    review_input_manifest_path = Path(args.review_input_manifest).resolve() if args.review_input_manifest else workspace / "review_input_manifest.json"
    review_result_path = Path(args.review_result).resolve() if args.review_result else workspace / "review_result.json"
    repair_input_manifest_path = Path(args.repair_input_manifest).resolve() if args.repair_input_manifest else workspace / "repair_input_manifest.json"

    workflow_id = _workflow_id(
        workspace=workspace,
        context_path=context_path,
        handoff_path=handoff_path,
        override=args.workflow_id,
    )
    bundle_id = _bundle_id(workflow_id, script_path, args.bundle_id)

    script_artifact = _artifact(script_path, "alphatool_script")
    output_protocol_artifact = _artifact(output_json_path, "output_protocol_json")
    build_report_artifact = _artifact(build_report_path, "build_report")
    preflight_artifact = _artifact(preflight_report_path, "preflight_report")
    rubric_json_artifact = _artifact(rubric_json_path, "rubric_json")
    rubric_report_artifact = _artifact(rubric_report_path, "rubric_report")
    context_handoff_artifact = _artifact(context_handoff_path, "context_handoff")
    review_payload_artifact = _artifact(review_payload_path, "review_payload")
    review_result_artifact = _artifact(review_result_path, "review_result")

    reviewed_bundle_artifacts = [
        script_artifact,
        output_protocol_artifact,
        build_report_artifact,
        preflight_artifact,
        context_handoff_artifact,
    ]
    rubric_artifacts = [rubric_json_artifact, rubric_report_artifact]
    validator_artifacts = [build_report_artifact, preflight_artifact]

    review_manifest = {
        "manifest_id": f"input_manifest_review_{bundle_id}",
        "schema_version": "code_design.stage_input_manifest.v1",
        "workflow_id": workflow_id,
        "stage": STAGE,
        "run_kind": "review",
        "context_policy": "artifact_only",
        "upstream_bundle_id": bundle_id,
        "allowed_artifacts": [
            *reviewed_bundle_artifacts,
            *rubric_artifacts,
            *validator_artifacts,
            review_payload_artifact,
        ],
        "required_artifact_roles": [
            "alphatool_script",
            "output_protocol_json",
            "build_report",
            "preflight_report",
            "rubric_json",
            "review_payload",
        ],
        "prompt_directives": [
            "Review only frozen bundle artifacts, rubric artifacts, validator reports, and review payload.",
            "Do not read build chat, reviewer chat, or session_log as prompt memory.",
            "Return ReviewResult JSON with findings, severity, evidence, required_fix, and decision.",
        ],
        "created_at": _utc_now(),
    }
    _write_json(review_input_manifest_path, review_manifest)

    build_report = _load_json(build_report_path) if build_report_path.exists() else {}
    preflight_report = (
        _load_json(preflight_report_path) if preflight_report_path.exists() else {}
    )
    findings = [
        *_findings_from_build_report(
            report=build_report,
            build_report_artifact=build_report_artifact,
        ),
        *_findings_from_preflight_report(
            report=preflight_report,
            preflight_artifact=preflight_artifact,
        ),
    ]
    decision = "changes_requested" if findings else "requires_review"
    review_result = {
        "review_result_id": f"review_result_{bundle_id}",
        "reviewed_bundle_id": bundle_id,
        "decision": decision,
        "findings": findings,
        "approved_bundle_id": None,
        "required_fix_summary": (
            "Independent reviewer must approve this frozen bundle before downstream use."
            if decision == "requires_review"
            else "Repair the findings listed here using only this structured review result and frozen artifacts."
        ),
        "created_at": _utc_now(),
    }
    _write_json(review_result_path, review_result)

    repair_manifest: dict[str, Any] | None = None
    if decision == "changes_requested":
        repair_manifest = {
            "manifest_id": f"input_manifest_repair_{bundle_id}",
            "schema_version": "code_design.stage_input_manifest.v1",
            "workflow_id": workflow_id,
            "stage": STAGE,
            "run_kind": "repair",
            "context_policy": "artifact_only",
            "upstream_bundle_id": bundle_id,
            "allowed_artifacts": [
                review_result_artifact,
                script_artifact,
                output_protocol_artifact,
                build_report_artifact,
                preflight_artifact,
                rubric_json_artifact,
                rubric_report_artifact,
                context_handoff_artifact,
            ],
            "required_artifact_roles": ["review_result"],
            "prompt_directives": [
                "Repair only from structured review findings and frozen artifacts.",
                "Do not read reviewer chat or build chat.",
                "Do not redesign Stage 2 liquid handling; create a new revision bundle.",
            ],
            "created_at": _utc_now(),
        }
    else:
        repair_manifest = {
            "schema_version": "code_design.repair_input_manifest.v1",
            "status": "pending_review",
            "reviewed_bundle_id": bundle_id,
            "reason": "mechanical checks found no repair findings; independent review has not approved the bundle yet",
            "required_artifact_roles": ["review_result"],
            "created_at": _utc_now(),
        }
    _write_json(repair_input_manifest_path, repair_manifest)

    output = {
        "status": "success",
        "workflow_id": workflow_id,
        "bundle_id": bundle_id,
        "review_input_manifest": str(review_input_manifest_path),
        "review_result": str(review_result_path),
        "repair_input_manifest": str(repair_input_manifest_path),
        "decision": decision,
        "finding_count": len(findings),
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False))
        sys.exit(1)
