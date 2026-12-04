# Stage 1 independent review checklist

Review only artifacts declared by `stage1_review_input_manifest.json`.

## Integrity

- [ ] The review manifest, payload, and bundle validate against shared models.
- [ ] The required `stage_bundle_manifest` review input has the exact path,
  size, bundle ID, and SHA-256 of the frozen outer bundle.
- [ ] Every reviewed artifact still matches its recorded SHA-256 and size.
- [ ] The source protocol and ready parameter manifest belong to the same
  workflow and bundle candidate.
- [ ] No build chat history or session log was used as reviewer prompt memory.

## Scientific parameter alignment

- [ ] Sequence length/checksum and primer count match the selected design and
  exact FASTA.
- [ ] A present SequenceIdentityV3 is directly bound or connected by a hashed
  optimization lineage.
- [ ] Vector identity and length match the physical-material assumption that
  the expert is prepared to approve.
- [ ] PCA reaction volume, cycles, annealing, and extension match the manifest.
- [ ] Colony-PCR annealing, cycles, and extension match the manifest.
- [ ] Oligo-pool volume is consistent in every SOP occurrence.
- [ ] ClonExpress II C112 target pmol, retained-backbone/Post-PCR mass derivations, and dynamic concentration formulas
  are dimensionally correct.
- [ ] Error-correction content exactly matches the hashed correction plan.

## Manual execution quality

- [ ] Every phase has an operation area and expected duration.
- [ ] Containers are defined before use and remain unambiguous.
- [ ] Pipetting, mixing, incubation, magnetic separation, QC, and stopping
  points are explicit enough for a trained operator.
- [ ] No vague quantity or omitted-repeat language remains.
- [ ] Dynamic concentration-dependent volumes are blank/formula fields rather
  than fabricated measurements.
- [ ] The expert review form records all remaining physical-material and timing
  questions.

## Boundary decision

- [ ] This result is still `manual_sop_review_pending` during review.
- [ ] Approval or requested changes are recorded in an independent structured
  `ReviewResult` referencing the exact frozen bundle ID and outer-bundle
  SHA-256.
- [ ] Approval does not itself enable Stage 2/3; downstream capability remains
  separately gated and explicit.
