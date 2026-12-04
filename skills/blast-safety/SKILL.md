---
name: blast-safety
description: "Run local BLASTN safety/homology screening against a provided FASTA database. Implements expert tool 3 and provides the comparison primitive for IGSC-like screening."
---

# BLAST Safety Skill

Use this skill when sequence-bearing DNA needs homology screening against a
known local database. For real deployment, mount the approved local BLAST
database or controlled-sequence FASTA into the sandbox.

```bash
python /home/user/skills/blast-safety/scripts/run_blast_safety.py \
  --query-fasta /home/user/bucket/target.fasta \
  --db-fasta /home/user/bucket/safety_reference.fasta \
  --output /home/user/bucket/blast_safety_report.json
```

If `blastn`/`makeblastdb` are unavailable, the script fails clearly instead of
pretending that screening passed.
