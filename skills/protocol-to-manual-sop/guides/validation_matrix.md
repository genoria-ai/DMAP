# Stage 1 validation matrix

## Supported command

```bash
python skills/protocol-to-manual-sop/validators/validate_manual_sop.py \
  <manual-sop.md> \
  <source-protocol.md> \
  <protocol_parameter_manifest.json> \
  <manual_sop_review_payload.json>
```

The compiler uses the first three paths before the payload exists. A completed
Stage 1 bundle audit uses all four, and the receipt boundary repeats the same
payload-to-manifest check. Exit 0 is the only passing result.

## Automated gates

| Gate | Passing condition |
|---|---|
| Manifest contract | `ProtocolParameterManifest` validates and is ready |
| Workspace containment | every source artifact resolves inside the workspace |
| Artifact integrity | every source SHA-256 equals the manifest digest |
| Policy integrity | registered PCA parameter-policy path and hash match |
| Sequence binding | a present SequenceIdentityV3 is direct or lineage-bound |
| Structure | phases, numbered steps, containers, QC and appendices are present |
| No ambiguity | forbidden repeat and vague-quantity phrases are absent |
| Identity and physical target | core-insert identity and physical PCA-target length/checksum remain distinct for v2; primer count, vector name and length match manifest |
| PCA values | volume, cycles, annealing and extension match manifest |
| Colony PCR | annealing, cycles and extension match manifest |
| Oligo pool | total volume matches manifest-derived value |
| ClonExpress II C112 | masses equal `pmol * bp * mass_factor` using retained-backbone/Post-PCR lengths, and formulas appear in SOP |
| Correction branch | T7/slow-anneal content exactly matches plan decision |
| Correction review | typed payload exactly matches assessed, executable, and unexecuted rounds in the manifest |
| Review closure | payload file, inline payload, shared bundle artifacts, and canonical validation report identify the same bytes |

## Contract checks after compilation

Validate these JSON files with the shared models:

- `manual_sop_review_payload.json` -> `ManualSopReviewPayload`
- `stage1_review_input_manifest.json` -> `StageInputManifest`
- `stage1_bundle_manifest.json` -> `ArtifactBundle`

Also verify that `experiment_context.json` has the same digest before and after
Stage 1, that `stage1_context.json` has `next_skill=null`, and that the review
manifest's required `stage_bundle_manifest` ArtifactRef matches the exact
outer bundle path, size, bundle ID, and SHA-256. The outer bundle must not list
the review-input manifest among its own artifacts.

## Required negative tests

- missing or mismatched correction-plan artifact blocks protocol generation;
- an absolute input path outside the workspace is rejected, never basename-
  remapped;
- an unresolved or hash-tampered manifest blocks Stage 1;
- a mismatched SequenceIdentityV3/optimization lineage blocks readiness;
- changing a canonical SOP value makes validation fail;
- changing the outer bundle after review-input generation makes its declared
  reviewer hash mismatch;
- replacing the review payload with an internally valid but manifest-mismatched
  correction disclosure remains blocked after all enclosing hashes are recomputed;
- `--skip-validation` and `--prepall-goal-draft` exit non-zero.
