---
name: uniprot-search
description: "Search UniProt REST API for protein sequences by name, organism, or gene. Use for a standalone protein/name lookup as one executable Skill; its execution contract owns bounded sequence-bearing recovery. In a gene-assembly workflow, UniProt is reviewed protein/reference evidence rather than a DNA/CDS source, and the workflow contract owns any multi-source nucleotide resolution. Provides CLI script search_uniprot.py with JSON output."
metadata:
  workflow_role: node:sequence-search
  modes: [search, search_only, identity_evidence]
  entry_conditions:
    - standalone lookup is read-only and ends after search/export
    - assembly workflows must bind an explicit workflow phase
---

# UniProt Search Skill

Search UniProt REST API for protein sequences matching given criteria.

## Interaction Contract

When the multi-source resolver assigns an exact sequence source to the user,
preserve its `input_contract_id` and complete `input_contract` path/SHA-256
binding. The runtime renders the accession, upload, paste, and clarification
controls from `contracts/sequence_source_input.v1.json`; do not reconstruct
those controls or derive them from resolver error text.
Each action's `resume_kind`, `input_kind`, typed parameters, and upload policy
are authoritative. Clients must not infer an input mode from an action ID or
label.

## Identity and Variant Rules

UniProt search results are candidates, not final biological facts. The executor must separate:

- `requested_target`: what the user asked for.
- `requested_variant`: the user-confirmed variant, or `unspecified`.
- `raw_database_hit`: the entry returned by UniProt.
- `resolved_sequence`: the exact sequence that will be sent downstream.
- `resolved_sequence_type`: `raw_database_hit`, `derived_variant`, `user_provided_sequence`, or `unresolved`.
- `provenance`: source accession/name/organism plus evidence used to accept or derive the sequence.

Do not claim a returned accession is the requested engineered variant unless the entry itself provides exact evidence in name, accession, features, comments, or sequence metadata. `sequence_identity.v3` has no mutation-derivation edge, so this resolver must preserve the accession's original bytes and return `requires_review` when an engineered variant would require mutations. A separately versioned deterministic derivation artifact/contract is required before that variant can be selected.

For a broad or ambiguous target, preserve the user's wording and present only
source-backed candidates produced by the canonical resolver. Do not expand the
request into a fixed variant menu. If a confirmed engineered target resolves only to
a parent/reference entry, keep that entry as reference evidence; do not mutate its
sequence while retaining the parent accession, because the source bytes and selected
hash would disagree.

The sequence selection review should show requested target, raw database hit, resolved sequence type, mutations applied, and any identity warnings. Sequence search does not need optimization trend charts.

## When to Use

- User asks to find/search protein or amino-acid sequences
- Gene assembly needs reviewed protein/reference evidence, especially for engineered variants
- Need to look up protein accession IDs, sequences, or functional information

For gene assembly, UniProt is evidence for protein identity. It is not a
nucleotide template database. If the downstream workflow needs DNA/CDS evidence
and UniProt returns no direct requested variant, continue through the assigned
multi-source nucleotide Skill and its bounded exact-source recovery. Do not ask
the user to repeat an accession or paste FASTA merely because UniProt has no
protein hit. User input is appropriate only after assigned public sources and
resolver recovery are exhausted, or when a genuinely private source is needed.

## Script Usage

```bash
python /home/user/skills/uniprot-search/scripts/search_uniprot.py \
  --query "{requested_target}" \
  --organism "{requested_organism}" \
  --gene "" \
  --reviewed \
  --limit 20 \
  --output /home/user/bucket/{gene}_uniprot_results.json
```

### Arguments

| Argument     | Required | Description                                                               |
| ------------ | -------- | ------------------------------------------------------------------------- |
| `--query`    | Yes      | Requested protein name, gene symbol, or accession                          |
| `--organism` | No       | User-supplied organism name filter                                          |
| `--gene`     | No       | Gene name filter                                                          |
| `--reviewed` | No       | Only return reviewed (Swiss-Prot) entries. Recommended for quality.       |
| `--limit`    | No       | Max results to return (default: 20)                                       |
| `--output`   | No       | Output JSON file for full results (recommended to keep stdout <2KB)       |
| `--exact`    | No       | Filter to exact accession, entry name, gene name, or protein name matches |

