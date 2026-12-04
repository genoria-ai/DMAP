---
name: vector-sequence-resolution
description: "Resolve an exact cloning-vector sequence from uploaded/workspace evidence, an INSDC accession, a configured catalog, a hash-pinned official provider, or bounded ENA discovery. Use before vector assembly design; a name hit is not sequence evidence until its exact full record is fetched and verified."
---

# Vector Sequence Resolution

## Interaction Contract

Terminal user fallback is declared by
`contracts/vector_source_input.v1.json`. Preserve the resolver's exact
`input_contract_id` and path/SHA-256 binding. A missing or changed contract is
an Agent-owned producer repair, not permission for the runtime to invent an
upload card. The `exhausted_exact_vector_source` interaction may be emitted only
with the complete `vector_source_exhaustion.v1` receipt described below.
The upload action carries its accepted extensions, file-count limit, topology
confirmation extensions, confirmation copy, and confirmation metadata. Pass
those fields unchanged; clients must not recreate circular-vector rules.
Historical checkpoint action aliases are isolated in
`contracts/interaction_compatibility.v1.json`. They are read-compatibility
metadata only and must never be emitted on a fresh card.

## Function Description

Produce one hash-bound, full-length vector record before selecting cloning
junctions or designing homology arms. This capability resolves sequence evidence;
`vector-assembly-design` consumes the approved result and owns junction design.

## When to Use / When Not to Use

Use this skill whenever a vector-cloning route needs an exact backbone sequence,
whether the source is an upload, a prior session artifact, an accession, a saved
provider response, a configured institutional catalog, or bounded ENA discovery
when only a requested vector name is available.

Do not use it to choose cloning sites, infer homology arms, validate an insert's
reading frame, or design oligos. Do not use gene/protein search results, a vector
display name, an approximate alias, or a catalog length as sequence evidence.

## Script Usage

Run the deterministic resolver with every source already available in the
workspace. Prefer explicit evidence in this order:

1. an uploaded FASTA, GenBank, or SnapGene file;
2. a previously resolved vector or declared vector-sequence artifact;
3. an exact INSDC accession or a saved provider response containing full bases;
4. a configured local sequence catalog with source provenance;
5. an exact name or alias in the bundled, hash-pinned official-provider catalog;
6. bounded ENA/INSDC name discovery when no eligible evidence exists.

```bash
python /home/user/skills/vector-sequence-resolution/scripts/resolve_vector_sequence.py \
  --requested-vector "vector name or exact accession" \
  --vector-file /home/user/bucket/vector.gb \
  --output /home/user/bucket/resolved_vector.json \
  --output-fasta /home/user/bucket/resolved_vector.fasta \
  --output-candidates /home/user/bucket/vector_candidates.json \
  --output-review-payload /home/user/bucket/vector_selection_review.json
```

Use `--workspace-artifact` repeatedly for explicit files already declared by
the session. It accepts FASTA/GenBank/SnapGene, `resolved_vector.v1`,
`vector_candidates.v1`, or a manifest whose vector artifact has an explicit
path and optional SHA-256. Do not glob the workspace or select a file merely
because its name resembles the requested vector.

When `--vector-file` is the user's exact private or modified backbone, emit a
separate source-route decision for downstream design. This route deliberately
bypasses vector recommendation because the uploaded molecule, not a catalog
label, is the identity evidence:

```bash
python /home/user/skills/vector-sequence-resolution/scripts/resolve_vector_sequence.py \
  --requested-vector "user-declared label" \
  --vector-file /home/user/bucket/private_vector.gb \
  --expression-host e_coli \
  --use-case protein_expression \
  --output-source-decision /home/user/bucket/vector_source_decision.json \
  --output /home/user/bucket/resolved_vector.json \
  --output-fasta /home/user/bucket/resolved_vector.fasta \
  --output-candidates /home/user/bucket/vector_candidates.json \
  --output-review-payload /home/user/bucket/vector_selection_review.json
```

The three source-decision arguments are atomic. The resolver emits
`vector_source_decision.v1` only when exactly one direct uploaded file resolves
to one unambiguous, full-length, non-partial, explicitly circular record. It
rechecks the uploaded file SHA-256, raw sequence SHA-256, canonical circular
SHA-256, persisted `resolved_vector.v1` file SHA-256, and semantic payload
SHA-256. A workspace artifact, catalog record, accession, provider result,
unknown/linear topology, selected-candidate replay, or multiple uploaded files
cannot be relabeled as this route. FASTA therefore also requires an independent
`--topology circular` assertion; GenBank and SnapGene may carry it in-record.
The declared label and parsed record name may differ for a private vector: the
explicit uploaded bytes are the identity basis, and the decision records that
label relationship without claiming string equality.

Use `--catalog` for a configured `vector_sequence_catalog.v1`. Use
`--provider-response` for saved ENA/NCBI-compatible JSON records. If the user
provides an exact INSDC accession, pass `--accession`; the resolver first checks
the local and saved evidence and then performs one bounded exact-record ENA
fetch unless `--no-network` is set.

