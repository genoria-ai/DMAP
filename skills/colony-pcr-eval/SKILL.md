---
name: colony-pcr-eval
description: "Evaluate colony-PCR results for an assembly: compute the positive (correct-band-size) clone rate and a pass/replan decision. Use after transformation + colony PCR, before Sanger/NGS verification, to judge assembly success and trigger re-optimization when the positive rate is low."
---

# Colony-PCR Evaluation Skill

Closes the **Test** arm of the design→build→test→learn loop for gene assembly.
Given colony-PCR band results, it computes the fraction of colonies whose insert
is the correct size (paper: 8 clones → 3 correct = 37.50%) and decides whether to
proceed to sequencing or to re-optimize the assembly.

## When to Use

- After transformation + colony PCR of picked clones, before `sequencing-analysis`.
- To gate ordering/next steps on experimental success rate, and to feed a low
  positive rate back into re-optimization (insert:vector ratio, ligation/Golden
  Gate conditions, OMEGA subpool re-clustering).

## Script Usage

```bash
python /home/user/skills/colony-pcr-eval/scripts/eval_colony_pcr.py \
  --input <ws>/colonies.csv --expected-bp 780 [--tolerance-pct 10] \
  [--min-positive-rate 0.5] --output-dir <ws>/cpcr
```

Input — CSV (`colony_id, observed_bp[, expected_bp]`; `observed_bp` 0/empty = no
band) or JSON (`[{"colony_id","observed_bp","expected_bp"}]`).

| Argument              | Required | Default | Description                              |
| --------------------- | -------- | ------- | ---------------------------------------- |
| `--input`             | Yes      | -       | colony results CSV or JSON               |
| `--expected-bp`       | No       | 0       | default expected insert size (bp)        |
| `--tolerance-pct`     | No       | 10      | band-size tolerance (%)                  |
| `--min-positive-rate` | No       | 0.5     | pass threshold                           |
| `--output-dir`        | No       | ./cpcr  | output dir for `colony_pcr_report.json`  |

### Output (stdout, <2KB)

```json
{
  "status": "success",
  "summary": "3/8 positive clones (37.5%) — below threshold, recommend replan",
  "positive_rate": 0.375,
  "passed": false,
  "output_files": {"colony_pcr_report_json": "<ws>/cpcr/colony_pcr_report.json"},
  "error": null
}
```

## Notes

- A colony is positive when its observed band is within `--tolerance-pct` of the
  expected insert size.
- Low positive rate → recommendation to adjust insert:vector ratio / assembly
  conditions and re-run; for OMEGA, consider homology-based subpool re-clustering.
- Pair with `sequencing-analysis` (Sanger/NGS) for base-level verification of the
  positive clones.
