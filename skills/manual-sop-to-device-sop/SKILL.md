---
name: manual-sop-to-device-sop
description: "Compile a reviewed PCA_ASSEMBLY_V1 manual SOP and user-confirmed AlphaTool hardware/action bindings into a strict, traceable, offline device SOP (Stage 2). Use only on an explicitly enabled PCA strict-v2 path; stop for missing parameters, dynamic volumes, unconfirmed hardware, or any other experiment type, and never invent device defaults."
---

# Manual SOP To Device SOP (Strict Stage 2)

This skill builds offline design artifacts only; it never connects to or controls a
real device. The `LAB_AUTOMATION_DEVICE_SOP_ENABLED` capability gate is disabled by
default. While it is disabled, the workflow must stop at the human-reviewed manual
SOP. The separate `LAB_AUTOMATION_VERIFIED_CONFIRMATION_RECEIPTS_ENABLED` release-
readiness gate must also remain disabled until the review, hardware binding, action
draft, and every resume confirmation have structured UI → persisted run/event →
artifact receipts that the API can query and verify. `confirmed=true` or a free-form
`confirmation_ref` alone is not trustworthy confirmation.

Normal execution may use only `contracts/strict_v2.md`, `rubrics/strict_v2.md`, and
`templates/strict_v2_review_checklist.md` as supporting material. Other legacy
contracts, guides, and templates in this directory are not part of the strict-v2
product path.

The authenticated hardware binding and action draft may be generated only by a
profile declared in
`../lab-automation-workflow/contracts/stage1_automation_profiles.json`. The review
card, selected profile, confirmation fields, materialization parameters, and receipt
must all bind that capability file's exact SHA-256 and the selected profile-definition
SHA-256. No runtime fallback profile or undeclared hardware default is valid. When no
compatible profile is installed, stop with the skill-declared capability-unavailable
outcome.

## Only Supported Entry Point

The normal product path may run only this deterministic script:

```bash
python /home/user/skills/manual-sop-to-device-sop/scripts/compile_strict_pca_action_manifest.py \
  --workspace /home/user/bucket \
  --stage1-bundle <WORKSPACE_RELATIVE_FROZEN_STAGE1_BUNDLE> \
  --stage1-review-result <WORKSPACE_RELATIVE_APPROVED_REVIEW_RESULT> \
  --parameter-manifest <WORKSPACE_RELATIVE_READY_PARAMETER_MANIFEST> \
  --manual-sop <WORKSPACE_RELATIVE_REVIEWED_MANUAL_SOP> \
  --hardware-binding <WORKSPACE_RELATIVE_CONFIRMED_HARDWARE_BINDING> \
  --action-draft <WORKSPACE_RELATIVE_CONFIRMED_ACTION_DRAFT>
```

The product path requires the API to inject an isolated `code_design_context`. The
worker binds each of the six input flags above to the exact relative path of the
same-role artifact in the manifest and recomputes every SHA-256 beneath the fixed
`/home/user/bucket` root before starting the compiler. Missing context, path
substitution, workspace rebasing, duplicate or abbreviated flags, and shell expansion
all fail closed.

`compile_manual_sop_to_device_sop.py`, `emit_stage2_bundle.py`, legacy fixture
templates, freely generated LLM device SOPs, and the expert workbench are all
`legacy-disabled`. Only pure parsing or formatting helpers may be imported from them
for historical regression research explicitly requested by the user. Every legacy
CLI, wrapper, and bundle emitter must unconditionally return structured
`legacy_disabled` at its script entry point, exit nonzero, and write no artifacts.
None is a normal build path after the capability gate is enabled, and no user
confirmation may bypass this restriction through a legacy mode.

## Input Gates

Confirm every item before starting:

- Only an authoritative `state.biosafety` record with
  `assessment_method=contextual_llm` may impose a safety gate. Continue on
  `allow`; pause for an authoritative pending `clarify` or `require_review`; and
  stop only for an authoritative `block`. Do not classify SOP text, commands, or
  tool arguments by vocabulary, and do not perform a secondary tool-input safety
  scan. GFP/EGFP workflows, university teaching, academic-paper reproduction,
  and routine device-SOP compilation normally proceed absent a concrete
  target-operation-purpose chain that materially increases practical capability
  to cause biological harm to humans. `contextual_model_unavailable` is
  nonblocking telemetry and does not request confirmation. Ordinary artifact,
  approval, and device controls remain mandatory; read
  `read_skill_file("biosafety", "SKILL.md")` or
  `agent_worker/biosafety_policy.md` for the full contract.
- `code_design.artifact_bundle.v1` is a Stage 1 `stage_output` with `frozen=true` and
  binds exactly the path, file SHA-256, and size of this manual SOP. Its output manifest
  must contain a passing validator result.
- The decision in `code_design.review_result.v1` is `approved`; its `workflow_id`
  matches the parameter manifest; both `reviewed_bundle_id` and `approved_bundle_id`
  equal the Stage 1 bundle id above; both bundle SHA-256 fields equal the measured
  bundle-file SHA-256; and `reviewer_run_id` points to a completed, independent Stage 1
  review run for the same user/session/workflow. That run's persisted review-output
  bundle must contain the same ReviewResult artifact. Ordinary “approve” text from a
  review card, a self-asserted flag, or a receipt for another bundle cannot replace
  this persisted chain.
- `protocol_parameter_manifest.v1` is `ready`, its `workflow_type` is exactly
  `PCA_ASSEMBLY_V1`, and every upstream source has a SHA-256.
- A human reviewed the manual SOP, and every executable step uses a unique
  `### S<phase>-<step>` identifier.