The resolver also loads the bundled E. coli expression-vector
`vector_recommendation_catalog.v1` unless
`--disable-official-provider-catalog` is passed. An exact catalog name or alias
may trigger two bounded requests to the official SnapGene resource: one detail
page and one `.dna` file. Both stay on `https://www.snapgene.com`, reject
redirects, and validate the frozen provider name, author, filename, byte length,
topology, raw-file SHA-256, parsed sequence SHA-256, and canonical circular
SHA-256. Any drift is a structured provider failure; it never becomes guessed
bases. Use `--official-provider-catalog` to supply another reviewed catalog.
When the upstream recommender selected a record, also pass its
`--provider-catalog-record-id`, `--expected-provider-catalog-sha256`,
`--expected-file-sha256`, both expected sequence hashes, and
`--expected-junction-profile-id`. A handoff mismatch fails closed before
network retrieval or local-file selection. If the pinned provider later fails,
an alternative source is eligible only when its length, topology,
raw-orientation sequence hash or canonical circular hash proves it is the same
molecule.

For one direct uploaded `--vector-file`, pass the server-verified artifact hash
as `--expected-file-sha256` together with no provider identity pins. In that
route the hash binds the uploaded bytes and is not interpreted as a partial
provider handoff. A mismatch fails closed, and the resolver must not fall back
to catalogs, name search, or network providers.

When only `--requested-vector` is available, the resolver searches the official
EMBL-EBI Search index for INSDC/EMBL sequence metadata with a bounded description
query, then fetches each returned accession through the same exact EMBL-record path used by
`--accession`. Metadata never supplies bases. Approximate, derivative, or
multiple name hits remain `vector_selection` candidates even when only one was
returned. Automatic resolution is permitted only when the bounded result was
not truncated, its authoritative `hitCount` is exactly one, the search title
and fetched EMBL `DE` title both normalize exactly to the requested name, and
the fetched record is complete, non-partial, and explicitly circular.
Use `--disable-name-search` to keep exact-accession networking available while
disabling this discovery step; `--no-network` also disables the official
SnapGene provider and all ENA requests.

If more than one distinct full record remains, call the human review using the
generated `vector_selection_review.v1` payload. Rerun with the same source
artifacts and `--selected-candidate-id`; never copy a sequence from the review
card into a new file. A unique exact catalog alias may resolve automatically,
but approximate names, derivatives, and conflicting sequences require review.
Circular records that differ only by origin rotation or reverse-complement
orientation are one exact molecule and are deduplicated by a canonical circular
SHA-256 while every original raw-sequence hash remains in the evidence trail.

Provider timeout is not a biological no-match. The resolver continues through
all supplied local evidence, records the failed provider attempt, and emits an
actionable `sources_unavailable` state only if nothing exact remains. Do not
convert that state into a forced upload when another assigned source or catalog
can still be recovered.

The resolver may transfer the decision to the user only when its output contains
a complete `vector_source_exhaustion.v1` receipt. That receipt must bind an exact
identity basis, list every configured adapter, prove that all were attempted to
their bounded terminal outcome, report no suppressed source or configuration
error, and show zero eligible candidates. The first user action remains “Retry
trusted vector sources”; exact name/accession and upload follow as fallback
actions. Missing, partial, caller-suppressed, or hand-authored exhaustion claims
remain Agent-owned and must not trigger an upload card.

Name discovery is deliberately small: the requested name is limited to 200
characters, metadata is capped at 25 records plus one truncation probe and
ranked by target-independent complete-vector evidence, the metadata body is
capped at 1 MiB, and every name-search request is capped at 10 seconds. At most
five full records are fetched, each through the HTTPS-only
`www.ebi.ac.uk` EMBL endpoint with the existing 16 MiB record cap. Provider
attempts distinguish metadata discovery from each exact-record fetch.

FASTA contains no topology field. Supply `--topology circular` or `linear` when
that fact is independently known; otherwise the resolved record preserves
`topology=unknown` for downstream confirmation. GenBank/EMBL topology is parsed
from the record. SnapGene `.dna` files are parsed by Biopython's installed
SnapGene adapter; a missing adapter or malformed binary file produces a
structured source error and is never reinterpreted as text.

See [references/contracts.md](references/contracts.md) when creating a catalog,
provider adapter, or consumer for `resolved_vector.v1`.

