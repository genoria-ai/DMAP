# Stage 1 IO contract

## Supported workflow

Only `PCA_ASSEMBLY_V1` is productized. All other protocol families fail closed.

## Required inputs

- `experiment_context.json` with `stage=protocol_ready`, `workflow_id`,
  `workflow_type=PCA_ASSEMBLY_V1`, and hashed references to the protocol and
  parameter manifest.
- The referenced `{gene_slug}_experiment_protocol.md`.
- `protocol_parameter_manifest.json` conforming to
  `contracts.code_design.ProtocolParameterManifest`, with `status=ready`.
- Every manifest `source_artifact`, present inside the workspace with matching
  `sha256` and `size_bytes`.
- The registered product parameter policy at
  `contracts/pca_assembly_v1_parameter_policy.json`, with matching hash.

Absolute paths outside the workspace, missing files, hash drift, unresolved
parameters, unsupported workflows, and validation skips are blocking errors.

## Outputs

- `{gene_slug}_manual_sop.md`
- `stage1_context.json`
- `context_handoff.md`
- `session_log.md`
- `expert_review_form.md`
- `rubric_eval_L2.json`
- `rubric_eval_L2_report.md`
- `manual_sop_validation_report.json`
- `manual_sop_review_payload.json`
- `stage1_review_input_manifest.json`
- `code_design_reviews/<workflow>/<stage>/<bundle>/<bundle-sha256>/stage1_bundle_manifest.json`

All file references in review and bundle contracts carry a SHA-256 digest and
size. `manual_sop_review_payload.json`, `stage1_review_input_manifest.json`, and
`stage1_bundle_manifest.json` must validate against the shared
`contracts/code_design.py` models.

Generation order is part of the contract: serialize and hash the outer Stage 1
bundle without the review-input manifest, freeze it at its content-addressed
path, then generate `stage1_review_input_manifest.json`. The latter must contain a
required `stage_bundle_manifest` ArtifactRef with that exact path, size, bundle
ID, workflow/stage metadata, and SHA-256.

## Completion state

Successful compilation means `manual_sop_review_pending`, not downstream-ready.
`stage1_context.json` has `next_review=sop_review` and `next_skill=null`. The
input `experiment_context.json` is immutable. An independent approved Stage 1
review is required before any device conversion can be considered.
