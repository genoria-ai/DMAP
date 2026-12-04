# Design-to-protocol IO contract

## Input

`design_handoff.json` is an index, not sequence truth. A ready PCA build also
requires hashed, workspace-contained artifacts for:

- selected Primerize design;
- exact biological core-insert FASTA;
- oligo order CSV;
- error-correction plan;
- `vector_homology_junction.v1` or paper-aligned
  `vector_homology_junction.v2`, explicitly selected and SHA-256-bound from
  `design_handoff.vector.homology_junction_artifact`;
- optional SequenceIdentityV3 and required optimization lineage when the V3
  selected sequence is upstream of the optimized primer input.

`gene_info.gene_id`, `gene_slug`, `assembly_strategy=PCA`, design/order counts,
vector name and length, exact retained linearized backbone, both 15–20 bp
homology arms, first/last primer bindings, selectable marker/plate
concentration, flanking-primer Tm values, and correction decision must all
resolve without a critical conflict. Vector name/length alone never establishes
cloning readiness.

The correction plan distinguishes risk-assessed rounds from executable rounds.
The controlled route accepts executable `rounds=1`; when an automatic rule
indicates two rounds, the plan/handoff must disclose the unexecuted additional
round and require residual-fidelity-risk review. An explicit executable count
above one remains unsupported and blocked.

## Parameter manifest

`protocol_parameter_manifest.json` conforms to
`contracts.code_design.ProtocolParameterManifest`. It includes:

- canonical identity/design/vector/correction values;
- assessed/executable correction-round disclosure and residual-review status;
- `parameter_policy` path, ID and SHA-256;
- source/derived/user-confirmed provenance with evidence for critical protocol
  values;
- hashed source artifacts;
- explicitly resolved discrepancies;
- blocking `unresolved` issues when readiness cannot be proven.

For `primerize_pca.v2`, `identity` binds the biological `core_insert`, while
`design.assembly_target_*` binds the physical `left arm + core + right arm`
PCA target. The latter drives PCA/T7E1/Post-PCR and extension/gel calculations;
the assembled-construct hash remains linearized vector plus core insert.

A blocked manifest is written as audit evidence, but the protocol and context
are not generated.

## Ready outputs

- `{gene_slug}_experiment_protocol.md`
- `experiment_context.json`
- `protocol_parameter_manifest.json`

`experiment_context.json` records hashes for the manifest and protocol, the
canonical biological identity, a separate `pca_target` binding, primer count,
and the selected error-correction branch.

## Blocking conditions

- input path escape or missing/ambiguous artifact;
- malformed or hash-mismatched artifact;
- sequence/length/checksum/count mismatch;
- unconfirmed or unbound present SequenceIdentityV3;
- missing vector sequence/junction/homology/primer/selection evidence (including
  a missing plate antibiotic concentration);
- Post-PCR insert or assembled-construct hash/length mismatch;
- missing or inconsistent correction-plan artifact;
- hidden, malformed, or mismatched correction-round cap/residual-risk disclosure;
- missing fixed parameter policy or provenance;
- unsupported assembly strategy.
