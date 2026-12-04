---
name: ena-nucleotide-search
description: "Search EBI ENA for nucleotide records and EMBL CDS annotations, especially when NCBI is unavailable. Returned bases are the whole accession record; downstream extraction requires a verified feature location."
metadata:
  workflow_role: node:sequence-search
  modes: [search, search_only, identity_evidence]
  entry_conditions:
    - standalone lookup is read-only and ends after search/export
    - assembly workflows must bind an explicit workflow phase
---

# ENA Nucleotide Search Skill

Search EBI ENA for nucleotide records (DNA/mRNA/genomic records) matching a name/organism.
ENA, GenBank (NCBI) and DDBJ are the three INSDC partners sharing one dataset, so
ENA returns the same sequence-bearing evidence as NCBI Nucleotide but from EBI
infrastructure that is **not** subject to NCBI's per-IP abuse block.

## When to Use

- Gene assembly / synthesis / expression needs nucleotide-record evidence
  (UniProt gives protein only; ENA/NCBI identify candidate nucleotide records).
- **`ncbi-nucleotide-search` returned a rate-limit/abuse page (302) or network error** —
  ENA is the drop-in alternative; do not stop at UniProt-only evidence.
- You need a nucleotide accession's real FASTA.

This is a strict **script-first** skill: `read_skill_file` it, then run the script
via `run_command`. Do **not** hand-write nucleotide records or fake accessions with
`run_code`; `run_code` may only read-inspect the JSON/FASTA the script produced.

When a uniquely supported reviewed UniProt entry provides EMBL cross-references,
use `uniprot-search/scripts/resolve_uniprot_ena_crossrefs.py` before a free-text
ENA search. The bridge fetches bounded exact accessions and accepts only CDS
features whose translation exactly equals the canonical protein. Cross-reference
order is never identity evidence.

## Script Usage

Use a two-stage flow. ENA portal results are not relevance-ranked; the script
therefore scans a wider metadata pool and ranks complete target-like CDS/mRNA
records ahead of vectors, fusions, partials and library fragments. First list
that ranked metadata without downloading every record:

The first `--query` must be the current Todo's confirmed `requested_target`
**verbatim**. Do not translate it, expand an abbreviation, remove a variant
qualifier, or substitute a parent name. The script owns bounded metadata
fallback: if ENA Portal fails or returns an empty result, that same command
queries EMBL-EBI's official EBI Search index with the same target text. Inspect
`metadata_backend`, `search_attempts`, and `effective_term`; do not start an
LLM-authored synonym/broader-query loop outside the script.

Each metadata endpoint has at most three attempts, with a 15-second request
deadline and 0.6/1.2-second retry backoff. Only transient transport errors,
HTTP 429, and HTTP 5xx are retried on the identical URL; permanent errors and
valid empty results are not retried. Successful `search_attempts` record the
actual attempt count and `recovered_from_transient_failure`. Keep the normal
`run_command` time budget (schema default 600 seconds); do not use a short
per-tool timeout that cuts off the script's bounded provider recovery.

```bash
python /home/user/skills/ena-nucleotide-search/scripts/search_ena_nucleotide.py \
  --query "{requested_target}" \
  --organism "{source_organism}" \
  --limit 20 \
  --output /home/user/bucket/{gene}_ena_nucleotide_candidates.json
```

The metadata output is already deterministically relevance-ranked. For a
common-name identity search, fetch `records[0].accession` first. Do not choose a
different row because its length merely looks closer to an expected ORF. Only
an accession explicitly supplied or selected by the user overrides this order.
If the fetched result reports `cds_feature_missing`, or the identity resolver
returns agent-owned ranked recovery after excluding that accession, fetch the
next accession in the original `metadata_rank` order. Stop after three ranked
accessions; do not send a whole record without a verifiable CDS feature to the
identity resolver.

In the direct-fetch command, `--accession` controls the exact ENA request. You
may retain the immutable original `--query` alongside it as provenance; this
does not repeat the broad metadata search. Write each recovery fetch to a new,
accession-specific JSON path rather than overwriting a prior fetch. When
rerunning the identity resolver, repeat `--ena-nucleotide-results` once for
every fetched JSON artifact. The resolver merges their attempted accessions,
ignores duplicate paths/candidates, rejects conflicting duplicate sequence
bytes, and enforces the three-accession budget. Never use
`--selected-accession` in the identity resolver for an Agent-chosen recovery
row; that flag is reserved for a real user/expert selection.

When an exact accession has already been selected but both metadata-index
requests return a transient failure, the script may use the ENA Browser summary
endpoint and then the exact EMBL flatfile as a metadata fallback. This path
never broadens the query or chooses another accession; it is reported as
`metadata_backend="ena_browser_exact"`, and the same EMBL bytes are reused for
feature extraction when available.

Fetch only those ranked accessions (repeat `--accession` when needed):

```bash
python /home/user/skills/ena-nucleotide-search/scripts/search_ena_nucleotide.py \
  --query "{requested_target}" \
  --accession {selected_accession} \
  --output /home/user/bucket/{gene}_ena_nucleotide_results.json \
  --output-fasta /home/user/bucket/{gene}_ena_sequences.fasta
```

