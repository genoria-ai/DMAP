---
name: mutant-library-design
description: "Generate a mutant or variant LIBRARY of N sequences from ONE template gene. Use when: (1) the user asks to assemble or synthesize many variants of a SINGLE named gene and N cannot come from a database search—for example, 'assemble 200 GFP genes' or 'a library of 200 GFP variants'; (2) the user wants a directed-evolution, screening, or expression library; or (3) the upstream `sequence_source_scope` clarification was answered `library` or `mix`. Produces a multi-record, synthesis-ready DNA FASTA that flows directly into omega-assembly (`--input LIBRARY.fasta`). Provides the CLI scripts generate_library.py and validate_library.py. Strategies: random (error-prone point mutagenesis), codon_variants (synonymous codon diversity), and mutation_list (explicit A123G sets)."
metadata:
  review_types: ["library_review"]
  output_artifacts: ["variant_library_fasta"]
---

# Mutant / Variant Library Design Skill

Design a library of **N distinct sequences from ONE template** gene, then hand the
multi-record FASTA to assembly. This is the "generate N sequences → assemble → deliver
N sequences" path:
a single named gene (e.g. GFP) has approximately one natural full-length sequence, so a
request for N sequences is a **variant library**, not a database search—the N sequences
are *designed*.

## When to Use / When NOT

**Use when**: the user wants a library of a single gene (`assemble 200 GFP genes`,
"200 GFP variants",
directed-evolution / screening / expression library), OR the upstream
`sequence_source_scope` clarification was answered `library` / `mix`.

**Do NOT use when**: the user wants N genuinely *different* genes (use search or an
uploaded list → `sequence_selection`), or N==1 (use the standard single-gene assembly
workflow). This skill never searches databases; it needs a template
(from an upstream `sequence_selection` confirmation, or a user-provided sequence).

## Strategies (v1)

| Strategy | Output | Typical use case |
|---|---|---|
| `random` | N deduplicated variants, each containing `--num-mutations` random amino-acid substitutions | Directed evolution or random-mutagenesis screening |
| `codon_variants` | N DNA sequences encoding the **same protein with different codons** | Screening expression or synthesis difficulty for one protein |
| `mutation_list` | One variant for each user-supplied mutation set in A123G notation | Known site combinations or an explicit list |

## CRITICAL: Must Use Provided Scripts

Run the scripts via `run_command`; do NOT re-implement mutation logic in `run_code`.
Use `run_code` only to read the produced JSON.

**Step 1 — generate the library:**
```bash
python /home/user/skills/mutant-library-design/scripts/generate_library.py \
  --template <template.fasta | template.json | RAW_SEQUENCE> \
  --strategy <random|codon_variants|mutation_list> \
  --count <N> \
  --num-mutations <k>          # random only; must be explicitly confirmed \
  --mutations "F64L,S65T;A206K"  # mutation_list only; may also be a file path with one mutation set per line \
  --host <confirmed_expression_host> \
  --gene-name <slug> \
  --output-dir /home/user/bucket/<user_id>/<session_id>
```
For `--template`, prefer the template confirmed by upstream `sequence_selection`
(`{gene}_sequence_identity.json` or `{gene}_sequences_selected.fasta`). A protein
template is reverse-translated to DNA automatically; a DNA template is translated to
obtain its protein sequence.

**Step 2 — validate before assembly:**
```bash
python /home/user/skills/mutant-library-design/scripts/validate_library.py \
  --input  <output-dir>/<gene>_variant_library.fasta \
  --design <output-dir>/<gene>_library_design.json
```

## Parameters

| Parameter | Description |
|---|---|
| `--template` | Template sequence: a FASTA/JSON path or a raw protein/DNA sequence |
| `--strategy` | `random` / `codon_variants` / `mutation_list` |
| `--count` | Target number of variants N (required for `random`/`codon_variants`; ≥2) |
| `--num-mutations` | Amino-acid substitutions per variant; required for `random`, with no biological default |
| `--mutations` | Mutation sets for `mutation_list`: a file with one set per line or `"F64L,S65T;A206K"` |
| `--host` | **Required**; must come from explicit host confirmation in the current run, determines reverse-translation codons, and has no default |
| `--gene-name` | Slug used as the output filename prefix |
| `--output-dir` | Artifact directory (place user-visible artifacts beneath `/home/user/bucket/...`) |
| `--seed` | Random seed (default: 42, for reproducibility) |

The current production version has a validated preference table only for `e_coli`.
When the user confirms another host, the script fails closed and requests a validated
codon table for that host; it never emits a warning and continues with E. coli
sequences. Host confirmation must occur after template confirmation and before library
generation. The mutation count per sequence under the `random` strategy must likewise
be provided explicitly by the user or an upstream reviewed parameter; the script does
not substitute an example value for an experimental decision.

## Output Format

`generate_library.py` writes compact JSON (<2 KB) to stdout:
```json
{
  "status": "success",
  "summary": "Generated 200 egfp variants (strategy=random, target=200, protein=238 aa, DNA=714 bp)",
  "output_files": {
    "variant_library_fasta": ".../egfp_variant_library.fasta",
    "library_design_json": ".../egfp_library_design.json"
  },
  "metrics": {"variant_count": 200, "requested_count": 200, "strategy": "random",
              "dna_length_bp": 714, "avg_mutations_per_variant": 3.0},
  "preview": ["egfp_var0001", "egfp_var0002", "..."]
}
```
`<gene>_variant_library.fasta` contains N synthesis-ready DNA records and is passed
**directly to `omega-assembly --input`**.

## Relationship to Other Skills

- **Upstream:** `sequence_selection` (UniProt/NCBI/ENA) confirms one template before
  this skill, or the user supplies a template directly.
- **Downstream:** `omega-assembly` (`--input <library>.fasta`, library-aware, with
  automatic subpools for large N) → `oligo-order` (delivery of N sequences plus the
  oligo order). For larger libraries, compare the confirmed set against the
  installed assembly skills and their evidence before selecting OMEGA; do not use
  `primerize-pca`, which is single-target.

## Expert Review

After generation and validation pass, call:
```
request_expert_review(
  review_type="library_review",
  summary="<gene> variant library generated: N sequences (strategy=...)",
  data={
    "gene_slug": "...", "strategy": "...", "requested_count": N, "variant_count": N,
    "template_id": "...", "diversity_metrics": {...}, "preview": ["<gene>_var0001", ...],
    "output_files": {"variant_library_fasta": "...", "library_design_json": "..."}
  },
  options=[
    {"id": "approved", "label": "Approve library and assemble"},
    {"id": "adjust", "label": "Adjust strategy/count/mutation rate", "type": "params",
     "params": ["strategy", "count", "num_mutations"]}
  ]
)
```
Pass `variant_library.fasta` to `omega-assembly` only after review approval.
