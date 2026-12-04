# Routing Guide

## Decision Function

Routing always follows:

`route = f(intent, artifact_inventory, constraints)`

- `intent`: what the user wants to accomplish
- `artifact_inventory`: which stable artifacts exist in the workspace
- `constraints`: which steps cannot be skipped

## Common Scenarios

### 1. The user says, “The oligos arrived; start the experiment”

If `artifact_inventory` contains `design_handoff.json`:

- start directly from `design-to-protocol`;
- do not repeat the design-delivery chain.

### 2. The user uploads a protocol and asks for a manual SOP

- First confirm the presence of a `protocol_parameter_manifest.json` hash-bound to the
  protocol.
- After both artifacts form a closed chain, begin at `protocol-to-manual-sop`. Stop if
  the parameter manifest is missing; never infer parameters from prose.
- Do not require `design_handoff.json`, but still complete the Stage 1 validator and
  `sop_review`.

### 3. The user has a manual SOP and asks to convert it into a device SOP

- An external or historical manual SOP cannot enter Stage 2 directly.
- Enter `manual-sop-to-device-sop` only when
  `LAB_AUTOMATION_DEVICE_SOP_ENABLED=true`,
  `LAB_AUTOMATION_VERIFIED_CONFIRMATION_RECEIPTS_ENABLED=true`, and the current
  workflow has a matching frozen Stage 1 bundle, an approved `ReviewResult` proven by
  an API-persisted reviewer run, a parameter manifest, hardware binding, and action
  draft.
- The worker must have an API-isolated context and bind the fixed
  `/home/user/bucket` plus all six CLI inputs—bundle, ReviewResult, parameter manifest,
  manual SOP, hardware binding, and action draft—to trusted paths/SHA values. An
  ordinary planner in the same run or a handwritten command cannot publish M5
  directly.
- Stop if any hash, review receipt, or hardware confirmation is missing. Never fill a
  gap with a legacy compiler or device default.

### 4. The user has a device SOP and asks for an AlphaTool automation bundle

- An external or historical device SOP cannot enter Stage 3 directly.
- Enter `device-sop-to-alphatool` only when all three automation/release-readiness flags
  are enabled and the approved frozen Stage 2 bundle/`ReviewResult` form a hash-closed
  chain with the strict-v2 action manifest, translation trace, and device SOP.
- The API must find a completed Stage 2 review run for the same user/session/workflow,
  and the supplied and persisted ReviewResult artifacts, including metadata, must be
  exactly equal. Stop for handwritten JSON or when the query cannot be performed.
- The builder accepts only the Stage 2 bundle and ReviewResult as entry parameters and
  resolves the three primary artifacts from the bundle. It creates a versioned offline
  bundle with `publication_status=unpublished`, then initiates
  `automation_build_review`.
- The worker fixes `--workspace /home/user/bucket`, recomputes the bundle/review SHA
  values immediately before execution, and rejects missing API context, duplicate or
  abbreviated flags, shell-expanded parameters, workspace rebasing, interpreter
  substitution, and vendor-wheel overrides.
- For every manual Pause, the SDK `waitForResume.params.message` must exactly equal the
  hash-bound operator instruction. An empty message cannot pass the export trace.
- Approval closes the AlphaTool build phase and approves only offline export/dry-run
  artifacts. This is the terminal fourth phase; the exact reviewed bundle and script
  are already downloadable. Do not add a required self-load question or phase 5/5.
  Optional loading guidance may be answered only if the user asks later, and never
  means that anything was sent to, connected to, or run on a device.

### 5. The user has only an external oligo list but asks to continue the experiment

- Do not enter the automation chain.
- State explicitly that `design_handoff / protocol / manual_sop / device_sop` are
  missing.
