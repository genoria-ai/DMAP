# Vector sequence resolution contracts

## `resolved_vector.v1`

A successful result has `status=success`, `resolution_state=resolved`, and one
`selected_record`:

```json
{
  "schema_version": "resolved_vector.v1",
  "status": "success",
  "resolution_state": "resolved",
  "requested_vector": {"name": "pExample", "accession": null},
  "selected_record": {
    "candidate_id": "vector-sha256-0123456789abcdef",
    "id": "pExample",
    "name": "pExample",
    "accession": null,
    "sequence": "ACGT...",
    "length_bp": 4000,
    "topology": "circular",
    "source_format": "genbank",
    "source_path": "/absolute/path/pExample.gb",
    "source_file_sha256": "sha256:...",
    "sequence_sha256": "sha256:...",
    "canonical_circular_sha256": "sha256:...",
    "feature_summary": [],
    "selection": {
      "method": "explicit_vector_file",
      "explicit": true,
      "matched_alias": null
    },
    "provenance": {
      "provider": "uploaded_file",
      "provider_record_id": "pExample"
    }
  }
}
```

The biological sequence hash is calculated over uppercase unambiguous DNA
without whitespace. The file hash is calculated over the exact source bytes.
Consumers must verify both when the source file remains available. An unknown
topology must not be relabeled as circular by a consumer.

For a confirmed circular molecule, `canonical_circular_sha256` is invariant to
the submitted origin and to reverse-complement orientation. Candidates are
deduplicated by this canonical hash only when their topology is explicitly
circular. Raw `sequence_sha256` values remain in the evidence trail; canonical
equivalence never erases the originally submitted bytes.

Unresolved results have `selected_record=null` and one of these states:

- `candidate_selection_required`: several distinct eligible records exist;
- `exact_source_required`: no full sequence-bearing evidence was supplied;
- `sources_unavailable`: an exact provider fetch failed and no local evidence
  resolved it;
- `selected_candidate_unavailable`: a requested candidate ID is absent or no
  longer eligible.

For a no-upload name route, `selection.method=unique_authoritative_name_search`
is allowed only when the bounded ENA metadata result is not truncated, its
authoritative `hitCount` is exactly one, its title normalizes exactly to the
requested name, and the fetched exact EMBL record independently has the same
`DE` title, a matching accession and declared length, complete non-partial
scope, and explicit circular topology. The emitted proof is
`unique_exact_complete_circular_record`. A missing/malformed hit count, a
single approximate title, or a linear/unknown-topology record is not this proof
and must remain a review candidate.

## `vector_source_decision.v1`

This optional artifact authorizes the explicit uploaded/private-vector route
without fabricating a catalog recommendation. It is emitted only alongside a
successful `resolved_vector.v1` produced from exactly one direct
`--vector-file`. The selected record must have
`selection.method=explicit_vector_file`, `selection.explicit=true`,
`full_record=true`, `partial=false`, and `topology=circular`.

```json
{
  "schema_version": "vector_source_decision.v1",
  "status": "ready_for_design",
  "source_route": "explicit_exact_artifact",
  "recommendation_used": false,
  "selection_required": false,
  "decision_owner": "user",
  "query": {
    "expression_host": "e_coli",
    "use_case": "protein_expression",
    "requested_vector": "private vector label"
  },
  "declared_artifact": {
    "source_kind": "user_upload",
    "path": "/absolute/path/private_vector.gb",
    "sha256": "sha256:..."
  },
  "resolved_vector_binding": {
    "schema_version": "resolved_vector.v1",
    "path": "/absolute/path/resolved_vector.json",
    "sha256": "sha256:...",
    "payload_sha256": "sha256:..."
  },
  "selected_source": {
    "candidate_id": "vector-sha256-...",
    "id": "private-vector-record",
    "name": "private-vector-record",
    "accession": null,
    "length_bp": 5000,
    "topology": "circular",
    "source_format": "genbank",
    "source_path": "/absolute/path/private_vector.gb",
    "source_file_sha256": "sha256:...",
    "sequence_sha256": "sha256:...",
    "canonical_circular_sha256": "sha256:...",
    "full_record": true,
    "partial": false,
    "selection_method": "explicit_vector_file",
    "provenance_provider": "uploaded_file",
    "provider_record_id": "private-vector-record"
  },
  "label_binding": {
    "declared_label": "private vector label",
    "resolved_name": "private-vector-record",
    "match_basis": "explicit_uploaded_sequence_artifact"
  }
}
```