`search_uniprot.py` preserves `--query` as `requested_target_raw` and emits a
provider-neutral `target_intent.v1`. It performs only bounded lexical
decomposition: an explicit `from organism` clause, a leading common organism,
wild-type/full-length qualifiers, and gene-like tokens. It may search the same
identity term in `protein_name` and `gene_exact`, and records every derived
field and discovery term. It does not resolve semantic aliases, remove an
engineered prefix, choose an accession, or replace the requested target with a
presumed parent protein. Explicit `--gene` and `--organism` values remain
additional user-supplied constraints.

For an assembly/identity Todo, the first `--query` must be the confirmed
`requested_target` verbatim and must include `--reviewed` for reference
evidence. Inspect `search_intent` and each result's `match_evidence`. Prefer a
unique exact gene/name/provider-alias result; multiple biologically plausible
references remain a selection boundary. A zero-result search after the
script's bounded plan is a valid, traceable empty result: continue with the
assigned nucleotide source. Do not launch an ad-hoc all-fields query or
silently substitute a parent/semantic alias.

## Exact UniProt-to-ENA Cross-Reference Bridge

For gene assembly, follow a uniquely supported or explicitly selected reviewed
UniProt entry to nucleotide evidence with the canonical bridge. Do not select
the first EMBL cross-reference by list order:

```bash
python /home/user/skills/uniprot-search/scripts/resolve_uniprot_ena_crossrefs.py --uniprot-results /home/user/bucket/{gene}_uniprot_results.json --requested-target "{requested_target}" --uniprot-accession ACCESSION --max-accessions 8 --output-manifest /home/user/bucket/{gene}_crossref_manifest.json --output-ena-results /home/user/bucket/{gene}_crossref_ena_results.json
# Add --scan-all-accessions only when the review must retain every exact source alternative.
```

The bridge fetches bounded exact ENA accessions, evaluates every annotated CDS
feature, and retains only exact translations of the canonical UniProt protein.
Its ENA companion artifact can be passed directly to
`resolve_multisource_identity.py`. Treat `matched`, `no_match`,
`sources_unavailable`, and `invalid_input` as distinct outcomes. A provider
outage is not a biological no-match and must not be converted into a user FASTA
requirement.

For quoted identifiers or accession-like terms where fuzzy matches would be
misleading, add `--exact`. If exact search returns zero results, report the empty
result and suggest revising the term or uploading a sequence; do not substitute a
similar unrelated protein.

### Output Format (JSON stdout — compact summary)

When `--output` is specified, stdout contains a compact summary (<2KB) and full results are written to the output file:

```json
{
  "status": "success",
  "summary": "Found 3 proteins for the requested target",
  "output_files": {
    "main": "/path/to/results.json",
    "fasta": "/path/to/{gene}_uniprot_sequences.fasta"
  },
  "metrics": { "query": "{requested_target}", "total_found": 3 },
  "results_brief": [
    {
      "accession": "ACCESSION_1",
      "protein_name": "Candidate protein name",
      "organism": "Source organism",
      "gene_names": ["TARGET_GENE"],
      "length": 300,
      "identity_role": "candidate_reference"
    }
  ],
  "error": null
}
```

When `--output` is provided and results contain sequences, the script also
writes a sibling FASTA candidate file by default, for example
`{gene}_uniprot_sequences.fasta`, and reports it in `output_files.fasta`.
For search-only sequence requests, surface both the JSON and FASTA files in the
final answer / Files panel. When `--output` is omitted,
full results (including sequences) are included in stdout for backward compatibility.

## Validation (Post-Execution)

After running `search_uniprot.py`, execute the validation script to verify result quality:

