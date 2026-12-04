---
name: device-sop-to-alphatool
description: "Translate a strict-v2-validated PCA action manifest into a versioned offline AlphaTool bundle (Stage 3). Accept only hash-closed PCA_ASSEMBLY_V1 Stage 2 artifacts; mark the bundle exportable only after both static validation and a network-blocked dry-run pass. Never submit to or connect to a real device."
---

# Device SOP To AlphaTool (Strict Offline Stage 3)

This skill ends with an offline bundle that the user downloads and reviews. It does
not deliver to or operate a device. Real-device HTTP, submit/start/pause/resume/stop,
and hardware SSE are permanently outside this skill's scope.

Normal execution may use only `contracts/strict_v2.md`, `rubrics/strict_v2.md`, and
`templates/strict_v2_review_checklist.md` as supporting material. Other legacy
contracts, guides, and templates in this directory are not part of the strict-v2
product path.

## Only Supported Entry Point

Run only when all three capability gates are explicitly enabled:

```bash
python /home/user/skills/device-sop-to-alphatool/scripts/build_strict_pca_offline_bundle.py \
  --workspace /home/user/bucket \
  --stage2-bundle <WORKSPACE_RELATIVE_FROZEN_STAGE2_BUNDLE> \
  --stage2-review-result <WORKSPACE_RELATIVE_APPROVED_REVIEW_RESULT>
```

The product path requires the API to inject an isolated `code_design_context`. The
worker binds both input flags to the exact paths of trusted artifacts in the manifest
and recomputes their SHA-256 values beneath the fixed `/home/user/bucket` root before
starting the builder. Missing context, path substitution, workspace rebasing,
duplicate or abbreviated flags, shell expansion, and a CLI `--vendor-wheel` override
all fail closed. The SDK must come from the hash-pinned wheel bundled with this skill.

Required capability gates:

- `LAB_AUTOMATION_DEVICE_SOP_ENABLED=true`
- `LAB_AUTOMATION_ALPHATOOL_EXPORT_ENABLED=true`
- `LAB_AUTOMATION_VERIFIED_CONFIRMATION_RECEIPTS_ENABLED=true`

When the third release-readiness gate is disabled, the builder must stop even if the
workspace appears to contain complete Stage 2 JSON. A self-declared `reviewer_run_id`
in a ReviewResult is not provenance. The normal API path must query a completed,
independent Stage 2 review run for the same user/session/workflow and require exact
canonical equality, including metadata, between the persisted ReviewResult artifact
in that run's review output and the supplied input. Do not enqueue Stage 3 when the
API cannot complete this query.

`compile_device_sop_to_alphatool.py`, `emit_stage3_bundle.py`, the legacy
`_render_protocol_script` fixture, LLM-authored scripts, and the expert workbench are
all `legacy-disabled`. Historical regression work may import only pure parsing or
formatting helpers from legacy modules. Every legacy CLI, wrapper, and bundle emitter
must unconditionally return structured `legacy_disabled` at its script entry point,
exit nonzero, and write no artifacts. None is a normal path after capability gates are
enabled, and no user confirmation may bypass this restriction or produce a legacy
`exportable=true` result.

## Input Gates

Read the frozen files in full and trust only them:

- `code_design.artifact_bundle.v1` must be the current workflow's frozen Stage 2
  `stage_output`. Its output manifest must contain and individually bind only the
  action manifest, translation trace, restricted device SOP, and passing strict
  validation report.
- `code_design.review_result.v1` must be `approved`, bind the bundle id and file
  SHA-256 above, and record an API-persistence-verified `reviewer_run_id`. Chat text
  saying “approved,” a validator pass, handwritten JSON, or an artifact that reuses
  path/sha/size/run id while replacing metadata cannot substitute for this receipt.
- `protocol_action_manifest.v2` must be `ready`, use `PCA_ASSEMBLY_V1`, and contain
  strictly valid actions, resources, and dependencies.
- `translation_trace.v2` must bind the exact file SHA-256 values of the action
  manifest, manual SOP, parameter manifest, and restricted device SOP.
