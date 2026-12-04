# Workflow

## Goal

Translate a frozen Stage 2 device SOP into MGI AlphaTool code artifacts:

```text
Stage 2 output bundle
  -> step3_*_vNNN.py
  -> output_protocol.json
  -> automation_build_report.json
  -> static_preflight_report.json
  -> automation_build_review
```

Stage 3 is not a design phase. It is a faithful translation and code-design validation phase.

## Isolation Rule

Run Stage 3 with artifact-only context:

- read `device_sop`
- read `context_handoff`
- read Stage 2 review result if declared
- read explicit authorized overrides if declared
- do not inherit prior chat history, reviewer discussion, failed repair attempts, or informal notes

If something important exists only in chat history, it must be converted into an artifact or explicit override before Stage 3 starts.

## Processing Order

1. Validate `DeviceSopToAlphaToolInputContract`.
2. Build a Stage 3 `StageInputManifest`.
3. Extract from Stage 2:
   - slot layout
   - module/labware names
   - pipettes and gripper
   - source/destination wells
   - volumes
   - timing and PCR programs
   - tip positions and channel modes
   - manual pause points
4. Stop for `requires_input` if any required translation fact is absent.
5. Generate `step3_*_vNNN.py` with `mgi_alphatool`.
6. Export `output_protocol.json` through the `mgi_alphatool` CLI.
7. Run required validations:
   - `python_direct_run`
   - `mgi_alphatool_export`
   - `json_load`
   - `validate_step3`
   - `static_preflight`
8. Write `automation_build_report.json` and `static_preflight_report.json`.
9. Write/append Stage 3 sections in `context_handoff.md`.
10. Write `rubric_eval_L4.json`, `rubric_eval_L4_report.md`, `session_log.md`, and `expert_review_form.md`.
11. Build `AutomationBuildReviewPayload` and write `automation_build_review_payload.json`.
12. Write `review_input_manifest.json` for an independent reviewer.
13. Write structured `review_result.json` from validator/preflight evidence.
14. If review is not approved, write `repair_input_manifest.json` for an artifact-only repair run.
15. Freeze `DeviceSopToAlphaToolOutputContract` into a Stage 3 output bundle.

## Compatibility Overrides

Allowed only with explicit authorization and only if liquid handling is unchanged:

- SDK API signature or helper-wrapper adaptation
- exact SDK name correction
- code-level p200 single/multi expression adaptation
- non-reaction cold-chain temperature normalization inside device range
- explicit same-slot tiprack replacement pause when Stage 2 already designed it

Not allowed:

- changing source/destination wells
- changing sample mapping
- changing volumes, reaction temperatures, reaction times, or cycles
- changing tip cleanliness boundaries
- changing single/multi channel mode
- changing magnetic bead workflow
- changing manual pause points

## Build Report Pass Criteria

`AlphaToolBuildReport.status=pass` requires all five validation results and each must be `pass`:

- `python_direct_run`
- `mgi_alphatool_export`
- `json_load`
- `validate_step3`
- `static_preflight`

Do not mark a build as pass because the Python file exists. The JSON export and alignment validation are part of the build.

The static preflight check is artifact-only. It validates deck slots, labware,
modules, tip ledgers, liquid ledgers, flow-rate fields, the handoff schema, and
`output_protocol.json` without importing or calling a device runtime.

## Handoff

The next review/repair run receives:

- Stage 3 bundle ID
- `automation_build_review` payload
- build report
- static preflight report
- AlphaTool/MDK interface contract
- script/json/report artifacts
- `review_input_manifest.json`
- `review_result.json`
- `repair_input_manifest.json`

It must not receive or rely on the build chat context.

## Review And Repair Loop

The review run reads `review_input_manifest.json` and may inspect only the
declared frozen output bundle, rubric, validator reports, and review payload.
It returns `ReviewResult` JSON with findings, severity, evidence, required fix,
and decision.

The repair run reads `repair_input_manifest.json`, which contains
`review_result.json` plus frozen input/output artifacts. It does not read
reviewer chat. It writes a new Stage 3 revision bundle after applying only the
required fixes.
