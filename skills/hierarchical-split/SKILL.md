---
name: hierarchical-split
description: "Split long DNA inserts into PCA-sized fragments with overlap/junction metrics. Implements expert tool 5 as a script-first design skill."
---

# Hierarchical Split Skill

Use for single inserts that exceed direct PCA comfort but remain in the
single-level Gibson/PCA design range.

```bash
python /home/user/skills/hierarchical-split/scripts/run_hierarchical_split.py \
  --input /home/user/bucket/target.fasta \
  --target-size 600 \
  --overlap 30 \
  --output /home/user/bucket/hierarchical_split.json
```

The result is a design candidate. Final oligo design still goes through
`primerize-pca` and order generation still goes through `oligo-order`.
