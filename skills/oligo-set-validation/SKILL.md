---
name: oligo-set-validation
description: Validate existing user-provided or system-generated oligo sets before SOP generation, ordering, or automation. Use for split oligos in CSV, XLSX, FASTA, or input_inventory.json; do not use to design new oligos.
---

# Oligo Set Validation

Validate user-provided or system-generated oligo sets before downstream SOP,
ordering, or automation-code design.

Use this skill when:

- The user uploads a CSV/XLSX/FASTA file that already contains split oligos.
- `input_inventory.json` contains one or more `oligo_sets`.
- The user asks to synthesize/build genes from a provided oligo table.

Do not use this skill to design new oligos from scratch. If validation fails,
recommend redesign/splitting in a later design Todo instead of pretending the
provided split is valid.

## Script-first workflow

Always run the validator script rather than hand-checking the table:

```bash
python /home/user/skills/oligo-set-validation/scripts/validate_oligo_set.py \
  --input /home/user/bucket/input_inventory.json \
  --output /home/user/bucket/oligo_validation_report.json \
  --assembly-method pca
```

If `input_inventory.json` contains multiple `oligo_sets`, validate all of them
in one batch:

```bash
python /home/user/skills/oligo-set-validation/scripts/validate_oligo_set.py \
  --input /home/user/bucket/input_inventory.json \
  --output /home/user/bucket/oligo_validation_report.json \
  --assembly-method pca \
  --all
```

Optional arguments:

- `--oligo-set-id <id>`: validate a specific set from the inventory.
- `--all`: validate every set and write an `oligo_validation_batch.v1` report with per-set reports.
- `--target-sequence <ATGC...>`: enable target coverage checks.
- `--min-length <n>` / `--max-length <n>`: override oligo length bounds.
- `--min-overlap <n>` / `--max-overlap <n>`: override adjacent overlap bounds.

## Validation checks

The script checks:

- DNA alphabet validity.
- Duplicate oligo IDs and duplicate oligo sequences.
- Oligo length range.
- GC percentage.
- Approximate melting temperature.
- Adjacent PCA overlap length and orientation.
- Optional target coverage when a target sequence is available.
- For multi-target inventories, match each `oligo_set.target_id` against target
  candidate IDs, names, source record IDs, or accessions. A table label such as
  `EGFP` or `mCherry` must be treated as a target label, not as an internal
  random candidate ID.

## Expected outputs

- `oligo_validation_report.json`: structured report compatible with the
  `OligoValidationReport` contract for one set, or
  `OligoValidationBatchReport` when `--all` is used.

Interpretation:

- `status=pass`: the provided oligo set can be accepted for downstream design.
- `status=warn`: usable only with explicit caveats, missing target coverage, or
  minor issues; prefer expert/user review before ordering or automation.
- `status=fail` / `error`: do not continue to SOP/code design. Recommend a new
  oligo split or request missing input.
