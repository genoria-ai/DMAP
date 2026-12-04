# Strict PCA Stage 2 Contract

Normal product execution is limited to `PCA_ASSEMBLY_V1` and the models in
`contracts/lab_automation.py`. Legacy `contracts/code_design.py` Stage 2 device
SOP models are retained only for history replay; they are not valid inputs to
the strict compiler.

## Required frozen inputs

- frozen Stage 1 `code_design.artifact_bundle.v1`
- approved `code_design.review_result.v1` for that exact Stage 1 bundle
- ready `protocol_parameter_manifest.v1`
- reviewed UTF-8 manual SOP with unique `### S<phase>-<step>` headings
- user-confirmed `alphatool_hardware_binding.v2`
- user-confirmed `protocol_action_draft.v2`

Every file must be inside the workspace. The Stage 1 bundle must be a frozen
`stage1_protocol_to_manual_sop` output in the same workflow, contain exactly one
manual SOP binding whose path/hash/size match the supplied bytes, and contain a
passing validation result. The review result must have `decision=approved` and
both `reviewed_bundle_id` and `approved_bundle_id` equal that bundle id. The
two reviewed/approved bundle SHA-256 values must equal the observed bundle file
hash, and `reviewer_run_id` must resolve at the API boundary to the matching
completed Stage 1 review run and its persisted ReviewResult artifact. The
action draft must bind the exact
SHA-256 of the other three inputs. Unknown fields, non-PCA workflows, missing
hashes, unresolved items, unsupported actions, dynamic values, unconfirmed
resources, forward dependencies, and resource capability mismatches fail
closed.

The worker must receive the API-authenticated isolated `code_design_context`.
The canonical command uses exactly `--workspace /home/user/bucket` and one
manifest-bound value for each of the six inputs above. Each CLI path must equal
the trusted role ref and all six file SHA-256 values are recomputed immediately
before compiler execution. Missing context, workspace rebasing, duplicate or
abbreviated flags, shell expansion, and alternate interpreter wrappers are
blocked before execution.

The reviewed manual SOP must embed the canonical
`protocol_parameter_semantic_snapshot.v1` and its SHA-256. Changing a
protocol-affecting scalar requires regeneration and renewed human review; a
new file hash alone is not sufficient.

The hardware binding must include confirmed per-well starting inventory:
contents label, initial volume, dead volume, working capacity, and confirmation
reference. The compiler simulates ordered transfers, requires every liquid
location to exist in that inventory, preserves total volume, enforces source
and destination bounds, and verifies mix/thermocycle volume against the current
state. `S0-VECTOR`, `S1-2`, and `S11-0` are mandatory manual confirmation
`Pause` boundaries, and every `S10-*` C505 transformation step is manual-only.
A Pause instruction is
the exact UTF-8 manual-step content, not an agent paraphrase.

Machine actions after a Pause require a user-confirmed
`AutomationResumeCheckpointV2` bound to that exact Pause step. It replaces the
liquid-state baseline with confirmed per-well volume/container state. Every
subsequent Transfer source must also declare confirmed actual concentration
(or explicitly `not_applicable` for a genuinely concentration-free source).
Oligo/primer/DNA/RNA/stock/pool sources require a numeric concentration. A well whose composition changed by a
Transfer cannot later be a source until a new manual checkpoint is confirmed.

`p200_single` supports 3–200 uL and `p1000_single` supports 10–1000 uL per
action. The tiprack can further reduce the maximum. `tip_policy=never` is not
representable because v2 has no proven held-tip state; each allowed policy uses
a fresh tip and a 96-position rack cannot be overdrawn.

## Only executable

`scripts/compile_strict_pca_action_manifest.py` is both compiler and validator.
Do not call any other Stage 2 compiler, fixture, workbench, or validator in a
normal run.

## Required output

- canonical `protocol_action_manifest.v2`, status `ready`
- `translation_trace.v2`
- `restricted_device_sop.md`
- passing `strict_stage2_validation_report.v2`

Each manual step must be covered by an allowed action or an explicit confirmed
`Pause`. Each action must bind the exact manual-step content hash. Output is an
offline design artifact and must never cause a device or network request.

The strict Stage 2 release-readiness gate remains disabled until hardware,
action-draft, and resume confirmations also have persisted, API-verifiable
receipts. `confirmed=true` and a free-form `confirmation_ref` are not sufficient
provenance and must not be presented as a production-ready path.
