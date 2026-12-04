---
name: multi-source-sequence-search
description: Resolve a gene-assembly target into a reviewable identity from structured UniProt/ENA evidence or a hash-bound uploaded DNA/protein inventory. Preserve uploaded protein as protein. Stop after sequence selection; do not continue into host choice, optimization, primer design, ordering, or device execution.
---

# Multi-Source Sequence Search

Produce one traceable `sequence_identity.v3` candidate and its review payload.
The user's target remains immutable. Search terms, provider aliases, accessions,
and CDS translations are evidence with separate provenance; none may silently
replace the requested target.

## Uploaded-input route

When the runtime binds `sequence_source_route=uploaded_inventory`, use the
verified `input_inventory_path` and `input_inventory_sha256`. The phase manifest
declares a direct resolver route: do not run public searches or pass their output
paths as substitutes for the user's uploaded bytes. The resolver's existing
`legacy` mode is the direct identity-confirmation protocol, not permission to
skip review. Submit its exact `next_review` unchanged and preserve the separate
hash-bound approval receipt. A protein upload must remain protein; any later
DNA design requires the independently reviewed protein-to-DNA derivation.

The uploaded-input-inspection Skill owns contextual semantic assignments. An
unclassified file, a header accession, or a bare `uploaded_inventory` flag is not
inventory authority and must not select this route.

## Public-source workflow

1. Read the provider instructions explicitly with
   `read_skill_file(skill_name="uniprot-search", file_name="SKILL.md")` and
   `read_skill_file(skill_name="ena-nucleotide-search", file_name="SKILL.md")`
   before invoking their scripts. The assigned orchestration Skill does not own
   those provider scripts. Use the exact `sandbox_path` values declared in this
   Skill's execution contract; never infer a directory such as `ena-search` or
   `multi-source-sequence-search/scripts` from prose or a script filename.
2. Run `search_uniprot.py` once with the Todo's exact `requested_target` as
   `--query` and include `--reviewed`. The script records that raw value and
   emits `target_intent.v1`; its bounded lexical decomposition may separate an
   explicit organism phrase, wild-type/full-length qualifier, or gene-like
   token. It does not resolve semantic aliases or engineered variants.
3. Prefer a unique result with provider evidence such as `exact_gene_name`,
   `exact_protein_name`, or `exact_provider_alias`. If several biologically
   plausible protein references remain, present them for selection. Do not use
   list order alone as identity evidence.
4. For one explicit or uniquely supported UniProt entry with EMBL cross-
   references, run `resolve_uniprot_ena_crossrefs.py`. It attempts a bounded
   number of exact ENA accessions and retains only annotated CDS features whose
   translation exactly equals the UniProt canonical protein. Never choose the
   first EMBL cross-reference without this check.
5. If no reviewed protein reference or cross-reference match exists, use
   `search_ena_nucleotide.py` with immutable `requested_target_raw` provenance.
   The Planner keeps the lexical biological identity in `requested_target` and
   stores an explicitly labelled public accession separately in
   `requested_sequence_accessions`; the ENA script reconstructs that typed
   intent and automatically enters exact accession mode when exactly one such
   accession is present in the raw request. Fetch exact ranked
   accessions and require a reproducible CDS feature. Preserve the ranked
   metadata artifact separately from the fetched sequence artifact. An empty
   provider result is not permission to remove an engineered qualifier or
   substitute a related family member.
   If the immutable request already declares an exact public accession, a
   Planner display echo such as `mCherry (AY678264.1)` is not a new target.
   Recover the typed accession and fetch that record directly; do not ask the
   user to repeat a source already present in the request.
6. Pass every source artifact actually used to
   `resolve_multisource_identity.py`. The resolver performs relevance,
   vector/fragment/partial, CDS-integrity, translation, provenance, and source-
   selection gates. Do not hand-author its identity, FASTA, candidates, or
   review payload. The initial route must use
   `--resolution-mode discovery_candidates`; even one eligible result or one
   exact accession remains a candidate-set decision and cannot directly create
   `sequence_identity.v3`.
7. Submit the resolver's initial candidate review unchanged as a
   `sequence_selection` review. Its `candidate_set_selection` interaction is a
   global one-or-more selection; `requested_target` groups rows but does not
   limit one row per group. Fan out one exact-accession resolver route per
   selected row using `--resolution-mode selected_identity` together with that
   receipt-bound row's exact `--selected-accession` and
   `--selected-candidate-id`, then submit each route's `next_review.data`
   unchanged to the worker. When a selected-identity V3 card exactly matches
   that persisted candidate-set receipt, the worker materializes it as a
   receipt-linked derived approval without opening a duplicate user card; its
   immutable approval receipt records the candidate-set linkage. An ordinary
   V3 card without that exact receipt binding still uses the canonical
   `final_identity_approval` interaction. Stop only after every selected row
   has its own independently bound identity outcome.