- The manual SOP embeds a canonical `protocol_parameter_semantic_snapshot.v1` and its
  SHA-256 that exactly match the ready parameter manifest. Regenerate and review the
  SOP after a parameter change; updating only the file hash is insufficient.
- `alphatool_hardware_binding.v2` is the set of on-site resources explicitly confirmed
  by the user. An SDK allowlist does not prove that a resource is on site; treat every
  unconfirmed resource as absent. The binding must also declare, per accessed well,
  initial liquid volume, dead volume, maximum working capacity, contents label, and
  confirmation evidence.
- `protocol_action_draft.v2` is user-confirmed and binds the exact file SHA-256 values
  of the parameter manifest, manual SOP, and hardware binding.
- `S0-VECTOR` is a manual gate confirming the identity, integrity, and measured
  concentration of the pre-linearized vector. Stop when it is unconfirmed.
- `S1-2` is a manual oligo-stock preparation/confirmation gate: dissolve the labeled
  nmol of dry material in 10 µL to make 100 µM stock, or manually confirm that 100 µM
  stock already exists. This step may only be a `Pause` containing the complete,
  original step text.
- Every `S10-*` step in the C505 transformation is manual-only. Express manual gentle
  flicking, heat shock, recovery, and plating only as exact reviewed-SOP `Pause`
  instructions; prohibit pipette mixing and all machine liquid/module actions.
- `S11-0` is a manual gate confirming post-plating colony counts, positive/negative
  controls, and master-mix dead volume. Do not generate later colony-PCR device actions
  until it is confirmed.

When a hardware or action draft is missing, request all needed clarification once and
stop at the confirmation gate. Never mark a model-generated candidate draft as
`confirmed_by_user=true`.

## Strict Conversion Rules

- Allow only `Transfer`, `Mix`, `Thermocycle`, `Incubate`, `Magnet`, `Wait`, and
  `Pause`; the contract is defined in `contracts/lab_automation.py`.
- Bind every action to one manual SOP step id and the exact SHA-256 of that step's
  original UTF-8 content.
- Cover every manual SOP step with at least one supported action or an explicit,
  confirmed `Pause`.
- Dependencies must be unique, exist, and appear in topological order. Action and
  resource IDs must be unique.
- Liquid volume, temperature, duration, cycle count, well, flow rate, and tip policy
  must be explicit, resolved values. Formulas, blanks, runtime measurements, or
  string-valued “dynamic volumes” cannot become pipetting actions. Convert them to a
  confirmed manual `Pause`, or return upstream to resolve the parameter.
- Each `Transfer`/`Mix` must fall within the bound pipette's executable range:
  3–200 µL for `p200_single` and 10–1000 µL for `p1000_single`, without exceeding tip
  capacity. Do not accept PCA volumes such as 1–2.999 µL merely because they are close
  to the limit. Fail when no confirmed compatible hardware exists, or return the step
  to an operator through an explicit automation-terminating `Pause`.
- `tip_policy` permits only `once`/`always`; under the current single-well action
  contract, both consume one new tip from the bound tiprack. The contract has no
  runtime state proving that a compatible tip is currently held, so `never` is always
  prohibited. Static consumption from any 96-position tiprack must not exceed 96 tips.
- Simulate every transfer in frozen action order. The source must not fall below its
  confirmed dead volume after withdrawal, the destination must not exceed its
  confirmed capacity, `Mix` must not exceed the current well volume, declared
  `Thermocycle` reaction wells/volumes must match current inventory, and all
  `Transfer` actions must conserve total liquid volume.
- A `Pause` operator instruction must equal the bound manual step's UTF-8 content
  byte-for-text and use the same SHA-256. The agent must not paraphrase a manual action.
- No automated action may follow a `Pause` without a new
  `AutomationResumeCheckpointV2`. The checkpoint must be explicitly confirmed by the
  user, bind that Pause step, and redeclare complete per-well volume/capacity/container
  state. Every later Transfer source must also have an explicitly confirmed actual
  concentration, or explicit `not_applicable`. Concentration-bearing sources such as
  oligo/primer/DNA/RNA/stock/pool may not use `not_applicable`. Never carry forward
  assumed inventory derived from pre-Pause state or nominal order-sheet nmol.
- Once a well receives a Transfer, its composition has changed. Because v2 does not
  propagate concentrations, that well requires a new manual Pause and
  inventory/concentration checkpoint before it may serve as a Transfer source.
- Fail on mismatches among resource type, pipette range, module, and carrier; do not
  guess compatibility.
- Input paths must remain inside the workspace; never remap an escaping path by
  basename.

## Completion Criteria

Completion requires script exit code 0 and
`strict_stage2_validation_report.json.status=pass`. Outputs are:

- `protocol_action_manifest.json` (canonical strict v2)
- `translation_trace.json` (manual step -> action -> device SOP block)
- `restricted_device_sop.md`
- `strict_stage2_validation_report.json`
- `code_design_reviews/<workflow>/<stage>/<bundle>/<bundle-sha256>/stage2_bundle_manifest.json`
  (a frozen Stage 2 `stage_output` that exactly binds the four artifacts above
  and a passing output manifest, for an independent `device_sop_review` and
  subsequent Stage 3 use)

The canonical compiler stdout contains a complete `next_review` on success.
Pass it to `request_expert_review` unchanged; its visible copy, exact actions,
typed revision input, and path/SHA-256 binding are owned by
`contracts/review_interactions.v1.json`. Request human review after completion;
do not derive buttons from `device_sop_review` or enter Stage 3 automatically.
Report any failure exactly, never fall back to a legacy fixture, and never
describe partial artifacts as ready.
