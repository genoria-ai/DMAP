# Legacy-disabled Stage 2 review harness

This file is a non-executable tombstone. The former agentic review flow is not
registered and must not be loaded, copied, or used to generate findings,
review packages, device SOPs, ledgers, or bundles. In particular, it must not
authorize `run_code`, the legacy compile/emitter scripts, or self-authored
review receipts.

The only supported Stage 2 product path is defined by:

- `../SKILL.md`
- `../contracts/strict_v2.md`
- `../rubrics/strict_v2.md`
- `../templates/strict_v2_review_checklist.md`
- `../scripts/compile_strict_pca_action_manifest.py`

Canonical discovery and execution policy come from
`agent_worker/code-design-harness-registry.json` and
`agent_worker/skill-index.json`. If those registries do not select a trusted
strict-v2 review path, Stage 2 review remains unavailable; do not fall back to
this file or reconstruct the retired workflow.
