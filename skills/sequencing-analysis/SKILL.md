---
name: sequencing-analysis
description: "Compare Sanger/FASTA or NGS consensus reads against a reference insert and produce pass/fail variant summary. Foundation for expert tool 6."
---

# Sequencing Analysis Skill

Use after AIO or external sequencing result upload to compare observed reads
against the expected design sequence. The script supports FASTA, FASTQ, and
Sanger AB1 inputs. It uses minimap2 when available, otherwise it falls back to a
deterministic Python alignment summary.

```bash
python /home/user/skills/sequencing-analysis/scripts/run_sequence_compare.py \
  --reference /home/user/bucket/expected.fasta \
  --query /home/user/bucket/observed.fasta \
  --output /home/user/bucket/sequencing_report.json
```

Outputs use `sequencing_compare.v2` and include coverage, identity, mutation
counts, a machine-readable mutation list, pass/fail verdicts, repair
recommendations, and `aio_result_hook` metadata so the result can be attached
back to the current AIO run. For production NGS FASTQ alignment, install
`minimap2`, `samtools`, and `pysam`; this skill records those dependency checks
in the report.
