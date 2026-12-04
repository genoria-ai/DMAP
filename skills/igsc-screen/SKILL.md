---
name: igsc-screen
description: "Conservative IGSC-like sequence screening wrapper. Uses a provided controlled-sequence FASTA plus keyword metadata; never certifies compliance without a database."
---

# IGSC Screen Skill

This skill implements the project-side wrapper for expert tool 8. It is not a
replacement for a licensed/approved controlled-sequence database. If no
controlled FASTA is provided, it returns `requires_review`.

```bash
python /home/user/skills/igsc-screen/scripts/run_igsc_screen.py \
  --input /home/user/bucket/target.fasta \
  --controlled-fasta /home/user/bucket/controlled_sequences.fasta \
  --output /home/user/bucket/igsc_screen.json
```
