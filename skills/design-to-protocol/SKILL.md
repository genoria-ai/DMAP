---
name: design-to-protocol
description: "Compile real PCA design artifacts into a hash-bound protocol_parameter_manifest.json, human-readable experiment protocol, and immutable experiment_context.json. Blocks on unresolved scientific parameters, identity/lineage conflicts, path escapes, or artifact hash drift."
---

# Design To Protocol

This skill is the controlled boundary from sequence/primer/order artifacts to a
reviewable `PCA_ASSEMBLY_V1` protocol.

## Required evidence

The workspace must contain:

- `design_handoff.json` with explicit gene slug, PCA strategy, primer/order
  counts, vector name and length, and an assessed correction decision;
- exactly one selected successful Primerize PCA design;
- verified Primerize input-binding and target-reconstruction records;
- the exact core-insert FASTA record consumed by that design, matching its
  biological identity length and checksum;
- the exact oligo-order CSV, matching primer count;
- an `error_correction_plan.v1` artifact matching length, count, decision, and
  rounds, with verified target-sequence and primer-set hashes in both `inputs`
  and `input_binding`;
- a hash-bound `vector_homology_junction.v1` (legacy terminal-tail design) or
  `vector_homology_junction.v2` (paper-aligned target-encoded design) artifact.
  It must contain the circular vector sequence, one or two explicit
  linearization positions and
  retained-backbone hash/length, 15–20 bp left/right homology arms, exact
  first/last-primer bindings, expected Post-PCR and assembled-construct hashes,
  and a confirmed selectable marker/plate-antibiotic concentration;
- if a `SequenceIdentityV3` artifact exists, a confirmed direct binding to the
  primer input or a hashed optimization lineage connecting it.

An approved SequenceIdentityV3 also requires its immutable approval receipt.
An optimization-derived design must bind exactly one successful DNAChisel
result and one lineage record; extra records or missing result fields block the
manifest.

For `primerize_pca.v2`, keep two sequence domains explicit. `core_insert` is
the biological identity and remains bound to SequenceIdentityV3 and any
optimization lineage. `assembly_target` is the physical PCA/Post-PCR product
`left homology arm + core insert + right homology arm`; the v2 top-level
`gene_length` and `sequence_checksum` alias this physical target. PCA, T7E1,
Post-PCR, PCR-extension, and gel-size calculations use `assembly_target`.
Translation and the expected assembled plasmid continue to use `core_insert`,
because the homology overlaps collapse during cloning. Legacy
`primerize_pca.v1` keeps its existing core-at-top-level plus terminal-tail
semantics; never infer one schema's scope from the other.

All input paths must resolve inside the workspace. An external absolute path is
rejected; it is never remapped by basename. Declared upstream hashes are checked
when present.

## Parameter policy and provenance

Fixed `PCA_ASSEMBLY_V1` values come only from the product resource
`protocol-to-manual-sop/contracts/pca_assembly_v1_parameter_policy.json`, whose
hash is recorded in the manifest. Sequence-, primer-, vector-, order-, and
correction-specific values come from hashed workspace artifacts.

The manifest records `source`, `derived`, or `user_confirmed` origin plus
evidence for vector/junction/selection, the 100 µM stock → 10 µM per-oligo
working-solution → aggregate 10 µM pool chain, PCA parameters, colony PCR,
ClonExpress II C112 pmol/masses, C505 transformation, and correction branch. A
critical unresolved item produces a valid `status=blocked` manifest and no
protocol.

The ready chain accepts both an explicit negative decision (`recommended=false`,
`rounds=0`, `protocol=null`) and one reviewed T7E1 round
(`recommended=true`, `rounds=1`, `t7e1_correction_protocol.v1`). For the latter,
the exact correction parameters are copied into
`protocol_parameters.error_correction` with per-field provenance from the
hashed plan. An automatic high-risk assessment may separately disclose
`assessed_rounds=2` while binding `rounds=1` to the only productized protocol;
the plan and handoff must then agree that one additional round is not executed
and that protocol review must accept the residual fidelity risk. A plan whose
executable `rounds` value is two or more remains blocked; never rewrite an
explicit multi-round request to enter the protocol.

## Build

```bash
python /home/user/skills/design-to-protocol/scripts/compile_design_to_protocol.py \
  --workspace /home/user/bucket
```

Legacy `--vector-name` / `--vector-length` options are retained only to return a
clear fail-closed error. Invocation-time values are model-authored input, not a
user-confirmation receipt. The exact vector identity must come from the current
hash-bound `design_handoff.json` and matching vector-junction artifact.

The compiler validates the written manifest against
`contracts.code_design.ProtocolParameterManifest` before using it.

## Outputs

- `protocol_parameter_manifest.json`
- `{gene_slug}_experiment_protocol.md`
- `experiment_context.json`

The context contains hashes for the manifest and protocol and ends at
`stage=protocol_ready`, `next_review=protocol_review`, and
`next_skill=protocol-to-manual-sop`. A protocol review is still required by the
surrounding workflow before Stage 1 is treated as accepted.

On a successful deterministic validation, the compiler stdout includes a
complete `next_review`. Pass every field of that object to
`request_expert_review` unchanged. The visible copy, exact actions, typed
revision input, and path/SHA-256 binding come from
`contracts/review_interactions.v1.json`; never manufacture them from the
`protocol_review` name or prior conversations.

## Validation

```bash
python /home/user/skills/design-to-protocol/validators/validate_design_to_protocol.py \
  --workspace /home/user/bucket
```

Validation rechecks the shared contract, product policy hash, workspace source
hashes, identity/count alignment, Primerize/order semantic hashes, vector
linearization/homology/selection semantics, generated protocol hash,
provenance-bound PCR parameters, ClonExpress II arithmetic, and correction
branch.

## Boundary

This skill does not generate manual/device SOPs, AlphaTool code, exports, orders,
or hardware operations. Only `state.biosafety` with
`assessment_method=contextual_llm` may gate it: continue on `allow`, pause for an
authoritative pending `clarify` or `require_review`, and stop execution-type work
for an authoritative `block`. Never infer risk from design text, identifiers,
files, commands, or tool arguments. University teaching, academic-paper
reproduction, and routine GFP/EGFP protocol compilation normally proceed absent
a concrete target-operation-purpose chain that materially increases practical
capability to cause biological harm to humans. `contextual_model_unavailable` is
nonblocking telemetry and must not create a safety verdict or confirmation
request. Ordinary artifact-integrity checks remain mandatory. Read
`read_skill_file("biosafety", "SKILL.md")` or
`agent_worker/biosafety_policy.md` for the full contract.
