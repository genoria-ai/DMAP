# NCBI GFF3 Annotation Sources

This document provides download links for NCBI RefSeq GFF3 annotation files commonly used in probe design.

## Human Genome Builds

### GRCh37 (hg19)

**GRCh37.p13** (Latest patch for GRCh37):

- Assembly Accession: GCF_000001405.25
- GFF3: https://ftp.ncbi.nlm.nih.gov/genomes/all/GCF/000/001/405/GCF_000001405.25_GRCh37.p13/GCF_000001405.25_GRCh37.p13_genomic.gff.gz
- Assembly Report: https://ftp.ncbi.nlm.nih.gov/genomes/all/GCF/000/001/405/GCF_000001405.25_GRCh37.p13/GCF_000001405.25_GRCh37.p13_assembly_report.txt

### GRCh38 (hg38)

**GRCh38.p14** (Latest patch for GRCh38):

- Assembly Accession: GCF_000001405.40
- GFF3: https://ftp.ncbi.nlm.nih.gov/genomes/all/GCF/000/001/405/GCF_000001405.40_GRCh38.p14/GCF_000001405.40_GRCh38.p14_genomic.gff.gz
- Assembly Report: https://ftp.ncbi.nlm.nih.gov/genomes/all/GCF/000/001/405/GCF_000001405.40_GRCh38.p14/GCF_000001405.40_GRCh38.p14_assembly_report.txt

## Download Commands

### GRCh37

```bash
# Download GFF3
wget https://ftp.ncbi.nlm.nih.gov/genomes/all/GCF/000/001/405/GCF_000001405.25_GRCh37.p13/GCF_000001405.25_GRCh37.p13_genomic.gff.gz
gzip -d GCF_000001405.25_GRCh37.p13_genomic.gff.gz

# Download assembly report (for chromosome name conversion)
wget https://ftp.ncbi.nlm.nih.gov/genomes/all/GCF/000/001/405/GCF_000001405.25_GRCh37.p13/GCF_000001405.25_GRCh37.p13_assembly_report.txt
```

### GRCh38

```bash
# Download GFF3
wget https://ftp.ncbi.nlm.nih.gov/genomes/all/GCF/000/001/405/GCF_000001405.40_GRCh38.p14/GCF_000001405.40_GRCh38.p14_genomic.gff.gz
gzip -d GCF_000001405.40_GRCh38.p14_genomic.gff.gz

# Download assembly report
wget https://ftp.ncbi.nlm.nih.gov/genomes/all/GCF/000/001/405/GCF_000001405.40_GRCh38.p14/GCF_000001405.40_GRCh38.p14_assembly_report.txt
```

## File Format

NCBI GFF3 files contain:

- **Gene records**: Gene IDs and symbols
- **Transcript records**: mRNA/transcript IDs with Parent relationships
- **Exon records**: Exon coordinates with transcript Parent relationships

Key attributes:

- `ID`: Unique identifier
- `Name`: Gene symbol (for gene records)
- `Parent`: Link to parent feature (for transcripts and exons)

## Choosing the Right Build

**Use GRCh37 if:**

- Working with legacy data or clinical assays
- Using hg19-based analysis pipelines
- Comparing to historical datasets

**Use GRCh38 if:**

- Starting a new project
- Working with current clinical standards
- Need improved representation of complex regions

**Important:** Always use the same genome build throughout your entire workflow (annotation, alignment, variant calling).
