# Stage 1 workflow

## 1. Resolve immutable inputs

Read `experiment_context.json`. Resolve its protocol and parameter-manifest
references inside the workspace. Verify both hashes before interpreting any
parameter.

Validate `protocol_parameter_manifest.json` with the shared
`ProtocolParameterManifest` model. Re-hash every source artifact and the
registered PCA parameter-policy resource. Stop on any mismatch or unresolved
item.

## 2. Compile the manual SOP

Run:

```bash
python skills/protocol-to-manual-sop/scripts/compile_protocol_to_manual_sop.py \
  --workspace <workspace>
```

The compiler supports only `PCA_ASSEMBLY_V1`. It derives the SOP from the
frozen manifest rather than re-extracting scientific values from free text.
Protocol text remains a cross-check and human-readable source.

When the manifest records `primerize_pca.v2`, the compiler preserves the core
insert as biological identity and uses the separately bound physical assembly
target for PCA, T7E1, Post-PCR, extension, and gel expectations. The final
construct remains linearized vector plus core after overlap merging. Legacy v1
uses its explicit terminal-tail scope.

For `error_correction.recommended=false`, slow annealing and T7 mismatch-
cleavage phases, reagents, stop points, and dynamic fields must be absent. For
`true`, the explicit correction plan must carry the reviewed one-round
`t7e1_correction_protocol.v1` parameters and the branch must be present with
S4/S5/S6 steps and an S7 `Tube#EC-MIX` template. Two or more rounds remain
blocked.

## 3. Deterministic validation

The compiler invokes:

```bash
python skills/protocol-to-manual-sop/validators/validate_manual_sop.py \
  <manual-sop> <source-protocol> <protocol-parameter-manifest>
```

Validation checks structure plus value-level alignment, source hashes, product
policy hash, provenance completeness, ClonExpress II arithmetic, and correction branch.
Skipping validation is forbidden. After `manual_sop_review_payload.json` exists,
rerun the same validator with that file as a fourth argument; the typed
`error_correction_review` must equal the manifest-derived disclosure exactly.

## 4. Freeze artifacts

After validation passes, the compiler emits and validates:

- `ManualSopReviewPayload`
- frozen Stage 1 `ArtifactBundle`
- review `StageInputManifest`

The compiler and the persisted review-receipt boundary both verify that the
payload file equals the inline frozen payload, names the same manual SOP as the
bundle, preserves exact shared context/rubric/validator artifact identities, and
preserves the exact manifest correction-round disclosure. The validation report
records that disclosure and must remain a passing result bound to the same
workflow, bundle, manual SOP, and source protocol.

The ordering is deliberate. The frozen outer bundle excludes the review-input
manifest, so its file hash has no self-reference. The compiler then writes the
artifact-only review input with a required ArtifactRef for that exact outer
bundle path, size, ID, and SHA-256, alongside the source protocol and parameter
manifest. `session_log.md` remains bundle audit evidence but is not reviewer
prompt memory.

## 5. Stop for independent review

Write `stage1_context.json` with `manual_sop_review_pending` and no next skill.
Do not modify the source `experiment_context.json`.

An approved Stage 1 `ReviewResult` is a later, independent event. Until it
exists, do not produce device SOP, AlphaTool code, protocol JSON, exports, or
hardware requests.

## Unsupported paths

PrepALL goal drafts, workbench fixtures, missing historical assets, arbitrary
external protocols, and validation-skipping paths are not compatibility
fallbacks. They fail closed and require a separately productized contract.