- In `restricted_device_sop.md`, each action block's content SHA-256 must match the
  trace.
- The parameter manifest, manual SOP, hardware binding, and confirmed action draft
  referenced by the action manifest must still exist with unchanged size and SHA-256.
- Per-well initial/dead/capacity inventory in the action manifest must exactly match
  the confirmed hardware binding. Resume checkpoints and the parameter semantic
  snapshot must also close byte-for-byte and pass ordered-volume, concentration-
  confirmation, range, tip, and capacity validation again.

Resolve the action manifest, trace, and device SOP paths only from the frozen Stage 2
bundle; callers may not specify or replace them separately. Stop for any missing file,
path escape, or mismatch in workflow/stage/bundle id, file size, hash, step, action, or
resource. Do not reconstruct missing information from chat history, an ordinary device
SOP, or a legacy `automation_handoff.json`.

## Translation and Validation Boundaries

- The Python script may only translate the action manifest's seven action types
  deterministically. Do not supply default volumes, wells, tips, modules, or workflow
  values, and do not use GFP or fixed T7 fixtures.
- `p200_single` accepts only 3–200 µL and `p1000_single` only 10–1000 µL.
  `tip_policy=never` is not part of the strict-v2 action union. Stage 3 must not bypass
  a Stage 2 small-volume or inventory failure.
- `S0-VECTOR`, `S1-2`, every `S10-*`, and `S11-0` must remain exact-content `Pause`
  boundaries. Stage 3 may produce only an SDK pause/operator prompt for these steps;
  it must not generate Transfer, Mix, temperature-control, magnetic, plating, or
  dynamic colony-PCR operations. Do not generate later machine actions when a Pause
  lacks a user-confirmed inventory/concentration resume checkpoint.
- Preserve the hash trace `action → script block → output_protocol command` for every
  action.
- Generated scripts must not use sockets, HTTP, dynamic imports, `eval`/`exec`, or any
  file reads.
- Use the repository-pinned vendored AlphaTool SDK for offline CLI export. Force the
  dry-run process to block socket connections and record whether any network attempt
  occurred. Run the CLI from a newly created empty temporary working directory, and
  positively prove in the same process that `mgi_alphatool.__file__` is beneath the
  freshly extracted pinned-wheel root. A same-named package in the workspace or output
  directory must never participate in imports.
- A missing SDK, CLI or static-validation failure, commandless output JSON, or any
  action without an output mapping must yield `exportable=false`. Never use fabricated
  JSON to impersonate a successful SDK export.
- Increment output versions as `vNNN`; never overwrite an earlier bundle.

## Completion Criteria

Completion requires all of `static_validation.status=pass`, `dry_run.status=pass`,
`network_attempted=false`, and `alphatool_offline_bundle.v2.exportable=true`. Deliver
the versioned script, `output_protocol`, export trace, both validation reports,
vendored SDK, and bundle manifest. The Stage 3 bundle must record the workflow id,
source stage, Stage 2 bundle id/SHA-256, review artifact/reviewer run id, and the three
primary input SHA-256 values, while retaining `publication_status=unpublished`. Do not
call it published before `automation_build_review` is complete. End by clearly telling
the user that this is an offline artifact requiring human review and user-managed
device loading.

On success, the canonical builder's stdout is also the machine evidence for the
review boundary. It must contain `validation_status=pass`, `validator_pass=true`, and
SHA-256-bound `static_validation_report` and `dry_run_report` artifact references.
It also contains a complete `next_review`; pass that object to
`request_expert_review` unchanged. Its visible copy, exact actions, typed
revision input, and path/SHA-256 binding come from
`contracts/review_interactions.v1.json`. Do not infer validation or buttons from
prose, `automation_build_review`, `status=success`, or `exportable=true`, and do
not rerun an unchanged build merely to manufacture a new version.

On failure, report the gate and error exactly. Do not attempt a legacy fixture, network
delivery, or any real-device call.
