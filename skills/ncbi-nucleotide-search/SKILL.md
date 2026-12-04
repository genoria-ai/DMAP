---
name: ncbi-nucleotide-search
description: "Search NCBI Nucleotide/nuccore for DNA/RefSeq/GenBank records and fetch GenBank XML CDS annotations. Returned sequence is the whole accession record; only a verified CDS feature location may be extracted downstream."
metadata:
  workflow_role: node:sequence-search
  modes: [search, search_only, identity_evidence]
  entry_conditions:
    - standalone lookup is read-only and ends after search/export
    - assembly workflows must bind an explicit workflow phase
---

# NCBI Nucleotide Search Skill

Search NCBI Nucleotide (`nuccore`) through E-utilities for whole-record
DNA/RefSeq/GenBank candidates and their authoritative CDS feature table.

## When to Use

- A gene assembly/synthesis/expression workflow needs DNA/CDS evidence.
- UniProt returned only protein-level evidence or a parent/reference sequence.
- NCBI Gene found no direct engineered variant record, but downstream design
  still needs candidate nucleotide sources.
- User explicitly asks for NCBI Nucleotide, GenBank, RefSeq, DNA, CDS, or
  nucleotide sequence records.

Use `ncbi-gene-search` for gene-level identity/provenance and
`uniprot-search` for protein/reference evidence. This skill is the
nucleotide-record fallback; it should be combined with those results rather than
contradicting them.

## Script Usage

```bash
python /home/user/skills/ncbi-nucleotide-search/scripts/search_ncbi_nucleotide.py \
  --query "{requested_target}" \
  --organism "" \
  --limit 10 \
  --fetch-fasta \
  --output /home/user/bucket/{gene_slug}_ncbi_nucleotide_results.json \
  --output-fasta /home/user/bucket/{gene_slug}_ncbi_nucleotide_candidates.fasta
```

For a standalone request that explicitly binds one public nucleotide/CDS
accession, keep the immutable biological target in `--query` and bind the
accession separately. Direct-accession mode ignores free-text and organism
filters for provider lookup, but preserves `--query` as target provenance:

```bash
python /home/user/skills/ncbi-nucleotide-search/scripts/search_ncbi_nucleotide.py \
  --query "{requested_target}" \
  --accession "{requested_sequence_accession}" \
  --limit 10 \
  --fetch-fasta \
  --output /home/user/bucket/{gene_slug}_ncbi_nucleotide_results.json \
  --output-fasta /home/user/bucket/{gene_slug}_ncbi_nucleotide_candidates.fasta \
  --output-cds-fasta /home/user/bucket/{gene_slug}_reference.fasta
```

Do not replace `--query` with the accession: the standalone runtime requires
one canonical invocation to copy both immutable Todo fields. If the target text
itself declares an accession, it must equal `--accession` or the script returns
`invalid_input` without searching.

### Arguments

| Argument         | Required | Description                                                    |
| ---------------- | -------- | -------------------------------------------------------------- |
| `--query`        | Yes      | Gene/protein name, accession, or phrase                        |
| `--accession`    | No       | Exact nucleotide accession; repeatable for programmatic batch lookup |
| `--organism`     | No       | Optional source-organism filter                                |
| `--exact`        | No       | Prefer exact accession/title matching for quoted identifiers   |
| `--limit`        | No       | Max records to inspect, capped at 50                           |
| `--fetch-fasta`  | No       | Fetch whole-record sequence plus GenBank XML CDS annotations   |
| `--output`       | No       | Full JSON output path                                          |
| `--output-fasta` | No       | Candidate FASTA output path; requires fetched sequence content |
| `--output-cds-fasta` | No   | One accession- and feature-verified complete CDS FASTA; requires exactly one `--accession` |

The script uses `NCBI_API_KEY` and `NCBI_EMAIL` from the environment when
present, but never prints them.

## Output Contract

The full JSON output contains:

- `records[]`
  - `accession`
  - `title`
  - `organism`
  - `length`
  - `source_database="NCBI Nucleotide"`
  - `source_sequence_type`: `cds_candidate`, `nucleotide`, or `unknown`
  - `record_role="whole_record"` for FASTA fetched by this script
  - `title_sequence_hint` for non-authoritative CDS wording in the title
  - `sequence` when `--fetch-fasta` is used
  - `cds_features[]` parsed from GenBank XML, with `location`, `strand`,
    `gene`, `product`, `protein_id`, `codon_start`, `transl_table`, `partial`
    and `pseudo`
- `query`
- `requested_accessions[]`
- `organism`
- `total_found`
- `error`

When `--output-cds-fasta` succeeds, JSON and compact stdout also contain
`exact_cds_export` and `output_files.reference_fasta`. The export is produced
only when exactly one GenBank XML record matches the requested accession and
exactly one complete, non-pseudo, non-partial CDS feature can be recomputed from
the fetched parent sequence. Accession/version, GenBank and summary lengths,
feature location/strand, CDS length, and SHA-256 are all bound in that evidence.
No match, a wrong returned accession, a length mismatch, or multiple eligible
CDS features fails closed and removes any stale reference FASTA.

Stdout is compact and should stay below a few KB.

## Assembly Workflow Rules

- Do not auto-select one NCBI Nucleotide record if there are multiple plausible
  target-bound or synthetic-construct candidates.
- Return the candidate list to `sequence_selection` review with accession,
  title, organism/source, length, and whether sequence content was fetched.
- In multi-source gene assembly Todos, after UniProt/NCBI searches finish, call
  `/home/user/skills/uniprot-search/scripts/resolve_multisource_identity.py`
  to merge NCBI Nucleotide sequence-bearing candidates with UniProt protein
  evidence into `{gene}_sequence_identity.json` and
  `{gene}_sequence_candidates.json`.
- Whole-record sequence is candidate evidence, not a design-ready CDS. The
  resolver may extract only a real `cds_features[]` entry whose INSDC location
  reproduces the selected bases; it records parent length/hash, location and
  strand. A title saying “complete cds” and a legacy `cds_candidate` label are
  never sufficient.
- Preserve every valid CDS feature in the candidate card. If feature sequences
  differ, require explicit accession/candidate selection; never pick the highest
  textual score automatically.
- If no sequence-bearing candidates are found, report that explicitly and ask
  for user-provided DNA/CDS, accession, or expert confirmation of deriving from
  a protein target.
- Do not treat plasmid/vector records as insert-only CDS without evidence.
