---
name: multi-plate-planner
description: "Plan multi-plate / multi-run batching for a device assembly job so it never silently overflows per-run capacity. Use when the sample count exceeds a single device run (paper: up to 16 samples per run in one 96-well plate); serializes into sequential plate runs with well assignments."
---

# Multi-Plate Planner Skill

The AIO device runs one plate per run (paper: up to 16 samples/run in a 96-well
plate). When a job has more samples than a run can hold, it must be **serialized**
into multiple plate runs — not silently overflowed. This skill computes that
batching deterministically and emits a plate plan the device SOP path can consume.

## When to Use

- Before device execution when `sample_count` may exceed per-run capacity.
- To decide how many sequential runs/plates are needed and which wells each uses.

## Script Usage

```bash
python /home/user/skills/multi-plate-planner/scripts/plan_plates.py \
  --sample-count 40 [--per-run-capacity 16] [--plate-format 96] --output-dir <ws>/plates
```

| Argument             | Required | Default | Description                             |
| -------------------- | -------- | ------- | --------------------------------------- |
| `--sample-count`     | Yes      | -       | total samples to process                |
| `--per-run-capacity` | No       | 16      | max samples per device run              |
| `--plate-format`     | No       | 96      | plate wells (24/48/96/384)              |
| `--output-dir`       | No       | ./plates| output dir for `plate_plan.json`        |

### Output (stdout, <2KB)

```json
{
  "status": "success",
  "summary": "40 samples → 3 run(s) × ≤16 (serialized multi-plate)",
  "n_runs": 3,
  "requires_serialization": true,
  "output_files": {"plate_plan_json": "<ws>/plates/plate_plan.json"},
  "error": null
}
```

`plate_plan.json` lists each run (plate index, sample range, well IDs). When
`requires_serialization` is true, the device path must run the plates sequentially
(same deck layout, fresh sample plate each run) rather than overflow one plate.

## Notes

- A run never exceeds the smaller of `--per-run-capacity` and the physical plate.
- This is the decision/planning layer; the device-SOP compiler should consult the
  plan and refuse to emit a single-plate program when `requires_serialization` is true.
