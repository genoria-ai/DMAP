# IO Contract

This skill implements code-design Stage 2:

```text
manual SOP + context_handoff + confirmed AlphaTool inventory
  -> device SOP + Stage 2 handoff + review payload
```

The typed source of truth is `contracts.code_design`:

- `ManualSopToDeviceSopInputContract`
- `ManualSopToDeviceSopOutputContract`
- `DeviceConfigConfirmation`
- `DeviceSopReviewPayload`
- `AlphaToolDeckItem`
- `AlphaToolLiquidSource`
- `AlphaToolTipSummary`

## Required Input

- `manual_sop_artifact`
  - role: `manual_sop`
  - usual path: `input/step1-*.md`
- `context_handoff_artifact`
  - role: `context_handoff`
  - usual path: `input/context_handoff.md`
  - required; do not rebuild it from the manual SOP
- `hardware_profile`
  - confirmed pipette configuration
  - confirmed modules and slots
  - confirmed labware, adapters, reservoirs, and tip racks
- `confirmation_records`
  - user/expert source excerpt
  - option mapping if the user answered by option letters
  - only `confirmed=true` inventory may be used in the design

Optional input:

- `source_protocol_artifact`
  - role: `source_protocol`
  - used only for trace-back checks when available
- `upstream_bundle_id`
  - frozen Stage 1 output bundle

## Required Output

- `device_sop_artifact`
  - role: `device_sop`
- `context_handoff_artifact`
  - role: `context_handoff`
  - must append Stage 2 sections without rewriting Stage 1 sections
- `session_log_artifact`
  - role: `session_log`
  - must contain confirmation source excerpts and inventory ledger
- `expert_review_form_artifact`
  - role: `expert_review_form`
- `rubric_json_artifact`
  - role: `rubric_json`
- `rubric_report_artifact`
  - role: `rubric_report`
- `review_payload`
  - type: `device_sop_review`
  - must summarize slot layout, hardware profile, source liquid loading, tip ledger, validation results, output files, and open expert questions

The Stage 2 output contract can be frozen into an `ArtifactBundle` with kind `stage_output`. Review and Stage 3 must read that bundle instead of prior chat history.

## Failure / Requires Input Conditions

Stop and ask for structured input when any of these are true:

- `context_handoff.md` is missing.
- `manual_sop` is missing or has the wrong artifact role.
- hardware inventory is not confirmed by user/expert source text.
- the design needs labware, adapters, reservoirs, or tip racks absent from `hardware_profile`.
- confirmation records contain unconfirmed inventory.
- SDK names are fuzzy, old, translated, or not exact AlphaTool names.
- thermocycler is not represented as physical slots `9 + 10`.
- the final layout omits fixed waste slot `12`.

## Review Payload Minimum Fields

```json
{
  "review_type": "device_sop_review",
  "workflow_id": "...",
  "bundle_id": "...",
  "summary": "...",
  "device_sop_artifact": {},
  "hardware_profile": {},
  "slot_layout": [],
  "source_liquids": [],
  "tip_summary": {},
  "validation_results": [],
  "output_files": [],
  "open_questions": [],
  "requires_expert_review": true
}
```
