# Vector Recommendation Contracts

## `vector_recommendation_catalog.v1`

The catalog is metadata, not a sequence database. Each record declares stable
identity aliases, expression capabilities, and an exact provider binding. It
must not contain gene-to-vector mappings or unreviewed DNA bases.

Required record fields are `id`, `junction_profile_id`, `name`, `aliases`, `expression_hosts`,
`vector_class`, `promoter_systems`, `selection_antibiotics`,
`available_n_terminal_tags`, `available_c_terminal_tags`, `catalog_priority`,
`automation_ready`, `automation_blockers`, and `sequence_provider`.

`junction_profile_id` is only a stable cross-skill lookup key. This skill does
not contain or approve junction positions, restriction sites, or homology arms.
The downstream junction catalog must independently bind that profile to the
same canonical circular molecule hash.

An official SnapGene provider binding contains:

- exact detail and download HTTPS URLs;
- provider set, plasmid, display name, author, and filename;
- expected downloaded-file byte count and SHA-256;
- expected parsed sequence length, topology, sequence SHA-256, and canonical
  circular SHA-256;
- attribution and use-scope evidence recorded from the official collection
  page.

## `vector_recommendation.v1`

`selection_mode=auto_selected_unique_automation_ready` is allowed only when one
compatible automation-ready record is the unique strict rank leader and no
vector tradeoff was supplied. `status=ready_for_resolution` then carries the
selected candidate and exact resolver handoff without a separate review.
`selection_mode=review_required` retains explicit selection for ties, multiple
automation-ready choices, or user tradeoffs. `status=no_compatible_vector` is
an empty result and must not be replaced with an approximate record.
An explicit selection whose catalog record has `automation_ready=false` emits
`status=selected_with_automation_blockers`; sequence resolution may proceed,
but the full AlphaTool path must not claim readiness until those blockers are
resolved.

Every candidate reports `eligible`, `exclusion_reasons`, score, matching facts,
tradeoffs, and a sequence-resolution handoff containing the exact vector name,
catalog record ID, recommendation catalog absolute path and file SHA-256,
`junction_profile_id`, provider file SHA-256, and both the raw-orientation and
canonical circular sequence hashes. Once a candidate is selected, the top-level
handoff also supplies a nested `resolver_arguments` object as the complete,
directly consumable CLI binding. No sequence bases or junction evidence are
emitted.
CLI stdout registers both JSON files in `output_artifacts` with roles
`vector_recommendation` and `vector_recommendation_review_payload`, absolute
paths, strict file SHA-256 digests, schema versions, and `payload_sha256`.
`payload_sha256` is the SHA-256 of canonical JSON (`sort_keys=true`, compact
separators, UTF-8) after excluding transient top-level `artifact` and
`output_artifacts` fields. This binds the registered artifact to the semantic
payload a runtime consumer validates.

## `vector_recommendation_review.v1`

The review artifact is `decision=not_required` for an autonomous or already
explicit selection. Otherwise it contains one option per eligible record and
preserves the same candidate IDs. Consume a chosen ID by rerunning
`recommend_vector.py --selected-candidate-id`; never send the ID to a sequence
provider as a vector name. The recommendation artifact uses the planner's
ordinary clarification path and is not itself a runtime expert-review card.
After the rerun, the resolver authors the canonical
`vector_selection_review.v1` payload if multiple non-equivalent resolved
records still need human selection. When no compatible record exists, the
artifact asks for adjusted requirements or an exact source.

## Provider Failure

Provider failures distinguish invalid catalog bindings, unavailable HTTP
sources, changed metadata, changed downloaded files, and parsed-sequence drift.
Any mismatch fails closed. It is a source-recovery condition, not permission to
guess bases or silently select a derivative.