```bash
python /home/user/skills/uniprot-search/scripts/validate_search.py \
  --input /path/to/search_results.json \
  --organism "Escherichia coli" \
  --output /path/to/search_validation.json
```

**Validation checks** (7 items): non_empty_results, sequence_length_range, gc_content_range, orf_completeness, organism_match, swissprot_preferred, cds_available.

## Identity Resolution (Required)

After search and validation, `run_code` may be used only for read-only inspection
of the JSON that the script already generated. Do **not** use `run_code` to
invent identity metadata, hard-code an accession, or derive a variant sequence.
`resolve_multisource_identity.py` is the only resolver allowed to produce an
identity for approval/downstream use, including a UniProt-only search. Run it
with only `--uniprot-results` when no nucleotide source is available:

Invoke the resolver directly through its canonical absolute path with
`python`/`python3`; do not wrap, copy, rename, import, or shell-expand it. Its
`--requested-target` must exactly match the immutable value in the active Todo.
For a bare target, omit `--requested-variant`; never copy the target into that
field. Include it only when the Todo contains a distinct, explicit non-empty
variant and the active execution contract authorizes it. Never repurpose those
fields as an accession selector. The exact `--selected-accession` and
`--selected-candidate-id` option names are allowed only after the worker has
recorded the user's choice of an eligible, sequence-hash-bearing review row;
abbreviations and model-invented selections fail closed.

```bash
python /home/user/skills/uniprot-search/scripts/resolve_multisource_identity.py --requested-target "{requested_target}" --gene-slug "{gene}" --uniprot-results /home/user/bucket/{gene}_uniprot_results.json --output-fasta /home/user/bucket/{gene}_reference.fasta --output-identity /home/user/bucket/{gene}_sequence_identity.json --output-candidates /home/user/bucket/{gene}_sequence_candidates.json --output-review-payload /home/user/bucket/{gene}_sequence_review_payload.json
```

The canonical resolver writes:

- `{gene}_reference.fasta`
- `{gene}_sequence_identity.json`
- `{gene}_sequence_candidates.json`
- `{gene}_sequence_review_payload.json`

`resolve_identity.py` is deprecated and compatibility-only. It may expose old
candidate/review information, but it never emits approval-ready identity or
FASTA artifacts. Do not use its output to enter review approval or downstream
design.

For gene assembly/synthesis/expression tasks where the Todo also includes
`ncbi-gene-search` or `ncbi-nucleotide-search`, use the multi-source resolver
after all searches finish:

