---
name: probe-design-bed
description: "Automated NGS probe design BED file construction from gene lists. Transform gene symbols into production-ready BED files for targeted sequencing panels. Use when: (1) Designing SNV/INDEL capture panels from gene lists, (2) Need to extract exon coordinates with padding and merging, (3) Working with NCBI GFF3 annotations, (4) Converting between NCBI and UCSC chromosome formats, (5) Handling gene name aliases and normalization"
---

# Probe Design BED File Construction

Automated workflow for generating BED files from gene lists for NGS targeted capture probe design.

## Overview

Transform a simple gene list (e.g., TP53, EGFR, BRCA1) into production-ready BED files for:

- **Probe synthesis**: Send to manufacturers for custom panel design
- **Bioinformatics analysis**: Coverage analysis and variant calling
- **Quality control**: Validate target regions and panel design

**Key capabilities:**

- Extract exon coordinates from NCBI GFF3 annotations
- Apply customizable padding (default 50bp) to capture splice regions
- Merge overlapping regions to reduce probe count and cost
- Handle gene name aliases and suggest corrections
- Convert between NCBI and UCSC chromosome naming formats

**Default reference genome: GRCh38 (hg38)**

- Unless explicitly specified otherwise, use GRCh38 for all new projects
- Use GRCh37 only for legacy/clinical data compatibility requirements

## Quick Start

### Minimal Example

```bash
# 1. Create gene list
cat > genes.txt << 'EOF'
TP53
EGFR
BRCA1
BRCA2
EOF

# 2. Download GFF3 annotation (GRCh38 - default)
wget https://ftp.ncbi.nlm.nih.gov/genomes/all/GCF/000/001/405/GCF_000001405.40_GRCh38.p14/GCF_000001405.40_GRCh38.p14_genomic.gff.gz
gzip -d GCF_000001405.40_GRCh38.p14_genomic.gff.gz

# 3. Generate BED files
python scripts/make_snv_targets_bed_from_ncbi_gff3.py \
  --gff GCF_000001405.40_GRCh38.p14_genomic.gff \
  --genes genes.txt \
  --padding 50 \
  --raw-out targets.raw.bed \
  --final-out targets.final.bed
```

**Output files:**

- `targets.raw.bed`: All exons with padding (for auditing)
- `targets.final.bed`: Merged non-redundant targets (for production)

## Workflow

### Step 1: Prepare Input Gene List

Create a plain text file with one gene symbol per line:

```bash
# Example: 20-gene cancer panel
cat > genes.txt << 'EOF'
TP53
EGFR
BRCA1
BRCA2
KRAS
PIK3CA
ALK
ROS1
RET
MET
EOF
```

**Gene name requirements:**