## Parameter Reference

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `--requested-vector` | No | empty | Exact display name or configured exact alias; never a source of bases. |
| `--accession` | No | empty | Exact INSDC accession for a bounded record fetch. |
| `--vector-file` | No, repeatable | none | Explicit full-length FASTA, GenBank, or SnapGene record. |
| `--workspace-artifact` | No, repeatable | none | Explicit prior vector artifact or manifest; no workspace globbing. |
| `--provider-response` | No, repeatable | none | Saved sequence-bearing provider JSON. |
| `--catalog` | No, repeatable | none | Configured `vector_sequence_catalog.v1`. |
| `--official-provider-catalog` | No, repeatable | bundled E. coli catalog | Exact, hash-pinned provider bindings from `vector_recommendation_catalog.v1`. |
| `--disable-official-provider-catalog` | No | false | Disable the bundled official-provider catalog. |
| `--provider-catalog-record-id` | Conditional | empty | Exact record ID emitted by `vector-recommendation`. |
| `--expected-provider-catalog-sha256` | Conditional | empty | Frozen recommendation catalog artifact hash. |
| `--expected-file-sha256` | Conditional | empty | Server-verified hash for one direct uploaded `--vector-file`; otherwise the frozen official-provider `.dna` hash. |
| `--expected-sequence-sha256` | Conditional | empty | Frozen raw-orientation sequence hash from the recommendation handoff. |
| `--expected-canonical-circular-sha256` | Conditional | empty | Frozen canonical circular molecule hash from the recommendation handoff. |
| `--expected-junction-profile-id` | Conditional | empty | Frozen downstream junction-profile lookup ID. |
| `--selected-candidate-id` | Conditional | empty | Stable ID selected from a prior candidate review. |
| `--topology` | No | `unknown` | Independent topology assertion for sources such as FASTA. |
| `--no-network` | No | false | Disable official SnapGene and all ENA provider requests. |
| `--disable-name-search` | No | false | Disable requested-name discovery while retaining exact-accession fetches. |
| `--request-timeout-seconds` | No | `12` | Provider timeout, clamped to 1–30 seconds. |
| `--output` | Yes | — | `resolved_vector.v1` output path. |
| `--output-fasta` | Yes | — | Normalized selected-vector FASTA path. |
| `--output-candidates` | Yes | — | `vector_candidates.v1` output path. |
| `--output-review-payload` | Yes | — | `vector_selection_review.v1` output path. |
| `--expression-host` | Conditional | empty | Confirmed host for the explicit-upload source decision; requires the other two source-decision arguments. |
| `--use-case` | Conditional | empty | Confirmed construct use for the explicit-upload source decision; requires the other two source-decision arguments. |
| `--output-source-decision` | Conditional | empty | Write `vector_source_decision.v1` for one direct full-length circular `--vector-file`. |

Biopython supplies the binary SnapGene adapter in the sandbox image. SnapGene
feature summaries always expose `start`, `end`, and `strand`; coordinates are
zero-based and end-exclusive, and unavailable values are `null`. The original
display `location` is retained. The
resolver itself handles FASTA, GenBank, and EMBL text without target-specific
dependencies. A missing parser must produce a structured error; it must never
silently reinterpret a file.

## Output Format

Stdout contains a compact summary and artifact references; full vector bases are
written only to the JSON/FASTA artifacts. Each registered JSON artifact also
has `payload_sha256`, a canonical semantic digest independent of whitespace and
transient artifact-registration fields:

```json
{
  "status": "success",
  "summary": "Resolved one exact circular vector record (5369 bp).",
  "resolution_state": "resolved",
  "selected_record": {
    "candidate_id": "vector-sha256-...",
    "name": "exact record name",
    "accession": "optional accession",
    "length_bp": 5369,
    "topology": "circular",
    "sequence_sha256": "sha256:..."
  },
  "output_files": {
    "resolved_vector": "/home/user/bucket/target_resolved_vector.json",
    "reference_fasta": "/home/user/bucket/target_resolved_vector.fasta",
    "candidates": "/home/user/bucket/target_vector_candidates.json",
    "review_payload": "/home/user/bucket/target_vector_selection_review.json"
  },
  "output_artifacts": [
    {
      "role": "resolved_vector",
      "path": "/home/user/bucket/target_resolved_vector.json",
      "sha256": "sha256:...",
      "payload_sha256": "sha256:...",
      "schema_version": "resolved_vector.v1"
    }
  ]
}
```

For a successful explicit-upload route, stdout additionally registers a
`vector_source_decision` artifact and exposes its path at
`output_files.source_decision`. The compact `source_decision` summary repeats
the route status, host/use query, and exact `resolved_vector_binding`; it never
contains vector bases. See [references/contracts.md](references/contracts.md)
for the full decision contract.

## Relationship to Other Skills

- Upstream sequence sources are files, saved provider responses, catalogs, or
  bounded ENA discovery followed by exact-record retrieval; gene-identity search
  is not required.
- `insert-frame-validation` independently validates insert orientation and frame.
- `vector-assembly-design` consumes the successful `resolved_vector.v1`, derives
  the junction and homology arms, and emits the complete PCA target.
- Planner and worker code only orchestrate these capabilities; they must not
  embed vector sequences, vector-name mappings, or cloning-site defaults.

## Expert Review

Do not request review when one exact source is uniquely and reproducibly
resolved. When multiple non-equivalent eligible records remain, call
`request_expert_review(review_type="vector_selection")` with the generated
payload unchanged, then rerun the resolver using `--selected-candidate-id`.
Any name-discovered hit without the resolver's
`unique_exact_complete_circular_record` proof requires that same review,
including a single approximate, derivative, unknown-topology, or linear result.
Records explicitly described as partial sequences, sequence fragments,
polylinkers, oligonucleotides, or cloning-site subrecords are visible as
excluded evidence and cannot be selected as the vector backbone.
An unavailable provider is a recoverable source condition, not a candidate
rejection and not automatic justification for forcing an upload.