Do not combine a broad `--limit 20` search with bulk FASTA fetching. Direct
accession mode fetches sequence and EMBL features automatically. Query-mode
fetches are capped by `--fetch-limit` (default 5) to bound latency. A direct
fetch with no CDS feature returns `status=partial`,
`error_type=cds_feature_missing`, and a next-ranked-accession recovery hint;
the whole-record sequence is evidence only and is not approval-ready.

### Arguments

| Argument         | Required | Description                                                        |
| ---------------- | -------- | ------------------------------------------------------------------ |
| `--query`        | Conditional | Free-text name for metadata search, or immutable target provenance in accession mode |
| `--organism`     | No       | Optional organism / taxon filter (`tax_name`)                       |
| `--exact`        | No       | Exact description match (no wildcard); empty result if no hit      |
| `--limit`        | No       | Max records (default 10)                                           |
| `--fetch-fasta`  | No       | Pull whole sequence plus EMBL CDS annotations                      |
| `--accession`    | No       | Fetch exact accessions; repeat for several; takes request precedence when `--query` is also present |
| `--fetch-limit`  | No       | Maximum query results fetched in one call (default 5)              |
| `--output`       | No       | Output JSON file (recommended; keeps stdout small)                 |
| `--output-fasta` | No       | Output combined FASTA; also enables fetching automatically         |

### Output (matches search_ncbi_nucleotide.py)

```json
{
  "status": "success",
  "provider": "ena",
  "database": "ena_sequence",
  "query": "{requested_target}",
  "metadata_backend": "ena_portal",
  "search_attempts": [{
    "backend": "ena_portal", "status": "success", "result_count": 20
  }],
  "total_found": 5,
  "records": [
    {
      "accession": "ACCESSION_1",
      "title": "Candidate target transcript, complete cds.",
      "organism": "Source organism",
      "length": 1500,
      "moltype": "mRNA",
      "source_database": "EBI ENA",
      "source_sequence_type": "mrna",
      "record_role": "whole_record",
      "title_sequence_hint": "cds_mentioned",
      "sequence": "ATG...",
      "sequence_length": 1500,
      "cds_features": [{
        "feature_type": "CDS", "location": "101..1400", "strand": 1,
        "gene": "TARGET_GENE", "product": "Requested target protein",
        "protein_id": "...", "codon_start": 1, "transl_table": 1,
        "partial": false, "pseudo": false
      }]
    }
  ],
  "error": null
}
```

`source_sequence_type` describes the molecule (`mrna`, `genomic_dna`, `rna`, or
the raw mol_type). `record_role=whole_record` is mandatory because the fetched
sequence contains every base in the accession. `cds_features` comes from the
ENA EMBL feature table. A title containing "complete cds" is only
`title_sequence_hint`; it does not prove that UTR/flanking bases were removed.

## Multi-source resolution

ENA results plug into the same resolver as NCBI. After searching, pass the ENA
JSON to `uniprot-search/scripts/resolve_multisource_identity.py` via
`--ena-nucleotide-results`; repeat that argument for independently written
bounded-recovery fetch artifacts. For a ranked free-text search, also pass the
original metadata JSON via `--ena-metadata-results`; it is recovery provenance,
not a sequence source. Every fetched artifact that declares
`requested_target_raw` must match the resolver's immutable target. The resolver
extracts only a verifiable CDS feature and records parent hash/length, location
and strand. It preserves multiple CDS features for explicit selection. Never
send the whole ENA sequence to optimization/primer design as if it were the CDS.

## Error Handling

- Bad query syntax → `status=error`, `error_type=query_error`; fix the query once.
- Portal empty/network/5xx → the same script call automatically tries the official
  EBI Search index with the unchanged requested target. This independent path is
  recorded in `search_attempts`; it is not a license to change target semantics.
- A returned `retryable=false` / `internal_retries_exhausted=true` means the
  script's official metadata paths (and, for an exact selected accession, the
  Browser summary/EMBL metadata fallback) are exhausted for the current run. Do
  not wrap the call in curl/wget, change cosmetic arguments, or start another
  provider loop.
- `recoverable=true` on a metadata-backend exhaustion means every failed path
  had a transient transport/service failure. It is diagnostic information for
  retrying after service recovery, not permission for another same-endpoint
  loop in this Run. It never overrides the target/accession binding or creates
  a workflow recovery authority that the assigned Skill did not declare.
- A successful `total_found=0` for a broad name search is not a user-input
  boundary when the immutable request contains an exact accession or the
  assigned workflow still has a bounded exact-source/recovery route. Recover
  that typed accession and call the direct `--accession` path, preserving the
  original query for provenance. Only after provider and resolver exhaustion
  may the workflow open an exact accession/FASTA input card. Never translate,
  expand, shorten, or broaden the target name outside the installed script.
- If metadata succeeds but one or more sequence/annotation fetches fail, the
  result is `status=partial` with `fetch_summary.failures`; never treat it as a
  complete sequence-identity result.
- Output JSON and FASTA paths are atomically replaced even for empty/error
  results, so an older file at the same path is not current evidence.
- If ENA is also unreachable, report `sources_unavailable` and use any assigned
  independent provider/fallback or retry after recovery. Do not fabricate records,
  and do not present an outage as a true no-match that obligates the user to upload
  a sequence.
