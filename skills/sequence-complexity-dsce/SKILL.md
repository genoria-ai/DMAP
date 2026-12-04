---
name: sequence-complexity-dsce
description: "Evaluate DNA sequence synthesis complexity with GC, local GC, repeat, palindrome, homopolymer, and optional ViennaRNA hairpin checks. Implements expert tool 7 DSCE."
---

# DSCE Sequence Complexity Skill

Run before assembly design to classify sequences as L1/L2/L3 and decide whether
automatic repair or expert review is required.

```bash
python /home/user/skills/sequence-complexity-dsce/scripts/run_dsce.py \
  --input /home/user/bucket/egfp_optimized.fasta \
  --output /home/user/bucket/egfp_difficulty_report.json
```

The script is conservative. If ViennaRNA is unavailable it falls back to a
palindrome-based hairpin estimate and records that downgrade in `warnings`.

Outputs use `dsce_report.v2` and include machine-readable `issue_regions`
plus a `repair_plan`. L3 reports set `repair_plan.blocks_downstream_execution`
so the agent should return to codon optimization or split-strategy review before
Primerize, oligo ordering, or AIO execution. Use `--compare-to` to attach a
before/after metric comparison after optimization.
