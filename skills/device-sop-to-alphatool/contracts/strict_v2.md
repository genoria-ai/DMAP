# Strict PCA Stage 3 Contract

Normal product execution accepts only the hash-closed Stage 2 strict bundle for
`PCA_ASSEMBLY_V1`. The source of truth is `contracts/lab_automation.py`.

## Required frozen inputs

- a frozen `code_design.artifact_bundle.v1` whose stage is
  `stage2_manual_to_device_sop`, kind is `stage_output`, workflow id matches,
  output manifest validation passes, and exact artifact refs bind all files below
- an approved `code_design.review_result.v1` that binds the same workflow id,
  Stage 2 bundle id, and measured bundle-file SHA-256
- ready `protocol_action_manifest.v2`
- ready `translation_trace.v2`
- matching `restricted_device_sop.md`
- every bound parameter manifest, manual SOP, confirmed hardware binding, and
  confirmed action draft referenced by the action manifest

The action manifest, trace, and device SOP paths are resolved only from the
frozen bundle; separate caller-supplied replacements are not accepted. All
files must remain inside the workspace and match exact size and SHA-256.
The action set, resource set, manual-step bindings, device blocks, and trace
must match exactly. Confirmed per-well inventory must also match the hardware
binding exactly; manifest validation must again enforce p200 3–200 uL, p1000
10–1000 uL, fresh-tip/rack capacity, source dead volume, destination capacity,
transfer conservation, and current mix/thermocycle volumes. Held-tip reuse is
not modeled, so `tip_policy=never` is invalid.

The parameter semantic snapshot, resume checkpoints, and exact Pause contents
are part of the same frozen chain. `S0-VECTOR`, `S1-2`, every `S10-*` step,
and `S11-0` remain manual-only. A machine action after any Pause is valid only
when a matching
user-confirmed checkpoint supplies the new complete volume/container baseline
and confirmed actual concentration for each later Transfer source. A changed
mixture cannot become a source without another checkpoint.

`reviewer_run_id` in JSON is not trusted as provenance. Before Stage 3 is
enqueued, the API must query the completed Stage 2 review run for the same
user, session, and workflow, verify its reviewed bundle id, and require
canonical equality (including metadata) between the supplied ReviewResult ref
and the single persisted review-output ref. If that lookup cannot be completed,
Stage 3 remains unavailable. All three capability gates must be enabled:
`LAB_AUTOMATION_DEVICE_SOP_ENABLED`,
`LAB_AUTOMATION_ALPHATOOL_EXPORT_ENABLED`, and
`LAB_AUTOMATION_VERIFIED_CONFIRMATION_RECEIPTS_ENABLED`.

The worker must also receive the API-authenticated isolated
`code_design_context`. The canonical command uses exactly
`--workspace /home/user/bucket`, one trusted `--stage2-bundle`, and one trusted
`--stage2-review-result`. Their paths must equal the manifest refs and both
file SHA-256 values are recomputed in the sandbox immediately before builder
execution. Missing context, workspace rebasing, duplicate/abbreviated flags,
shell expansion, alternate interpreters, and CLI `--vendor-wheel` overrides
are blocked before execution.

## Only executable

`scripts/build_strict_pca_offline_bundle.py` is the only normal Stage 3 builder
and validator. Legacy compilers, handwritten scripts, fixture renderers,
workbenches, `validate_automation_build.py`, and device delivery are not
fallbacks.

## Export boundary

The builder deterministically translates the allowed action union, runs strict
static validation, and invokes the pinned vendored AlphaTool CLI with socket
connections blocked from a fresh empty temporary working directory. The same
CLI process must positively prove that `mgi_alphatool.__file__` is beneath the
fresh pinned-wheel extraction root; workspace/output shadow packages are never
accepted. It may write only versioned offline artifacts. Missing SDK, failed
import provenance, static failure, dry-run failure, network attempt, invalid
JSON, or lost action-to-output trace leaves `exportable=false` and emits no
ready bundle.

The completed bundle must bind workflow id, source stage, Stage 2 bundle id and
SHA-256, Stage 2 ReviewResult/reviewer run id, the three reviewed Stage 2 files,
script, SDK wheel, protocol JSON, validation reports, and
action-to-script-to-output trace. It remains `publication_status=unpublished`
until the independent Stage 3 review. It never submits, starts, pauses, resumes,
stops, or monitors a real device.

The successful builder result is a separate review-evidence envelope. In addition
to `status=success` and `exportable=true`, it must explicitly report
`validation_status=pass`, `validator_pass=true`, and SHA-256-bound references to both
the static-validation and network-blocked dry-run reports. The shared review gate
must not have to infer a validator pass from exportability or descriptive text.

Every `PauseAction` must produce exactly one SDK `waitForResume` command whose
`params.message` equals the hash-bound `operator_instruction` byte-for-text,
and the AlphaTool app pause form must carry the same `pauseMessage`. A comment
or an empty SDK message is not a valid manual boundary.
