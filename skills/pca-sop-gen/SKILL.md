---
name: pca-sop-gen
description: "Compatibility router for the legacy pca-sop-gen skill name. Delegate execution to the deterministic protocol-to-manual-sop product path and its registered, hash-bound resources; never load historical fixed-example rule files as runtime instructions."
metadata:
  version: "3.0"
---

# PCA SOP Gen (Compatibility Wrapper)

This skill name is retained for compatibility with legacy Todos and sessions, but it is **not a primary workflow node and does not generate an SOP itself**.

## Required Approach

1. Read `protocol-to-manual-sop/SKILL.md`.
2. Use `protocol-to-manual-sop` as the actual execution node.
3. Use only the resources registered for Stage 1 in
   `agent_worker/code-design-harness-registry.json`. In particular, obtain fixed
   PCA parameters from the hash-bound
   `contracts/pca_assembly_v1_parameter_policy.json` and obtain target-specific
   values from the bound workspace artifacts.
4. Do **not** load `rules/pca_expert_rules.md` or
   `rules/pca_sop_writing_standards.md` as runtime instructions. They are
   historical sources containing fixed examples such as a 21-oligo design;
   treating those examples as defaults would corrupt arbitrary-current designs.

## Current Standard Outputs

- `{gene}_manual_sop.md`
- The validated Stage 1 context, review payload, and frozen bundle defined by
  `protocol-to-manual-sop/SKILL.md`

The source `experiment_context.json` remains immutable.

The review type remains:

- `sop_review`

The legacy two-step naming convention `filled_protocol.md -> pca_manual_sop.md` remains readable for compatibility but is no longer the public primary-workflow standard.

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
  SOP generation normally proceed unless the complete context establishes a
  concrete target-operation-purpose chain that materially increases practical
  capability to cause biological harm to humans.
- `contextual_model_unavailable` is nonblocking operational telemetry; it must
  not create a safety verdict or confirmation request.
- Continue enforcing ordinary non-safety controls. For the full contract, read
  `read_skill_file("biosafety", "SKILL.md")` or
  `agent_worker/biosafety_policy.md`.
