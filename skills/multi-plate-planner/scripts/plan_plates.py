#!/usr/bin/env python3
"""Plan multi-plate / multi-run batching for a device assembly job.

The AIO device path runs a single plate per run (paper: up to 16 samples per run
in one 96-well plate). When a job exceeds per-run capacity it must be SERIALIZED
into multiple plate runs, never silently overflowed. This skill computes that
batching deterministically and emits a plate plan the device SOP can consume.

Usage:
    python plan_plates.py --sample-count 40 [--per-run-capacity 16] \
        [--plate-format 96] [--output-dir ./plates]
Output: compact JSON (<2KB) to stdout; plate_plan.json to --output-dir.
"""

import argparse
import json
import math
import os
import sys

# Standard microplate layouts (rows x cols).
_PLATE_LAYOUT = {24: (4, 6), 48: (6, 8), 96: (8, 12), 384: (16, 24)}


def _wells(plate_format: int, n: int, start: int = 0):
    rows, cols = _PLATE_LAYOUT.get(plate_format, (8, 12))
    out = []
    for i in range(start, start + n):
        r, c = divmod(i, cols)
        if r >= rows:
            break
        out.append(f"{chr(ord('A') + r)}{c + 1}")
    return out


def main():
    p = argparse.ArgumentParser(description="Plan multi-plate/run batching for a device job")
    p.add_argument("--sample-count", type=int, required=True)
    p.add_argument("--per-run-capacity", type=int, default=16,
                   help="max samples per device run (paper default 16)")
    p.add_argument("--plate-format", type=int, default=96, choices=sorted(_PLATE_LAYOUT))
    p.add_argument("--output-dir", default="./plates")
    args = p.parse_args()

    n = args.sample_count
    cap = max(1, args.per_run_capacity)
    plate_cap = args.plate_format
    if n <= 0:
        print(json.dumps({"status": "error", "error": "sample-count must be > 0"}))
        sys.exit(1)

    per_run = min(cap, plate_cap)  # a run cannot exceed the physical plate either
    n_runs = math.ceil(n / per_run)
    requires_serialization = n_runs > 1

    runs = []
    remaining = n
    for r in range(n_runs):
        this = min(per_run, remaining)
        runs.append({
            "run_index": r + 1,
            "plate_index": r + 1,
            "sample_count": this,
            "sample_range": [n - remaining + 1, n - remaining + this],
            "wells": _wells(plate_cap, this),
        })
        remaining -= this

    os.makedirs(args.output_dir, exist_ok=True)
    plan = {
        "schema_version": "plate_plan.v1",
        "sample_count": n,
        "per_run_capacity": per_run,
        "plate_format": plate_cap,
        "n_runs": n_runs,
        "n_plates": n_runs,
        "requires_serialization": requires_serialization,
        "runs": runs,
        "note": (
            "Single run fits one plate." if not requires_serialization else
            f"{n} samples exceed the {per_run}/run capacity — serialize into {n_runs} "
            "sequential plate runs; do NOT overflow a single plate. Each run reuses the "
            "same deck layout with a fresh sample plate."
        ),
    }
    plan_path = os.path.join(args.output_dir, "plate_plan.json")
    with open(plan_path, "w") as f:
        json.dump(plan, f, ensure_ascii=False, indent=2)

    print(json.dumps({
        "status": "success",
        "summary": (f"{n} samples → {n_runs} run(s) × ≤{per_run} "
                    f"({'serialized multi-plate' if requires_serialization else 'single plate'})"),
        "n_runs": n_runs,
        "requires_serialization": requires_serialization,
        "output_files": {"plate_plan_json": plan_path},
        "error": None,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