`expression_host` and `use_case` are normalized lowercase tokens and must both
come from confirmed workflow context. `requested_vector` is the user's declared
label or `null`; it is not required to equal the record's internal name.
`match_basis=explicit_uploaded_sequence_artifact` states that exact uploaded
bytes and hashes establish identity. Consumers must verify all three biological
bindings—the uploaded file hash, raw-orientation sequence hash, and canonical
circular molecule hash—plus the `resolved_vector_binding` file and payload
hashes before using this decision.

This contract never applies to a workspace replay, catalog/provider record,
accession result, selected-candidate replay, unknown/linear topology, partial
record, or multiple uploaded files. Those routes retain their existing
recommendation or review requirements. The resolver registers the decision in
stdout with role `vector_source_decision`, its schema, absolute path, file
SHA-256, and semantic payload SHA-256.

## `vector_sequence_catalog.v1`

Catalogs are configuration, not an implicit built-in database. Each record must
contain one exact sequence source and provenance:

```json
{
  "schema_version": "vector_sequence_catalog.v1",
  "records": [
    {
      "id": "catalog-id",
      "name": "display name",
      "aliases": ["exact alias"],
      "accession": "optional INSDC accession",
      "topology": "circular",
      "sequence_file": "records/vector.gb",
      "expected_sequence_sha256": "sha256:...",
      "source": {
        "provider": "institutional_catalog",
        "citation": "source citation or record provenance"
      }
    }
  ]
}
```

`sequence_file` is resolved relative to the catalog file. Inline `sequence` is
also accepted, but its provenance is the catalog file itself. If an expected
sequence or file hash is present, a mismatch excludes the record.

## Exact Official-Provider Binding

The optional `vector_recommendation_catalog.v1` is owned by
`vector-recommendation`. Vector resolution consumes only an exact name/alias or
catalog-record-ID match and its `sequence_provider` binding. The binding fixes
the HTTPS detail and download endpoints, expected provider metadata, file byte
count and hash, parsed sequence length/topology/hash, canonical circular hash,
attribution, and `junction_profile_id`. Recommendation handoffs additionally
bind the catalog file SHA-256, record ID, provider-file SHA-256, both sequence
hashes, and junction-profile ID on the resolver CLI. When any handoff pin is
present, every uploaded, workspace, configured-catalog, saved-provider, ENA, or
official-provider candidate must prove the same length, circular topology, and
raw-orientation or canonical molecule hash. A local source cannot bypass a
frozen recommendation binding.

`junction_profile_id` is preserved as provenance only. It is not evidence for a
cloning junction until a downstream hash-bound junction catalog verifies it
against the resolved canonical circular molecule.

Provider attempts use `provider=snapgene`,
`database=official_plasmid_resource`, and request kinds `snapgene_detail` and
`snapgene_download`. Metadata, filename, length, file-hash, or sequence-hash
drift is reported as `status=invalid_record`; network/HTTP availability remains
`status=unavailable`. Timeouts, rate limits, and 5xx failures are retryable;
identity or content drift is not. A successful detail response remains in the
attempt audit if a later download or validation fails.

SnapGene responses are streamed through a hard byte cap. `Content-Length`, when
present, must agree with the frozen byte count; the actual bounded body length
and file hash are authoritative when the header is absent. Redirects, alternate
hosts, changed provider files, and an ENA record with a different frozen
molecule hash fail closed. None authorizes a sequence guess.

SnapGene feature coordinates are zero-based and end-exclusive. `start`, `end`,
and `strand` are always present; an unavailable field is `null`, and the parser's
original display `location` is retained.

## Provider response

