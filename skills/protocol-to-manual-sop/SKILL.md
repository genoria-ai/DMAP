---
name: protocol-to-manual-sop
description: "Fail-closed Stage 1 compiler for PCA_ASSEMBLY_V1. Converts a hash-bound protocol and protocol_parameter_manifest.json into a validated manual SOP, frozen bundle, and independent sop_review payload. Stops before every device-specific stage."
---

# Protocol To Manual SOP

This skill is the first productized code-design stage. Its only supported build
is `PCA_ASSEMBLY_V1` protocol -> manual SOP candidate.

## Runtime truth

Use the resources registered in `agent_worker/code-design-harness-registry.json`.
In particular, read:

1. `contracts/io_contract.md`
2. `contracts/artifact_contracts.md`
3. `contracts/pca_assembly_v1_parameter_policy.json`
4. `rubrics/rubric_L2.md`
5. `guides/validation_matrix.md`

Historical workbench, golden-fixture, and PrepALL paths are not product inputs.
Do not reconstruct missing workbench files or use fixture defaults.

## Required inputs

The workspace must contain all of the following, with hashes linked by
`experiment_context.json` and `protocol_parameter_manifest.json`:

- `experiment_context.json` at stage `protocol_ready`
- the referenced `{gene_slug}_experiment_protocol.md`
- a ready `protocol_parameter_manifest.json`
- every source artifact named in the parameter manifest
- the product PCA parameter-policy resource with its recorded hash

Any missing, unresolved, path-escaping, or hash-mismatched input blocks Stage 1.
Only `PCA_ASSEMBLY_V1` is supported.

The deterministic SOP preserves the expert Phase map. It explicitly records why
Phases 4–6 are skipped when `error_correction=false`; for a reviewed one-round
plan it instead renders S4 quantification/input calculation, S5 slow annealing,
and S6 T7E1 digestion from the hash-bound parameter group, then binds the S7
Post-PCR template to `Tube#EC-MIX`. Multi-round plans remain blocked. The SOP
also contains three structured manual hard gates: S1-2 for physical oligo stock
state/concentration, S0-VECTOR for the pre-linearized vector
identity/integrity/concentration, and S11-0 for colony count, controls, and dead
volume. All S10 competent-cell steps are manual-only and must use finger-flick
mixing, never vortex or pipette mixing.

For a `primerize_pca.v2` source, the SOP must display the biological core insert
and physical PCA assembly target separately. All PCA/T7E1/Post-PCR extension and
gel expectations use the physical `left arm + core + right arm` target. The
expected assembled-plasmid record uses the core insert, because its vector-arm
overlaps merge into the backbone. A `primerize_pca.v1` source retains its legacy
terminal-tail scope; schema scopes must never be mixed implicitly.

## Build

Run the deterministic compiler:

```bash
python /home/user/skills/protocol-to-manual-sop/scripts/compile_protocol_to_manual_sop.py \
  --workspace /home/user/bucket \
  --protocol <CONTEXT_BOUND_WORKSPACE_RELATIVE_PROTOCOL> \
  --context <CONTEXT_BOUND_WORKSPACE_RELATIVE_EXPERIMENT_CONTEXT>
```

Both explicit input paths must exactly match the server-derived
`code_design_context`; the worker recomputes their SHA-256 values immediately
before execution. The parameter manifest is resolved only through the
hash-bound experiment context.

Do not pass `--skip-validation` or `--prepall-goal-draft`; both are rejected in
the productized chain. The compiler validates the SOP before emitting a frozen
bundle. It does not mutate the upstream `experiment_context.json`.

## Outputs and stop boundary

The build writes:

- `{gene_slug}_manual_sop.md`
- `stage1_context.json`
- `context_handoff.md`
- `session_log.md`
- `expert_review_form.md`
- `rubric_eval_L2.json` and `rubric_eval_L2_report.md`
- `manual_sop_validation_report.json`
- `manual_sop_review_payload.json`
- `stage1_review_input_manifest.json`
- `code_design_reviews/<workflow>/<stage>/<bundle>/<bundle-sha256>/stage1_bundle_manifest.json`

The compiler freezes the Stage 1 bundle under its content-addressed path first.
That outer bundle does not contain the review-input manifest itself. Only after
the bundle file is immutable does the compiler write the review
input with a required `stage_bundle_manifest` ArtifactRef carrying the exact
path, size, bundle ID, and hash. The independent `ReviewResult` must repeat
that bundle ID and hash; reviewing only the files listed inside the bundle is
not sufficient.

`stage1_context.json` must say `manual_sop_review_pending`, `next_review` must
be `sop_review`, and `next_skill` must be null. The source experiment context
remains byte-for-byte unchanged.

The frozen bundle is a review candidate, not an execution authorization.
Stage 2, Stage 3, device export, and hardware submission remain blocked until
an independent approved Stage 1 `ReviewResult` exists and a separately gated
downstream capability is explicitly enabled.

Successful compiler stdout contains a complete `next_review` outside the
frozen artifact payload. Pass it to `request_expert_review` unchanged. Its
visible copy, exact actions, and path/SHA-256 binding are loaded from
`contracts/review_interactions.v1.json`; the runtime must not derive buttons
from `sop_review`, bundle filenames, or prose.

## Validation

The compiler runs this command itself; it is also the supported standalone
check:

```bash
python /home/user/skills/protocol-to-manual-sop/validators/validate_manual_sop.py \
  /home/user/bucket/{gene_slug}_manual_sop.md \
  /home/user/bucket/{gene_slug}_experiment_protocol.md \
  /home/user/bucket/protocol_parameter_manifest.json \
  /home/user/bucket/manual_sop_review_payload.json
```

For the compiler's initial SOP check, the review payload does not exist yet and
the first three paths are used. Before bundle freeze, the compiler validates the
typed payload against the same manifest; the receipt boundary repeats that exact
cross-check against current artifact bytes. A completed-bundle standalone audit
must pass all four paths. Validation must exit 0. A heading-only match cannot compensate for a wrong
sequence length, primer count, vector, PCR parameter, ClonExpress II mass derivation,
or error-correction branch.

## Contextual Safety Boundary

Only `state.biosafety` with `assessment_method=contextual_llm` may gate this
skill. Continue on `allow`; pause only for an authoritative pending `clarify` or
`require_review`; and stop execution-type work only for an authoritative
`block`. Do not infer or escalate risk from protocol text, biological terms,
identifiers, files, commands, or tool arguments, and do not perform a secondary
tool-input safety scan. GFP/EGFP workflows, university teaching, academic-paper
reproduction, and routine SOP generation normally proceed absent a concrete
target-operation-purpose chain that materially increases practical capability
to cause biological harm to humans. `contextual_model_unavailable` is
nonblocking telemetry and must not create a safety verdict or confirmation
request. This skill never submits an order, connects to hardware, or starts a
run; its ordinary artifact-integrity controls remain mandatory. Read
`read_skill_file("biosafety", "SKILL.md")` or
`agent_worker/biosafety_policy.md` for the full contract.
