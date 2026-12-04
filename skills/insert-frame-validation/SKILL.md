---
name: insert-frame-validation
description: "Validate insert ORF, start/stop codons, length modulo 3, and optional fusion frame assumptions. Implements expert tool 10."
---

# Insert Frame Validation Skill

Validate a candidate insert before homology-arm design and Primerize.

```bash
python /home/user/skills/insert-frame-validation/scripts/validate_insert_frame.py \
  --input /home/user/bucket/egfp_optimized.fasta \
  --expect-start \
  --expect-stop \
  --output /home/user/bucket/egfp_frame_validation.json
```

Use vector/tag context when the request includes a target vector or fusion tag:

```bash
python /home/user/skills/insert-frame-validation/scripts/validate_insert_frame.py \
  --input /home/user/bucket/egfp_optimized.fasta \
  --vector pET-28a \
  --n-terminal-tag \
  --no-c-terminal-tag \
  --bases-before-insert 0 \
  --expect-stop \
  --auto-fix \
  --output /home/user/bucket/egfp_frame_validation.json
```

For either the profile-backed route or an explicit private-vector decision,
consume the hash-bound junction proposal directly instead of translating its
assumptions by hand:

```bash
python /home/user/skills/insert-frame-validation/scripts/validate_insert_frame.py \
  --input /home/user/bucket/egfp_optimized.fasta \
  --junction-proposal /home/user/bucket/egfp_vector_junction_proposal.json \
  --output /home/user/bucket/egfp_frame_validation.json
```

`vector_junction_proposal.v1` supplies the exact reviewed vector identity,
N/C-terminal tag configuration, bases-before-insert frame boundary, and expected
start/stop behavior. The validator binds the proposal path and SHA-256 into its
report. An explicit private-vector proposal also binds its machine-produced
`vector_junction_decision.v1`; the validator must consume the proposal, not the
underlying user fields. Do not combine this mode with manual vector/frame flags.

The vector name is an identifier, not evidence for a tag configuration. When
`--vector` is supplied, explicitly provide one of
`--n-terminal-tag`/`--no-n-terminal-tag` and one of
`--c-terminal-tag`/`--no-c-terminal-tag`. If either fusion is enabled, also
provide the exact `--bases-before-insert`. Missing facts return
`status=requires_input`; the script never infers pET, pUC, host, or tag defaults.

The report includes the exact source-file and normalized-sequence hashes, ORF
metrics, explicit N/C-terminal fusion-tag evidence,
start/stop recommendations, optional auto-fix sequence suggestions, and a
`requires_expert_review` flag under the canonical
`insert_frame_validation.v2` schema. Fatal results must stop downstream design
and trigger expert review.

When `--output` is supplied, stdout declares that exact report as
`artifact`/`output_artifacts` with role `insert_frame_validation`, schema,
absolute path and file SHA-256. Vector-frame phase approval requires this
runtime declaration together with the vector-design artifact; do not infer it
from expected filenames.
