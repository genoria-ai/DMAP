# Controlled design-to-protocol workflow

1. Read `design_handoff.json` as an artifact index.
2. Resolve one selected successful Primerize PCA artifact without using an
   arbitrary glob winner.
3. Resolve its exact core-insert FASTA inside the workspace. For v1, verify it
   against the top-level design target. For v2, verify it against
   `core_insert`, and independently verify that the top-level target is
   `left arm + core insert + right arm`.
4. Verify primer count against the Primerize rows, handoff counts, and order CSV.
5. If SequenceIdentityV3 exists, validate it with the shared model and prove a
   direct or optimization-lineage binding to the primer input.
6. Resolve a required `error_correction_plan.v1`, verify its hash and its length,
   count, decision, executable rounds, assessed rounds, and any residual-risk
   review disclosure against the selected design/handoff.
7. Resolve and independently recompute the schema-matched hash-bound circular vector,
   one/two-position retained linearized backbone, 15–20 bp homology arms,
   first/last primer boundary bindings, expected insert/construct, and selection marker.
   Never use a vector name/length default as cloning evidence.
8. Load the product PCA parameter policy and record its SHA-256.
9. Derive the per-oligo stock/working-solution/pool mass balance, critical PCA,
   colony-PCR, and ClonExpress II values with
   per-value origin/evidence.
10. Validate and write `protocol_parameter_manifest.json`.
11. Stop if it is blocked. If ready, render the protocol from that manifest,
    including any unexecuted correction-round disclosure, then write its
    immutable hash into `experiment_context.json`.
12. Run `validators/validate_design_to_protocol.py` and stop at protocol review.

Dynamic concentration-derived values remain formulas. Do not fabricate Qubit
measurements or material concentrations.
