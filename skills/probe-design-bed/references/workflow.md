# Probe Design BED File Construction Workflow

This document describes the complete workflow for generating BED files for NGS probe design from gene lists.

## Overview

The workflow transforms a simple gene list into production-ready BED files for probe synthesis and bioinformatics analysis.

**Input:** Gene list (e.g., TP53, EGFR, BRCA1, BRCA2)
**Output:** BED files with exon coordinates, padding, and merged regions

## Core Concepts

### Why Exons?

SNV/INDEL panels typically target exons because:

- **Cost-effective**: Exons represent ~1-2% of the genome but contain ~85% of disease-causing mutations
- **Clinically relevant**: Most known pathogenic variants are in coding regions
- **Interpretable**: Well-established frameworks for variant interpretation

### Why Padding (50bp default)?

Padding extends exon boundaries to capture:

- **Splice variants**: Mutations at exon-intron boundaries
- **Edge effects**: Poor capture efficiency at probe edges
- **Annotation differences**: Variability in exon boundary definitions

### Why Merge?

A single gene often has multiple transcripts with overlapping exons. Merging:

- **Reduces redundancy**: Avoids designing multiple probes for the same region
- **Lowers cost**: Fewer unique probes needed
- **Improves efficiency**: Simplifies probe design process

## Detailed Workflow

### Step 1: Prepare Gene List

Create a plain text file with one gene symbol per line:

```bash
cat > genes.txt << 'EOF'
TP53
EGFR
BRCA1
BRCA2
EOF
```

### Step 2: Download Reference Annotation

See [gff_sources.md](gff_sources.md) for download links.

```bash
# GRCh37 example
wget https://ftp.ncbi.nlm.nih.gov/genomes/all/GCF/000/001/405/GCF_000001405.25_GRCh37.p13/GCF_000001405.25_GRCh37.p13_genomic.gff.gz
gzip -d GCF_000001405.25_GRCh37.p13_genomic.gff.gz
```

### Step 3: Generate BED Files

```bash
python scripts/make_snv_targets_bed_from_ncbi_gff3.py \
  --gff GCF_000001405.25_GRCh37.p13_genomic.gff \
  --genes genes.txt \
  --padding 50 \
  --merge-gap 0 \
  --raw-out targets.raw.bed \
  --final-out targets.final.bed
```

**Parameters:**

- `--padding`: Bases to extend on each side (default: 50)
- `--merge-gap`: Merge regions within N bases (default: 0)
- `--raw-out`: BED file with padding, before merge (for auditing)
- `--final-out`: BED file after merge (for production use)

### Step 4: (Optional) Handle Gene Name Issues

If your gene list has aliases or misspellings:

```bash
python scripts/make_snv_targets_bed_from_ncbi_gff3.py \
  --gff GCF_000001405.25_GRCh37.p13_genomic.gff \
  --genes genes.txt \
  --alias-file alias.tsv \
  --auto-suggest-missing \
  --write-fixed-genes genes.fixed.txt \
  --fixed-genes-dedup
```

**Generated files:**

- `alias_applied.tsv`: Report of alias mappings
- `canonical_merge_report.tsv`: Deduplication report
- `missing_gene_suggestions.tsv`: Suggestions for unfound genes
- `genes.fixed.txt`: Corrected gene list

### Step 5: Convert Chromosome Names (Optional)

NCBI uses "NC_000007.13" format; UCSC uses "chr7" format. Convert if needed:

```bash
python scripts/convert_chrom_names.py \
  --input-bed targets.final.bed \
  --output-bed targets.final.chr.bed \
  --assembly-accession GCF_000001405.25
```

## Output Files

### targets.raw.bed

- Contains all exons with padding applied
- Not merged (useful for auditing)
- Format: BED6 (chrom, start, end, name, score, strand)

### targets.final.bed

- Merged within genes (non-redundant)
- Ready for probe design
- Format: BED6

### targets.final.chr.bed

- Same as targets.final.bed but with UCSC-style chromosome names
- Compatible with most downstream tools

## Quality Control

### Check Output Format

```bash
# View first few lines
head targets.final.bed

# Count targets per gene
cut -f4 targets.final.bed | sort | uniq -c

# Check for invalid coordinates
awk 'BEGIN{bad=0} {if($2<0 || $2>=$3) bad++} END{print "bad_intervals:",bad}' targets.final.bed

# Calculate total target size
awk '{sum += ($3-$2)} END{print "total_bp:", sum}' targets.final.bed
```

### Expected Results

For a 4-gene panel (TP53, EGFR, BRCA1, BRCA2):

- Total targets: ~95 regions
- Total bases: ~45 kb
- Targets per gene: 10-30 regions (varies by gene size)

## Advanced Usage

### Custom Padding

```bash
# Increase padding to 100bp
python scripts/make_snv_targets_bed_from_ncbi_gff3.py \
  --gff ... \
  --genes genes.txt \
  --padding 100
```

### Allow Small Gaps

```bash
# Merge regions within 10bp
python scripts/make_snv_targets_bed_from_ncbi_gff3.py \
  --gff ... \
  --genes genes.txt \
  --merge-gap 10
```

### Debug Missing Genes

```bash
# See which genes weren't found
python scripts/make_snv_targets_bed_from_ncbi_gff3.py \
  --gff ... \
  --genes genes.txt \
  --debug-missing
```

### Trace Gene Mapping

```bash
# See mapping chain for specific gene
python scripts/make_snv_targets_bed_from_ncbi_gff3.py \
  --gff ... \
  --genes genes.txt \
  --debug-gene EGFR
```

## Coordinate System Note

**Critical:** GFF3 uses 1-based coordinates; BED uses 0-based coordinates.

The script automatically converts:

```
GFF3:     chr17  7668402  7668589  (1-based, inclusive)
BED:      chr17  7668401  7668589  (0-based start, 1-based end)
```

## Troubleshooting

### No exons extracted for a gene

- Check gene symbol spelling
- Use `--auto-suggest-missing` to find correct names
- Verify GFF3 file contains the gene

### Too many/few regions

- Check padding and merge-gap settings
- Verify with `--debug-gene` to see exon extraction

### Chromosome name issues

- Use `convert_chrom_names.py` to convert formats
- Ensure GFF3 and downstream tools use same build

## Next Steps

After generating BED files:

1. Send `targets.final.bed` to probe manufacturer
2. Use in bioinformatics pipeline for coverage analysis
3. Design primers for validation if needed

## Cost Estimation

Rough probe count estimation:

- Target size ÷ 60bp ≈ probe count (for 2× tiling)
- Example: 45,386 bp ÷ 60 ≈ 756 probes
- Add 10-20% for GC/repeat region compensation

This helps validate that panel size is within budget.
