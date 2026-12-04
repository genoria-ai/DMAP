---
name: pca-protocol-gen
description: "Compatibility wrapper that preserves the legacy skill name after migration to design-to-protocol. Fixes assembly_strategy=PCA, compiles design_handoff.json into {gene}_experiment_protocol.md and experiment_context.json, then enters protocol_review."
---

# PCA Protocol Gen (Compatibility Wrapper)

This skill name is retained for compatibility with legacy Todos and sessions, but it is **no longer a primary workflow node**.

## Required Approach

1. Read `design-to-protocol/SKILL.md`.
2. Execute according to `design-to-protocol`.
3. Fix `assembly_strategy=PCA`.

Recommended command:

```bash
python /home/user/skills/design-to-protocol/scripts/compile_design_to_protocol.py \
  --workspace /home/user/bucket
```

Required outputs:

- `protocol_parameter_manifest.json`
- `{gene}_experiment_protocol.md`
- `experiment_context.json`

Do not continue exposing the legacy `filled_protocol.md` as the primary workflow artifact.

`scripts/fill_protocol.py` is an internal renderer. It must receive a ready manifest that has passed the shared `ProtocolParameterManifest` validation. It no longer fills defaults from the handoff for gene length, oligo count, vector/homology arms, PCR cycles/extension, or ClonExpress II molar amounts. Do not invoke it directly to bypass `design-to-protocol`.

For paper-aligned `primerize_pca.v2`, render both the biological core-insert
length and the physical PCA assembly-target length. Use the latter for PCA,
Post-PCR, T7E1, PCR-extension, and gel-size parameters. The final plasmid
identity remains linearized vector plus the core insert after homology overlaps
merge. Preserve explicit legacy `primerize_pca.v1` terminal-tail behavior.

For error correction, the renderer supports the explicit no-correction branch
and exactly one hash-bound `t7e1_correction_protocol.v1` round. It reads every
reaction and thermal value from `protocol_parameters.error_correction`; it does
not infer those values from gene length. If the risk assessment indicated two
rounds, the renderer must show that only one reviewed round is executed, that
the additional round is not executed, and that protocol review must accept the
residual fidelity risk. Explicit executable multi-round plans remain
fail-closed.

The legacy `--vector-name/--vector-length` arguments are consistency assertions against the ready manifest only. They no longer override vector facts; mismatched values fail immediately.

## Contextual Safety Boundary

- Only `state.biosafety` with `assessment_method=contextual_llm` may gate this
  skill. A risk label without that method is not authoritative.
- Continue on `allow`. Pause only for an authoritative pending `clarify` or
  `require_review`, and stop execution-type work only for an authoritative
  `block` decision.
- Never derive or escalate risk from biological terms, identifiers, sequence
  fragments, source categories, files, Todo descriptions, commands, or tool
  arguments. Do not perform a secondary tool-input safety scan.
- GFP/EGFP, university teaching, academic-paper reproduction, and routine PCA
  protocol compilation normally proceed unless the complete context establishes
  a concrete target-operation-purpose chain that materially increases practical
  capability to cause biological harm to humans.
- `contextual_model_unavailable` is nonblocking operational telemetry; it must
  not create a safety verdict or confirmation request.
- Continue enforcing ordinary non-safety controls. For the full contract, read
  `read_skill_file("biosafety", "SKILL.md")` or
  `agent_worker/biosafety_policy.md`.
