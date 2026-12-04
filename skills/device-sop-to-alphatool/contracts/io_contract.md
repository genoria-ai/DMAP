# IO Contract

This skill implements code-design Stage 3:

```text
frozen Stage 2 device SOP bundle
  -> mgi_alphatool Python script + output_protocol.json + build report
```

The typed source of truth is `contracts.code_design`:

- `DeviceSopToAlphaToolInputContract`
- `DeviceSopToAlphaToolOutputContract`
- `AlphaToolScriptMetadata`
- `AlphaToolOutputProtocolMetadata`
- `AlphaToolBuildReport`
- `PreflightResult`
- `AlphaToolMdkInterfaceContract`
- `AlphaToolMdkCommandContract`
- `AlphaToolMdkResourceContract`
- `AutomationBuild`
- `AutomationBuildReviewPayload`
- `CodeDesignReviewInputContract`
- `CodeDesignRepairInputContract`
- `ReviewResult`
- `StageRepairRun`

## Required Input

- `device_sop_artifact`
  - role: `device_sop`
  - usual path: `input/step2-*.md`
- `context_handoff_artifact`
  - role: `context_handoff`
  - must include Stage 2 Section 2.x
- `stage2_bundle_id`
  - the frozen Stage 2 output bundle ID
- optional `stage2_review_result_artifact`
  - role: `review_result`
- optional `authorized_overrides`
  - allowed only when each override preserves liquid handling

Stage 3 must run with `context_policy=artifact_only`: read only the declared Stage 2 bundle/artifacts and explicit overrides. Do not inherit prior chat history, failed reasoning, or reviewer conversation.

## Required Output

- `script_artifact`
  - role: `alphatool_script`
  - usual path: `output/step3_*_vNNN.py`
- `output_protocol_artifact`
  - role: `output_protocol_json`
  - usual path: `output/output_protocol.json`
- `build_report_artifact`
  - role: `build_report`
  - usual path: `output/automation_build_report.json`
- `preflight_report_artifact`
  - role: `preflight_report`
  - usual path: `output/static_preflight_report.json`
- `context_handoff_artifact`
  - role: `context_handoff`
  - append Stage 3 sections; do not rewrite Stage 1/2 sections
- `session_log_artifact`
  - role: `session_log`
- `expert_review_form_artifact`
  - role: `expert_review_form`
- `rubric_json_artifact`
  - role: `rubric_json`
- `rubric_report_artifact`
  - role: `rubric_report`
- `review_payload`
  - role: `review_payload`
  - usual path: `output/automation_build_review_payload.json`
  - type: `automation_build_review`
- `review_input_manifest`
  - role: `input_manifest`
  - usual path: `output/review_input_manifest.json`
- `review_result`
  - role: `review_result`
  - usual path: `output/review_result.json`
- `repair_input_manifest`
  - role: `input_manifest`
  - usual path: `output/repair_input_manifest.json`

The output contract freezes these files into a Stage 3 `ArtifactBundle`. Review and repair runs read that bundle instead of the build chat context.

## Independent Review / Repair Boundary

`review_input_manifest.json` declares the frozen bundle artifacts, L4 rubric,
build report, static preflight report, and review payload available to the
reviewer. It must use `context_policy=artifact_only`.

`review_result.json` is structured `ReviewResult` output. `changes_requested`
and `blocked` decisions require findings. Blocking findings require evidence and
`required_fix`.

`repair_input_manifest.json` is produced only when review is not approved. It
allows repair to read `review_result.json` and frozen input/output artifacts
only. Repair creates a new revision and must not redesign Stage 2 liquid
handling.

## Required Build Report

`AlphaToolBuildReport.status=pass` requires these validation steps:

- `python_direct_run`
- `mgi_alphatool_export`
- `json_load`
- `validate_step3`
- `static_preflight`

`static_preflight` reads only declared artifacts and ledgers. It checks deck slots,
module placement, labware/tiprack names, tip counts, liquid loading, flow-rate
fields, and `output_protocol.json` schema. It must not call a device runtime.

The generated script metadata must state:

- `script_version`, e.g. `v001`
- `sdk_package = "mgi_alphatool"`
- `entrypoint = "mgi.init"`
- `pick_up_tip_order = "bottom_to_top"`
- `generated_from_bundle_id = stage2_bundle_id`

The output protocol metadata must include:

- the exact CLI export command
- export exit code
- `json_valid`
- generated script path

## AlphaTool/MDK Interface Boundary

`AlphaToolMdkInterfaceContract` defines the Stage 3 SDK boundary:

- SDK package: `mgi_alphatool`
- Python entrypoint: `mgi.init`
- CLI export: `mgi_alphatool -i <script.py> -o <output_protocol.json>`
- supported resources: exact AlphaTool module, pipette, adapter, labware, and tiprack names
- deferred runtime operations: connect, submit/start run, pause, resume, stop, hardware SSE

The productized resource is
`contracts/alphatool_mdk_interface_contract.json`. It is a code-design contract,
not a driver implementation.

## Failure / Requires Input Conditions

Stop and report instead of patching the design when any of these are true:

- Stage 2 bundle or `context_handoff.md` is missing.
- Stage 2 has not completed Section 2.x.
- device SOP lacks source wells, destination wells, volumes, timing, tip boundaries, or channel modes needed for faithful translation.
- translating would require changing source/destination wells, volumes, sample mapping, channel mode, timing, temperature, tip cleanliness boundary, magnetic bead chain, or manual pause points.
- an override is requested but does not preserve liquid handling.
- `output_protocol.json` cannot be parsed as JSON.
- any required build validation is missing or failed.

## Review Payload Minimum Fields

```json
{
  "review_type": "automation_build_review",
  "workflow_id": "...",
  "bundle_id": "...",
  "summary": "...",
  "automation_build": {},
  "build_report": {},
  "preflight_result": {},
  "validation_results": [],
  "output_files": [],
  "script_preview": "",
  "open_questions": [],
  "requires_expert_review": true
}
```
