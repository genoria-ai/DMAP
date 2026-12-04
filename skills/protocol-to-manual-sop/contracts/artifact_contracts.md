# Stage 1 artifact contracts

The shared Pydantic models in `contracts/code_design.py` are authoritative for
machine-readable payloads. This file describes their Stage 1 use.

## Manual SOP

`{gene_slug}_manual_sop.md` must contain:

- canonical gene length, primer count, vector identity, and vector length;
- the manifest-bound PCA reaction volume, cycles, annealing, and extension;
- the manifest-bound colony-PCR annealing, cycles, and extension;
- the exact oligo-pool total derived from primer count;
- ClonExpress II C112 target masses and dynamic concentration formulas;
- only the error-correction branch selected by the correction-plan artifact;
- explicit phases, numbered operations, containers, stopping points, dynamic
  records, QC conditions, and no vague repeat/quantity language.

The SOP is a review candidate. It is not hardware input and cannot authorize a
wet-lab or device run.

## Review payload

`manual_sop_review_payload.json` validates as `ManualSopReviewPayload`. It
references the SOP, deterministic validation result, source protocol, parameter
manifest, handoff, review form, rubric, and validation report. Every referenced
file must carry `sha256` and `size_bytes`.

## Review input manifest

`stage1_review_input_manifest.json` validates as `StageInputManifest` with:

- `stage=stage1_protocol_to_manual_sop`
- `run_kind=review`
- `context_policy=artifact_only`
- one required `stage_bundle_manifest` ArtifactRef naming the frozen outer
  bundle and carrying its exact SHA-256 and size
- source protocol and parameter manifest among required roles
- no chat history or session log as reviewer prompt memory

## Frozen bundle

`stage1_bundle_manifest.json` validates as `ArtifactBundle` and has:

- `kind=stage_output`
- `frozen=true`
- the same workflow/stage identifiers as its output manifest
- hashed SOP, handoff, session log, expert form, rubric files, validation report,
  and review payload
- a passing non-skipped validation result

The frozen bundle intentionally excludes `stage1_review_input_manifest.json`.
This removes a circular hash: the bundle is frozen first, and the later review
input points to it. A structured `ReviewResult` must bind both the exact
`bundle_id` and this outer bundle file SHA-256.

Changing any bundled file after generation invalidates its recorded digest and
requires rebuilding and re-reviewing the bundle.

## Stage context

`stage1_context.json` is a sidecar state summary. It records hashes of the
immutable source context, source protocol, parameter manifest, frozen bundle,
and review input manifest. It must end at:

```json
{
  "stage": "manual_sop_review_pending",
  "next_review": "sop_review",
  "next_skill": null
}
```

It never replaces or rewrites `experiment_context.json`.
