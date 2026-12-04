# I/O Contract

## Inputs

- Prefer one explicitly selected PCA primer JSON file. CSV is accepted only for legacy-workflow compatibility.
- Primer schema and junction mode are authoritative and must agree:
  - `primerize_pca.v1` uses `vector_homology_junction.v1` with `primer_binding.mode=terminal_tails`; reconstruction strips only hash-verified 5' tails via `annealing_sequence`.
  - `primerize_pca.v2` uses `vector_homology_junction.v2` with `primer_binding.mode=target_encoded`; `gene_length`/`sequence_checksum` alias the full `assembly_target`, all primers encode that complete target without `five_prime_tail`, and `core_insert` binds its exact interval and hash independently.
- A ready handoff must explicitly receive the `error_correction_plan.v1` produced by that primer JSON. Prefer the CLI argument `--error-correction-plan <exact-path>`; for compatibility, primer `provenance.error_correction_plan={path,sha256}` is also accepted. When both are present, they must identify the same file and hash. Workspace-glob selection is prohibited.
- JSON `provenance` is the sole authoritative upstream lineage. Every artifact pointer must contain a workspace-local `path` and `sha256`:
  - `optimization_report` must bind the same core target-sequence hash and explicitly record the expression host.
  - `sequence_identity` / `sequence_identity_approval`, when present, must agree with the optimization identity binding.
  - `vector_homology_junction`, when present, must bind the actual terminal primer names, sequence hashes, and complete `primer_set_sha256`.
- Workspace globs, lexicographic filename ordering, and unbound search/optimization JSON files are hints only and may not enter a ready handoff.

## Outputs

- `{gene_slug}_oligo_order.csv` or a user-specified order file.
- `design_report.md`.
- `design_handoff.json`, generated only when hash-bound provenance and the expression host are complete.
- The order table uses `Amount(nmol)`, and JSON uses `amount_nmol`, for the amount of substance in each labeled tube. Legacy `concentration_nmol` remains readable for compatibility but is no longer emitted because it was mislabeled.
- `design_handoff.error_correction` must retain `assessed`, decision, executable rounds, the assessed-versus-executable `round_assessment`, residual-risk downstream action, target/primer-set input binding, and the correction plan's workspace-relative path plus file SHA-256.
- For `primerize_pca.v2`, `design_handoff.sequence_targets` must retain both the physical `assembly_target` and biological `core_insert`. Error-correction length thresholds, sequence hash, and `sequence_scope=physical_assembly_target` bind the former; optimization provenance binds the latter.
- `design_handoff.readiness` and the stdout payload must explicitly distinguish `order_package_ready`, `order_approved`, `order_submitted`, `oligos_available`, and `protocol_entry_ready`. The generator may set only the first field to true; it must not claim that an order was submitted, synthesized, or received.
- `automation_readiness.ready_for_automation` is true only when `assembly_mode=vector_cloning`, vector homology is verified, the downstream `design-to-protocol` preflight has no unresolved blockers, and the hash-bound correction plan is either `recommended=false, rounds=0` or the reviewed one-round `recommended=true, rounds=1, protocol_schema=t7e1_correction_protocol.v1` form. An automatic two-round risk assessment may use that one-round executable form only when it explicitly records the unexecuted additional round and residual-risk review requirement. It must be false for gene-only mode, an unknown mode, executable multi-round correction, an invalid or hidden round disclosure, or any compiler blocker.
- `protocol_entry_validation` must retain the downstream compiler preflight `status` and each concrete blocker code/message. A filename or self-reported ready Boolean is not a substitute.
- In `design_report.md`, keep total ordered oligo bases separate from expected assembled-product length. Gel-band size and extension time use the reconstructed product length; for vector routes, use the verified post-PCR insert length. Never use the sum of overlapping oligo lengths.

## Required `design_handoff.gene_info` Fields

- `gene_id`
- `gene_slug`
- `accession`
- `source_organism`
- `expression_host`
- `assembly_strategy`
- `oligo_count`
- `identity_confidence`
- `identity_sources`

## Failure Conditions

- The input file does not exist or contains no oligos.
- An explicit provenance path escapes the workspace, a file is missing, or a file/sequence hash does not match.
- Primer/junction schema or binding modes disagree; terminal names, target-encoded sequences, legacy tails/annealing sequences, core intervals, composition hashes, or set hashes disagree.
- The error-correction artifact escapes the workspace, does not use `error_correction_plan.v1`, has a binding other than verified, disagrees on target/primer-set hash, length, or oligo count, has contradictory decision/recommended/rounds values, or has an invalid assessed/executable-round disclosure.
- The CLI correction path and primer-provenance correction pointer disagree.
- Identity fields contain placeholders such as `gene`, `Unknown`, or `None`.

When the explicit expression host or hash-bound provenance is missing, the skill may generate an order/report, but it must return `status=requires_input`, `handoff_ready=false`, and must not generate a new `design_handoff.json`.
When the correction plan is missing, the skill may likewise generate only a draft order/report and must block the handoff. A selected but mismatched correction plan must return an error before the order file is written.
When the vector junction is missing, the handoff vector must be `unresolved`; never default to a vector.
