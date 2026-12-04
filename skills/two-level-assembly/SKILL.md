---
name: two-level-assembly
description: "Design a conservative two-level block/segment assembly plan for 4-8kb inserts. Implements expert tool 5b planning before wet-lab protocol generation."
---

# Two-Level Assembly Skill

Use for 4-8 kb inserts where direct single-level PCA/Gibson would create too
many fragments. The script creates Level-1 blocks and Level-2 PCA segments,
scores junction arms, avoids repeat-heavy regions where possible, and checks
cross-level junction compatibility.

```bash
python /home/user/skills/two-level-assembly/scripts/run_two_level_assembly.py \
  --input /home/user/bucket/insert_5500bp.fasta \
  --output /home/user/bucket/two_level_assembly.json
```

The output schema is `two_level_assembly.v2`. It includes:

- `repeat_info`: k-mer repeat map, repeat fraction, and safe zones.
- `block_selection`: candidate Level-1 block counts and selected count.
- `l1_junctions`: repeat-aware outer Gibson overlaps.
- `blocks[].segments` and `blocks[].l2_junctions`: Level-2 PCA/Gibson split plan.
- `junction_compatibility`: global uniqueness check across Level-1 and Level-2 arms.
- `reagent_boundary`: C113/C115 requirement for multi-fragment inner/outer Gibson and C112 boundary for the final single-insert vector clone.

This is a design-plan skill. It must not be used to skip review: the plan still
requires expert review before order generation or device execution.

If the sequence is outside 4-8 kb, still return a structured plan when possible
but mark `range_note` and keep `requires_expert_review=true`.
