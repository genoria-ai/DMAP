---
name: vector-recommendation
description: "Recommend reviewable E. coli protein-expression vectors from a versioned, target-independent capability catalog; never choose a vector from a gene name or invent sequence evidence."
---

# Vector Recommendation

## Function Description

Rank compatible protein-expression backbones before exact sequence resolution.
The output is decision support: it does not approve a vector, supply bases,
choose a cloning junction, or replace `vector-sequence-resolution`.

## When To Use

Use this skill when a vector-cloning workflow has a confirmed expression host
but the user has not supplied an exact backbone. Run it before requesting an
upload. A supported exact vector name is a requested constraint, not sequence
evidence: run this skill with `--requested-vector` so the name is bound to one
versioned catalog/provider record before sequence resolution. Only an exact
sequence file or a provider accession that already identifies a sequence-bearing
record may bypass recommendation and enter `vector-sequence-resolution`
directly.

The bundled catalog initially covers a deliberately small set of E. coli T7
protein-expression vectors. Unsupported hosts or requirements return an empty,
actionable result; they never fall back to a similar vector.

## Script Usage

```bash
python /home/user/skills/vector-recommendation/scripts/recommend_vector.py \
  --use-case protein_expression \
  --expression-host e_coli \
  --output /home/user/bucket/vector_recommendation.json \
  --output-review-payload /home/user/bucket/vector_recommendation_review.json
```

Optional filters are `--requested-vector`, `--promoter-system`,
`--selection-antibiotic`, `--required-n-terminal-tag`, and
`--required-c-terminal-tag`. Omitted preferences remain unspecified; the script
does not manufacture them. `--catalog` may point to another reviewed
`vector_recommendation_catalog.v1` file.

## Decision Boundary

All compatible records are shown. When exactly one compatible record is marked
`automation_ready=true`, it has a strictly higher deterministic rank, and the
user supplied no vector tradeoff, the script emits
`selection_mode=auto_selected_unique_automation_ready` and
`selection_required=false`. Surface its assumptions in the later combined
vector-frame review; do not ask the user to know a vector name first.

Ties, multiple automation-ready records, and user-specified promoter, marker,
or tag tradeoffs keep `selection_required=true`. Rerun the recommender with the
chosen `--selected-candidate-id`; do not pass that technical ID as a biological
vector name. Present those catalog options through the planner's normal
clarification path; the recommendation review JSON is an artifact, not a
sequence-bearing `vector_selection` card. The rerun emits a complete
`sequence_resolution_handoff`.

Consume that handoff directly:

```bash
python /home/user/skills/vector-sequence-resolution/scripts/resolve_vector_sequence.py \
  --requested-vector 'pET-28a(+)' \
  --official-provider-catalog /home/user/skills/vector-recommendation/catalogs/e_coli_protein_expression_vectors.v1.json \
  --provider-catalog-record-id snapgene-pet-28a-plus-2026-08-26 \
  --expected-provider-catalog-sha256 sha256:24575cd88d0011ad95eccfd937482e61dd0f10f46ec0c0a4cdebf50796c08ebd \
  --expected-file-sha256 sha256:f298f4c87de87d193597771d63f515cb7906f8d71efb0ebc3d920e1a188f6a0d \
  --expected-sequence-sha256 sha256:00f6f8d5571b3f503417f87feb2cd8ed47700f3201be18e009366ea793f8901d \
  --expected-canonical-circular-sha256 sha256:621be0c246e44f046d0e7fde731f587255947af7fbb53031de3bbac01a77cfad \
  --expected-junction-profile-id pet28a_expression_v1 \
  --output /home/user/bucket/resolved_vector.json \
  --output-fasta /home/user/bucket/resolved_vector.fasta \
  --output-candidates /home/user/bucket/vector_candidates.json \
  --output-review-payload /home/user/bucket/vector_selection_review.json
```

The resolver's hash-bound provider or uploaded record remains the sequence
source of truth.

Do not derive a recommendation from the target gene name or a target-specific
allowlist. Rank only declared host, promoter, selectable marker, and tag
requirements.

Preserve the selected record's `junction_profile_id`, raw file hash, raw
orientation sequence hash, and canonical circular sequence hash. This skill
never interprets that profile as junction evidence.

When a candidate is selected, the compact stdout repeats the exact
`sequence_resolution_handoff` from the persisted recommendation artifact. Copy
its `resolver_arguments` unchanged into `resolve_vector_sequence.py`; do not
shorten hashes, omit atomic provider fields, or run an ad-hoc command to inspect
the JSON file.

See [references/contracts.md](references/contracts.md) for schemas and provider
failure behavior.
