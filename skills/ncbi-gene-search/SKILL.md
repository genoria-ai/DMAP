---
name: ncbi-gene-search
description: "Search NCBI Gene for gene symbols, identifiers, aliases, organisms, and candidate gene records. Use when the user asks to search/query a gene, DNA/nucleotide identity, RefSeq/GenBank-related gene record, quoted gene-like identifier, or when a gene assembly workflow needs a non-UniProt identity fallback. Do not use for protein-only search-only requests; use uniprot-search there."
metadata:
  workflow_role: node:sequence-search
  modes: [search, search_only, identity_evidence]
  entry_conditions:
    - standalone lookup is read-only and ends after search/export
    - assembly workflows must bind an explicit workflow phase
---

# NCBI Gene Search Skill

Search NCBI Gene through E-utilities for gene-level identity records.

## When to Use

- User asks to search/query a **gene** or **gene symbol**
- User asks for DNA/nucleotide/RefSeq/GenBank-oriented identity records
- User provides a quoted gene-like identifier such as `"XYZ123"` and expects exact matching
- A gene assembly workflow has only protein-level UniProt evidence and needs a second source for gene-level identity/provenance before downstream design

Use `uniprot-search` instead when the request is specifically about protein sequences, protein accessions, amino-acid sequence, or functional protein annotation. Use `ncbi-nucleotide-search` when the workflow needs actual DNA/CDS/RefSeq/GenBank sequence-bearing candidates.

## Script Usage

```bash
python /home/user/skills/ncbi-gene-search/scripts/search_ncbi_gene.py \
  --query "XYZ123" \
  --organism "" \
  --exact \
  --limit 20 \
  --output /home/user/bucket/xyz123_ncbi_gene_results.json
```

### Arguments

| Argument     | Required | Description                                                                 |
| ------------ | -------- | --------------------------------------------------------------------------- |
| `--query`    | Yes      | Gene symbol, gene name, accession-like identifier, or query phrase          |
| `--organism` | No       | Organism filter, e.g. `Escherichia coli`                                    |
| `--exact`    | No       | Require exact symbol/accession/name/alias match; use for quoted identifiers |
| `--limit`    | No       | Max NCBI records to fetch                                                   |
| `--output`   | No       | Full JSON output path                                                       |

The script uses `NCBI_API_KEY` and `NCBI_EMAIL` from the environment when present, but does not expose them in stdout or artifacts.

## Exact Search Rules

For quoted identifiers or accession-like terms, add `--exact`.

If exact search returns zero records:

- Report an empty result.
- Suggest revising the search term, adding organism context, or uploading a sequence.
- Do not substitute similar or unrelated genes.
- Do not switch to UniProt unless the user explicitly asks for protein-level search.

## Output

When `--output` is supplied, stdout is compact:

```json
{
  "status": "success",
  "provider": "ncbi",
  "database": "gene",
  "summary": "Found 0 exact NCBI Gene records for 'XYZ123'",
  "output_files": { "main": "/home/user/bucket/xyz123_ncbi_gene_results.json" },
  "metrics": { "query": "XYZ123", "total_found": 0, "exact": true },
  "results_brief": [],
  "error": null
}
```

Full output contains `records`, each with gene ID, symbol, description, organism, aliases, chromosome/map location, and source metadata.