Write the command on **one line**. Do not use `\` line continuations because multiline commands can be corrupted in tool arguments.
Pass result-file arguments only for the data sources actually searched, using any valid combination of UniProt, ENA, and NCBI. In deployments where NCBI is disabled, pass only UniProt and ENA:

```bash
python /home/user/skills/uniprot-search/scripts/resolve_multisource_identity.py --requested-target "{requested_target}" --gene-slug "{gene}" --uniprot-results /home/user/bucket/{gene}_uniprot_results.json --ena-nucleotide-results /home/user/bucket/{gene}_ena_nucleotide_results.json --output-fasta /home/user/bucket/{gene}_reference.fasta --output-identity /home/user/bucket/{gene}_sequence_identity.json --output-candidates /home/user/bucket/{gene}_sequence_candidates.json --output-review-payload /home/user/bucket/{gene}_sequence_review_payload.json
```

When NCBI is available, append `--ncbi-gene-results /home/user/bucket/{gene}_ncbi_gene_results.json --ncbi-nucleotide-results /home/user/bucket/{gene}_ncbi_nucleotide_results.json`.
Alternatively, combine `--output-dir /home/user/bucket` with `--gene-slug` to derive the four output paths automatically.

`resolve_multisource_identity.py` writes:

- `{gene}_sequence_identity.json`
- `{gene}_sequence_candidates.json`
- `{gene}_sequence_review_payload.json`
- `{gene}_reference.fasta` when a sequence-bearing candidate is available

For free-text ENA discovery, pass the ranked metadata artifact through
`--ena-metadata-results` as well as the fetched sequence artifact through
`--ena-nucleotide-results`. The fetched-results option is repeatable: write each
bounded recovery fetch to a distinct JSON path and pass every path by repeating
`--ena-nucleotide-results`. The resolver merges attempted accessions across
those artifacts, deduplicates repeated paths/candidate rows, fails closed on
conflicting bytes for one candidate ID, and excludes any artifact explicitly
bound to a different `requested_target_raw`. A legacy programmatic caller may
still pass one string path. If the resolver returns `status=requires_input`,
`decision_owner=agent`, and `missing_fields=["accession"]`, this is an Agent
recovery boundary, not a human sequence-selection boundary. It covers both a
missing verifiable CDS feature and deterministic rejection of the fetched
candidate while target-bound ranked candidates remain. Follow
`recovery.next_candidate`, fetch that exact accession into a new artifact, and
rerun the resolver with every prior fetched artifact. Stop after three ranked
records; only then request an exact CDS accession or FASTA through an
`input_required` review. Never call `sequence_selection` with an all-excluded
candidate set, and never pass `--selected-accession` for an Agent-chosen
recovery row.

The identity artifact uses `schema_version=sequence_identity.v3` and records the
selected sequence's normalized `kind`, `role`, `length`, and `sha256`, plus the
adjacent source record role. A versioned nucleotide identifier is split into
stable `source.accession` and exact `source.accession_version`; unversioned
sources leave the version null. The V3 artifact is strict; do not add legacy
top-level aliases or model-written convenience fields.

NCBI/ENA search records declare `record_role=whole_record` and carry database
CDS feature annotations. Even when the title says "complete cds", the resolver
emits a CDS only after the feature location deterministically reproduces it and
records an `extract_feature` derivation with parent length/hash, location and
strand. A legacy `cds_candidate` label without this evidence returns
`status=requires_review`; do not bypass it by hand-writing identity JSON.
UniProt remains an optional protein reference and `protein_length * 3` is never
the nucleotide identity.
If only protein evidence is available, the strict identity uses
`selected_sequence.kind=protein`, `selected_sequence.role=protein`,
`source.record_role=protein`, and `requires_sequence_confirmation=true`.

The resolver does not choose a merely highest-scoring hit. It may prepare a
pending identity only when an accession/candidate was selected exactly, or
there is exactly one eligible sequence-bearing source record. Multiple eligible
source records always return `requires_review`, even when their normalized
sequence hashes are identical: equal bytes establish sequence equivalence, but
do not authorize the system to choose accession, provenance, organism context,
or feature identity for the user. Re-run with
`--selected-accession ACCESSION.VERSION` or, for multiple features on one
accession, `--selected-candidate-id CANDIDATE_ID` after the user chooses.
The eligible pool also has a deterministic target-name gate: a normal requested
name/variant must match a biological name, gene, product, description, or alias
field. A sole hit is never accepted merely because it is the only hit, and an
organism string does not count as target evidence. An exact accession/candidate
selection bypasses only this name gate; feature, vector, partial, and derivation
safety checks still apply.

**Flow:**

1. Run search → validate → resolve identity/provenance with `resolve_multisource_identity.py` (also for UniProt-only evidence) → proceed to `request_expert_review` for sequence selection/confirmation before codon optimization
2. Run search → validate → warn/fail/error → inspect the recorded target intent, provider status, or validation issue and retry only a bounded evidence-preserving path while `dbtl_iteration_policy.remaining_iterations > 0`
3. Request expert review after pass, missing required input, no reasonable fix path, or iteration budget exhaustion. A single high-confidence candidate still needs confirmation before downstream design.
4. If requested variant and raw database hit differ, ask for a versioned deterministic derivation artifact or a different direct source; do not mutate and silently optimize the parent/reference.

## Expert Review

After search + validation passes, call `request_expert_review` to let the expert confirm or select sequences. This review is a sequence choice card, not an optimization metric trend chart. If validation is warn/fail and iteration budget remains, iterate first instead of asking for review:

Use only the resolver's complete `next_review` object for the final hash-bound
identity confirmation. Its visible copy and exact actions are owned by
`contracts/sequence_identity_review.v1.json`; the resolver emits the contract
ID plus exact path/SHA-256 binding. Candidate selection before a pending V3
identity remains a structured table selection and has no generic approval
button.

When a pending V3 identity exists, `data.sequence_identity` is mandatory and is
generated by the resolver. It contains exactly `schema_version`,
`artifact_path`, `artifact_sha256`, `selected_sequence_sha256`,
`source_accession`, and `requested_target`. Keep this binding and
`data.artifacts.identity` unchanged. Missing, extra, conflicting, or manually
reconstructed identity fields fail closed in the worker.

After a selected-candidate resolver run succeeds, its stdout contains
`next_review`. Pass every field of that object to `request_expert_review`
**unchanged**, including its options and review-contract declaration.
Do not make a smaller summary object, rename it to `pending_identity_artifact`,
nest candidates under `sequence_card`, or truncate/reconstruct fields with
`run_code`. The worker deliberately rejects such model-authored substitutes
before opening an approval card.

For large candidate sets, the runtime may compact the executor-visible
`next_review.data` to a one-field opaque object containing
`trusted_sequence_review_sha256`. Pass that object unchanged too. The worker
resolves it from the canonical resolver checkpoint and restores the complete
review data before the user sees the card; never expand or guess its contents.

If the first resume value lists chosen accessions/candidate IDs, fan out one
independent resolver invocation per selected row. Re-run each route with exactly
one `--selected-accession` or `--selected-candidate-id`; never pass several
selected rows into one resolver invocation and never merge rows merely because
they share `requested_target`. Do not hand-write FASTA or identity JSON. Then
submit each new resolver review payload unchanged to the worker. A
selected-identity card that exactly binds its persisted candidate-set receipt is
materialized as that receipt-linked decision and does not open a duplicate user
confirmation; the immutable approval receipt records this mode and linkage.
Ordinary V3 cards without that exact receipt binding still require explicit
`final_identity_approval`. On approval, trusted worker code creates
`{gene}_sequence_identity_approved.json` and
`{gene}_sequence_identity_approval_receipt.json`; the pending identity remains
unchanged. Only the approved identity plus receipt may enter downstream design.

The initial ambiguous candidate boundary is a **set-valued selection**. Its
payload uses `selection_mode=multiple` and the Skill-owned
`candidate_set_selection` interaction, with global cardinality from one through
the number of eligible rows. `requested_target` groups rows for display and
provenance only: the user may select multiple accessions from the same group.
After fan-out, every resolver invocation is single-identity and exact-one; one
selected row produces at most one `sequence_identity.v3` and must not consume
any sibling row.

### User-facing review discipline (MANDATORY)

The sequence_selection card is what a non-technical user reads and selects from. Follow these rules so the card shows data, not machinery:

1. **Always populate `data.candidates` as a structured array.** Each row: `accession`, `protein_name`, `organism`, `source_database`, `sequence_type` (and `sequence_length`/`function` if known). This is what the selection UI renders as a pick-list. NEVER leave `candidates` empty and describe the hits only in prose — if you do, the user cannot see or select them.
2. **Degrade silently on infrastructure failures.** If NCBI (or any external DB) is rate-limited, blocked, or unreachable, do not present it as a crisis. Proceed with the available evidence (for example, UniProt-only) and, at most, add one plain note such as `"note": "NCBI is temporarily unavailable; using the UniProt results."`. Never paste raw errors, `exit_code`, `fallback_allowed`, `retryable`, `execution_contract`, `runtime guard`, "rate-limit/abuse page", or stack traces into `summary`, `reasoning`, or `data`. The user must not see error plumbing.
3. **Do not invent hard candidate-count thresholds.** There is no "must have ≥ N candidates" rule. Present whatever real candidates you found and let the user pick/add. For a family request, returning fewer real reviewed hits than requested is acceptable — disclose the gap and let the user broaden the search or provide evidence. Missing subtypes are a note, not a reason to invent rows.
4. **Full-length only — never pad the count with fragments.** For gene assembly, candidates must be **full-length, CDS-capable proteins**. Exclude records marked `Fragment` or `partial`, and retain the canonical resolver's per-kind length-integrity decision. Each candidate row MUST carry `sequence_length` and `is_fragment`. Never backfill a requested count with fragments.
4b. **Relevance filter — reject family look-alikes.** A broad free-text search can return records that merely share a "-like" domain/keyword or belong to a different enzyme class. Keep only candidates whose biological name, gene, product, description, or provider alias supports the immutable requested target. Prefer reviewed entries, and do not add target-specific accept/reject vocabularies in this skill.
4c. **This filter is now enforced deterministically.** `resolve_multisource_identity.py` hard-drops from the *selection pool* any candidate whose biological name/gene/product/description/alias fields do not support the requested target (organism is excluded), whose name/description contains a standalone "like" token, "Fragment", or "partial" (or a `*_partial` `source_sequence_type`), whose CDS is ambiguous/out-of-frame/contains an internal stop, and any entry shorter than **0.6× the per-kind family median** among name-clean candidates (protein-aa and nucleotide-bp are never mixed). A compact identifier may also match an exact standalone parenthetical/bracketed short name in one of those biological fields; embedded names such as `TP53` inside `TP53TG3`, and bracketed labels coupled to fusion/chimera suffixes, do not match. It also rejects an extended/fusion CDS when its translation strictly contains a shorter complete translation independently supported by at least two stable accessions, with at least 20 extra amino acids and a length ratio of at least 1.2. Exact accessions/candidate IDs bypass only the target-name check, not feature, integrity, vector, partial, or fusion/extension safety gates. Every dropped row remains in the full `sequence_candidates` audit artifact with `eligible: false` + a `disqualification_reason`; pure target-name mismatches are omitted from the user-facing card to avoid irrelevant database noise, while biologically relevant exclusions remain visible. If every fetched candidate is filtered, the resolver returns `requires_input`: Agent-owned while a target-bound ranked recovery remains, otherwise user-owned after the bounded recovery is exhausted or no ranking provenance exists. You still apply biological judgment on top, but you do NOT re-admit script-excluded candidates. A DNA identity may bind a UniProt `protein_reference` only when deterministic CDS translation exactly equals the protein bytes/hash.
5. **Frame the review as a choice, not a triage.** The initial card should read
   like "Found N eligible sources; select one or more records to continue"—not
   "We encountered a problem; decide how to proceed." Every checked row becomes
   an independent workflow identity, including rows with the same target or
   sequence hash. Unchecked rows do not enter downstream design.

When preparing files for downstream tasks, preserve sequence content and the
worker-materialized identity evidence:

- `{gene}_reference.fasta`
- `{gene}_sequence_identity_approved.json`
- `{gene}_sequence_identity_approval_receipt.json`

The pending `{gene}_sequence_identity.json` is review input, not downstream
authorization. Codon optimization, primer design, and ordering use the approved
identity/receipt and must verify their hashes.

## Error Handling

- If no results are found, keep the valid empty result, try the assigned exact cross-reference/nucleotide path, or ask the user to refine an actually ambiguous organism/variant. Do not silently remove an identity-bearing qualifier.
- If UniProt API is down (non-200 status), report the error clearly
- Transient network failures and retryable HTTP responses are handled inside `search_uniprot.py` with delayed retries before any error is returned to the executor.
- If `search_uniprot.py` returns `retryable=false` or `fallback_allowed=false`, stop retrying the same UniProt endpoint. Do not switch to manual `curl`, `wget`, `--no-check-certificate`, or ad-hoc Python requests against `rest.uniprot.org`; those are the same external dependency failure and usually waste the run budget.
- If the error type is `network_tls`, `network_connection`, `network_timeout`, `network_request`, or `http_error`, clearly report that UniProt external access is unavailable from the sandbox and request expert/user review or retry later after the environment is fixed.