Saved provider JSON may expose records at top-level `records` or `candidates`.
Each sequence-bearing record must identify a full record (`record_role` absent
or `whole_record`) and contain `sequence`, `name`/`id`, optional `accession`,
`topology`, and structured provenance. Metadata-only, partial, CDS-only, or
ambiguous-base records remain visible but are not eligible for resolution.

## ENA name discovery

Name discovery uses the official EMBL-EBI Search `embl` index only as an INSDC
accession discovery source. It requests a quoted `description` query and the
`description,molecule_type` fields. It returns no accepted bases. Every
discovered accession is fetched independently through the authoritative ENA
Browser EMBL endpoint and parsed with the exact-accession checks before the
candidate may be eligible.

The resolver enforces these fixed bounds:

- HTTPS on `www.ebi.ac.uk` only, with redirects rejected and paths constrained
  to the EBI Search EMBL index or ENA Browser EMBL endpoint;
- at most 200 characters in the requested name;
- 25 metadata records plus one truncation probe, ranked without target-specific
  vector mappings, with at most five retained for exact-record retrieval;
- 1 MiB for metadata and 16 MiB per exact EMBL record;
- 10 seconds for the metadata request and each name-discovered record fetch;
- one metadata request and at most five exact-record requests per resolver run.

`--disable-name-search` suppresses only this discovery mode.
`--no-network` suppresses the official SnapGene provider, ENA discovery, and
exact-accession retrieval. A search or record outage does not erase local
candidates and is represented as an unavailable provider attempt rather than a
biological no-match.

## Terminal source-exhaustion receipt

`resolved_vector.v1.source_exhaustion` uses
`schema_version=vector_source_exhaustion.v1`. It is terminal only when
`complete=true`, `identity_basis` is present, the configured and attempted source
ID sets are identical, `remaining_source_ids`, `suppressed_source_ids`, and
`configuration_errors` are empty, every recorded outcome is terminal, and
`eligible_candidate_count=0`. A frozen autonomous recommendation uses
`identity_basis=frozen_recommendation_handoff`.

Only this complete receipt may emit `decision_owner=user`,
`fallback_allowed=true`, and `retryable=false`. The worker additionally binds the
receipt to the latest canonical resolver run and the exact registered
`resolved_vector` artifact path, file SHA-256, and payload SHA-256 before showing
fallback actions. Any incomplete or forged receipt remains
`decision_owner=agent`; disabling networking or name search never proves
exhaustion.

`provider_attempts` records the metadata call with
`request_kind=name_search`, its retained result count, authoritative `hitCount`,
truncation state, limits, response SHA-256, and any final
`unique_exact_complete_circular_record` proof. Each subsequent EMBL request has
`request_kind=name_search_exact_record` and the discovered accession. Failed
attempts retain their endpoint, error type, attempt count, and availability
classification.

## Review payload

`vector_selection_review.v1` contains metadata and hashes, never the full
sequence. Selection is by stable `candidate_id`. The companion
`vector_candidates.v1` preserves the exact candidate records needed for a
deterministic rerun.

Name-discovered candidates expose discovery provenance and use
`match.kind=name_search_candidate` with
`required_confirmations=["name_search_identity"]` unless the exact proof above
is present. Selecting a reviewed candidate does not turn the title into sequence
evidence: rerunning with `--selected-candidate-id` must repeat or reuse the same
exact records so the selected candidate ID and sequence hash remain stable.
Records explicitly scoped as partial sequences, sequence fragments,
polylinkers, oligonucleotides, or cloning-site subrecords have
`eligible=false` and cannot be selected as a backbone.

## Registered artifact binding

CLI stdout registers `resolved_vector`, `vector_candidates`, and
`vector_selection_review` JSON artifacts with absolute paths, strict file
SHA-256 digests, schema versions, and `payload_sha256`. The semantic digest is
computed over canonical JSON (`sort_keys=true`, compact separators, UTF-8)
after excluding transient top-level `artifact` and `output_artifacts` fields.
The FASTA artifact has a file SHA-256 but no JSON payload digest.