## Cross-Reference Bridge

```bash
python /home/user/skills/uniprot-search/scripts/resolve_uniprot_ena_crossrefs.py --uniprot-results /home/user/bucket/{gene}_uniprot_results.json --requested-target "{requested_target}" --uniprot-accession ACCESSION --max-accessions 8 --output-manifest /home/user/bucket/{gene}_crossref_manifest.json --output-ena-results /home/user/bucket/{gene}_crossref_ena_results.json
# Add --scan-all-accessions only when the review must retain every exact source alternative.
```

Use `--uniprot-accession` only for a unique provider-supported result or one
explicitly selected row. This is a discovery choice, not final authorization
of DNA bytes. Multiple selected rows require independent commands and identities;
they must never be collapsed by target or sequence equivalence.

Bridge outcomes:

- `matched`: pass the ENA companion artifact to the canonical resolver.
- `no_match`: continue with the assigned nucleotide search; do not invent a
  CDS from protein bytes.
- `sources_unavailable`: use an assigned fallback or report the provider
  outage. Do not mislabel it as a biological no-match or require user FASTA.
- `invalid_input`: correct the command or selection locally.

## Resolver Boundary

Invoke the resolver with the immutable target and explicit output paths:

```bash
python /home/user/skills/uniprot-search/scripts/resolve_multisource_identity.py --requested-target "{requested_target}" --resolution-mode discovery_candidates --gene-slug "{gene}" --uniprot-results /home/user/bucket/{gene}_uniprot_results.json --output-identity /home/user/bucket/{gene}_sequence_identity.json --output-candidates /home/user/bucket/{gene}_sequence_candidates.json --output-review-payload /home/user/bucket/{gene}_sequence_review_payload.json --output-fasta /home/user/bucket/{gene}_reference.fasta
```

The execution contract binds source arguments from successful canonical
producer calls in the current Todo. It adds the exact
`resolve_uniprot_ena_crossrefs.py --output-ena-results` path as
`--ena-nucleotide-results`; it adds a free-text
`search_ena_nucleotide.py --output` path without `--accession` as
`--ena-metadata-results`; and it repeats `--ena-nucleotide-results` for every
accession-mode `search_ena_nucleotide.py --output` path. Do not guess, copy, or
replace those dynamic paths in the resolver command.

For a bare target such as `GFP`, omit `--requested-variant`. Never copy the
target into that field. Include `--requested-variant` only when the active Todo
contains a distinct, explicit non-empty variant and the active execution
contract authorizes it.

Omit only source arguments for sources that were not run. Never use a generic
`--output`, omit `--requested-target`, or populate `--selected-accession` /
`--selected-candidate-id` before a trusted selection response.

For a free-text ENA fallback, the runtime preserves the metadata producer path
as `--ena-metadata-results`. If the resolver emits Agent-owned
`ranked_candidates_remaining`, fetch the
listed next accession into a new accession-specific JSON path. Then rerun the
resolver; the runtime repeats `--ena-nucleotide-results` for every successful
accession-mode producer artifact. Do not overwrite earlier fetch evidence. The
resolver deduplicates
repeated paths/candidates, fails closed on conflicting bytes for one candidate,
and refuses to merge an artifact explicitly bound to a different immutable
target. This bounded recovery never relaxes the resolver's relevance gates;
after three attempts or ranking exhaustion, the unresolved sequence returns to
the user as an exact accession/FASTA request.

## Decision Rules

- A natural target can use exact cross-source translation evidence.
- A bare family or ortholog name remains a selection problem when candidates
  differ biologically.
- A compact requested identifier may match an exact standalone parenthetical or
  bracketed alias in a biological name field. Mere containment inside a longer
  identifier, or an alias coupled to a fusion/chimera suffix, is not identity
  evidence.
- An engineered variant requires a direct sequence-bearing record or a
  separately versioned mutation-derivation artifact. A parent protein is only
  reference evidence.
- A vector, plasmid, partial CDS, fragment, pseudo-feature, translation
  mismatch, or unsupported whole record cannot enter downstream design.
- `sources_unavailable`, `partial_evidence`, and `no_match` are distinct
  outcomes. Only a valid empty search is a `no_match`.
- A broad-search `no_match` is not a user-input boundary when an immutable
  source constraint or an assigned bounded recovery remains. Complete that
  evidence-preserving route first. Open `input_required` only after the
  resolver records source exhaustion and no Agent-owned recovery remains.