- Use official HGNC symbols when possible
- Case-insensitive (script normalizes to uppercase)
- See [Advanced Features](#advanced-features) for alias handling

### Step 2: Download Reference Annotation

Choose the appropriate genome build:

**GRCh37 (hg19)** - for legacy/clinical data:

```bash
wget https://ftp.ncbi.nlm.nih.gov/genomes/all/GCF/000/001/405/GCF_000001405.25_GRCh37.p13/GCF_000001405.25_GRCh37.p13_genomic.gff.gz
gzip -d GCF_000001405.25_GRCh37.p13_genomic.gff.gz
```

**GRCh38 (hg38)** - for new projects:

```bash
wget https://ftp.ncbi.nlm.nih.gov/genomes/all/GCF/000/001/405/GCF_000001405.40_GRCh38.p14/GCF_000001405.40_GRCh38.p14_genomic.gff.gz
gzip -d GCF_000001405.40_GRCh38.p14_genomic.gff.gz
```

See [references/gff_sources.md](references/gff_sources.md) for complete download options.

### Step 3: Generate BED Files

**Basic command:**

```bash
python scripts/make_snv_targets_bed_from_ncbi_gff3.py \
  --gff <GFF3_FILE> \
  --genes genes.txt \
  --padding 50 \
  --merge-gap 0 \
  --raw-out targets.raw.bed \
  --final-out targets.final.bed
```

**Key parameters:**

- `--gff`: NCBI GFF3 annotation file (required)
- `--genes`: Gene list file (required)
- `--padding`: Bases to extend each exon (default: 50)
- `--merge-gap`: Merge regions within N bases (default: 0)
- `--raw-out`: Output file with padding, before merge
- `--final-out`: Output file after merge (production-ready)

### Step 4: Verify Output

```bash
# Check format
head targets.final.bed

# Count targets per gene
cut -f4 targets.final.bed | sort | uniq -c

# Calculate total size
awk '{sum += ($3-$2)} END{print "Total targets:", NR, "Total bp:", sum}' targets.final.bed
```

**Expected format:**

```
chr7    55086659    55087108    EGFR    0    +
chr7    55177481    55177701    EGFR    0    +
...
```

Columns: chromosome, start, end, gene_name, score, strand

### Step 5: Convert Chromosome Names (Optional)

If downstream tools expect UCSC format (chr1, chr2, etc.):

```bash
python scripts/convert_chrom_names.py \
  --input-bed targets.final.bed \
  --output-bed targets.final.chr.bed \
  --assembly-accession GCF_000001405.25
```

## Advanced Features

### Handle Gene Name Aliases

If your gene list includes synonyms or outdated symbols:

```bash
# Create alias mapping file
cat > alias.tsv << 'EOF'
ERBB1	EGFR
HER2	ERBB2
c-KIT	KIT
EOF

# Apply aliases
python scripts/make_snv_targets_bed_from_ncbi_gff3.py \
  --gff <GFF3_FILE> \
  --genes genes.txt \
  --alias-file alias.tsv \
  --final-out targets.final.bed
```

**Generated reports:**

- `alias_applied.tsv`: Which genes were remapped
- `canonical_merge_report.tsv`: Duplicate detection and deduplication

### Auto-Correct Gene Names

Automatically generate suggestions for misspelled genes:

```bash
python scripts/make_snv_targets_bed_from_ncbi_gff3.py \
  --gff <GFF3_FILE> \
  --genes genes.txt \
  --auto-suggest-missing \
  --write-fixed-genes genes.fixed.txt \
  --fixed-genes-dedup
```

**Generated files:**

- `missing_gene_suggestions.tsv`: Suggested corrections
- `genes.fixed.txt`: Corrected gene list

### Custom Padding and Merging

```bash
# Larger padding (100bp) for better edge coverage
python scripts/make_snv_targets_bed_from_ncbi_gff3.py \
  --gff <GFF3_FILE> \
  --genes genes.txt \
  --padding 100 \
  --final-out targets.final.bed

# Allow small gaps (merge regions within 10bp)
python scripts/make_snv_targets_bed_from_ncbi_gff3.py \
  --gff <GFF3_FILE> \
  --genes genes.txt \
  --merge-gap 10 \
  --final-out targets.final.bed
```

### Debug Missing Genes

```bash
# Report which genes weren't found
python scripts/make_snv_targets_bed_from_ncbi_gff3.py \
  --gff <GFF3_FILE> \
  --genes genes.txt \
  --debug-missing

# Trace mapping for specific gene
python scripts/make_snv_targets_bed_from_ncbi_gff3.py \
  --gff <GFF3_FILE> \
  --genes genes.txt \
  --debug-gene EGFR \
  --debug-limit 50
```

## Design Principles

### Why Exons?

- **Cost-effective**: Exons are 1-2% of genome but contain ~85% of disease mutations
- **Interpretable**: Well-established clinical variant interpretation frameworks
- **Efficient**: Focused sequencing reduces cost and complexity

### Why Padding (50bp)?

Captures:

- **Splice variants**: Mutations at exon-intron boundaries
- **Edge effects**: Reduced capture efficiency at probe edges
- **Annotation differences**: Variability in exon boundary definitions

### Why Merge?

- **Reduces redundancy**: Multiple transcripts often have overlapping exons
- **Lowers cost**: Fewer unique probes needed
- **Simplifies design**: Non-redundant target set

## BED Format Details

### Coordinate System

**Critical:** GFF3 uses 1-based coordinates; BED uses 0-based start.

The script handles conversion automatically:

```
GFF3: chr17  7668402-7668589 (1-based, inclusive)
BED:  chr17  7668401-7668589 (0-based start, 1-based end)
```

### BED6 Format

Output uses BED6 format (6 tab-separated columns):

1. `chrom`: Chromosome name
2. `start`: Start position (0-based)
3. `end`: End position (1-based, exclusive)
4. `name`: Gene symbol
5. `score`: Always 0 (placeholder)
6. `strand`: + or -

## Troubleshooting

### No exons extracted for a gene

**Possible causes:**

- Gene symbol misspelled
- Using outdated gene name
- Gene not in annotation file

**Solutions:**

```bash
# Use auto-suggest to find correct name
python scripts/make_snv_targets_bed_from_ncbi_gff3.py \
  --genes genes.txt \
  --gff <GFF3_FILE> \
  --auto-suggest-missing

# Check if gene exists in GFF3
grep -w "GENE_NAME" <GFF3_FILE> | head
```

### Too many or too few targets

**Check padding and merge settings:**

```bash
# Count targets per gene
cut -f4 targets.final.bed | sort | uniq -c

# Debug specific gene
python scripts/make_snv_targets_bed_from_ncbi_gff3.py \
  --genes genes.txt \
  --gff <GFF3_FILE> \
  --debug-gene GENE_NAME
```

### Chromosome name mismatches

**Symptoms:** Downstream tools can't find chromosomes

**Solution:** Convert to UCSC format

```bash
python scripts/convert_chrom_names.py \
  --input-bed targets.final.bed \
  --output-bed targets.final.chr.bed \
  --assembly-accession GCF_000001405.25
```

### Coordinate validation

```bash
# Check for invalid coordinates
awk 'BEGIN{bad=0} {if($2<0 || $2>=$3) bad++} END{print "Invalid intervals:",bad}' targets.final.bed
```

## Cost Estimation

Estimate probe count from target size:

```bash
# Calculate target size
awk '{sum += ($3-$2)} END{print "Total bp:", sum}' targets.final.bed

# Estimate probe count (2× tiling, 120bp probes)
# Formula: total_bp / 60 ≈ probe count
# Example: 45,386 bp / 60 ≈ 756 probes
```

Add 10-20% for GC/repeat region compensation.

## Next Steps After BED Generation

1. **Probe synthesis**: Send `targets.final.bed` to manufacturer
2. **Coverage analysis**: Use in bioinformatics pipeline
3. **Validation**: Design primers for QC if needed

See [references/workflow.md](references/workflow.md) for detailed examples and QC procedures.

## Resources

### scripts/make_snv_targets_bed_from_ncbi_gff3.py

Core script for BED file generation. Extracts exons from GFF3, applies padding, merges regions.

**Key features:**

- Gene name normalization and alias handling
- Missing gene auto-suggestion
- Flexible padding and merge parameters
- Debug modes for troubleshooting

### scripts/convert_chrom_names.py

Converts chromosome names between NCBI (NC_000001.11) and UCSC (chr1) formats using assembly reports.

### references/gff_sources.md

Download links and instructions for NCBI GFF3 annotation files (GRCh37 and GRCh38).

### references/workflow.md

Detailed workflow documentation with examples, quality control procedures, and advanced usage patterns.

### assets/example_genes.txt

Example 20-gene cancer panel for testing and demonstration.
