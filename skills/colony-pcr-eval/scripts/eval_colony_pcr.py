#!/usr/bin/env python3
"""Evaluate colony-PCR results for an assembly: compute the positive (correct-size)
clone rate and a pass / replan decision.

Closes the "Test" arm of the assembly loop (paper: colony PCR of 8 clones -> 3
correct = 37.50%). A colony is positive when its observed band size is within
tolerance of the expected insert size. Low positive rate -> recommend adjusting
the insert:vector ratio / assembly conditions and re-running.

Input (CSV or JSON):
  CSV columns:  colony_id, observed_bp[, expected_bp]   (observed_bp 0/empty = no band)
  JSON:         [{"colony_id": "c1", "observed_bp": 780, "expected_bp": 780}, ...]

Usage:
    python eval_colony_pcr.py --input colonies.csv --expected-bp 780 \
        [--tolerance-pct 10] [--min-positive-rate 0.5] [--output-dir ./cpcr]
Output: compact JSON (<2KB) to stdout; colony_pcr_report.json to --output-dir.
"""

import argparse
import csv
import json
import os
import sys


def _load(path: str, default_expected: int) -> list:
    rows = []
    if path.lower().endswith(".json"):
        with open(path) as f:
            data = json.load(f)
        items = data if isinstance(data, list) else data.get("colonies", [])
        for i, it in enumerate(items):
            rows.append({
                "colony_id": str(it.get("colony_id") or f"colony_{i+1}"),
                "observed_bp": int(it.get("observed_bp") or 0),
                "expected_bp": int(it.get("expected_bp") or default_expected or 0),
            })
    else:
        with open(path, newline="") as f:
            for i, r in enumerate(csv.DictReader(f)):
                rows.append({
                    "colony_id": str(r.get("colony_id") or f"colony_{i+1}"),
                    "observed_bp": int(float(r.get("observed_bp") or 0)),
                    "expected_bp": int(float(r.get("expected_bp") or default_expected or 0)),
                })
    return rows


def main():
    p = argparse.ArgumentParser(description="Evaluate colony-PCR positive rate for an assembly")
    p.add_argument("--input", required=True, help="colony results CSV or JSON")
    p.add_argument("--expected-bp", type=int, default=0, help="default expected insert size (bp)")
    p.add_argument("--tolerance-pct", type=float, default=10.0, help="band-size tolerance (%%)")
    p.add_argument("--min-positive-rate", type=float, default=0.5, help="pass threshold")
    p.add_argument("--output-dir", default="./cpcr")
    args = p.parse_args()

    if not os.path.isfile(args.input):
        print(json.dumps({"status": "error", "error": f"input not found: {args.input}"}))
        sys.exit(1)

    rows = _load(args.input, args.expected_bp)
    if not rows:
        print(json.dumps({"status": "error", "error": "no colonies in input"}))
        sys.exit(1)

    per_colony = []
    positives = 0
    for r in rows:
        exp = r["expected_bp"]
        obs = r["observed_bp"]
        tol = exp * args.tolerance_pct / 100.0
        ok = bool(exp) and obs > 0 and abs(obs - exp) <= tol
        positives += 1 if ok else 0
        per_colony.append({**r, "positive": ok,
                           "delta_bp": (obs - exp) if (exp and obs) else None})

    total = len(rows)
    rate = round(positives / total, 4)
    passed = rate >= args.min_positive_rate

    os.makedirs(args.output_dir, exist_ok=True)
    report = {
        "schema_version": "colony_pcr_report.v1",
        "total_colonies": total,
        "positive": positives,
        "positive_rate": rate,
        "threshold": args.min_positive_rate,
        "passed": passed,
        "tolerance_pct": args.tolerance_pct,
        "colonies": per_colony,
        "recommendation": (
            "Positive rate acceptable — pick a positive clone and proceed to sequencing verification."
            if passed else
            "Low positive rate — adjust insert:vector ratio or assembly (ligation/Golden Gate) "
            "conditions and re-run; consider homology-based subpool re-clustering for OMEGA."
        ),
    }
    report_path = os.path.join(args.output_dir, "colony_pcr_report.json")
    with open(report_path, "w") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print(json.dumps({
        "status": "success",
        "summary": f"{positives}/{total} positive clones ({rate:.1%}) — "
                   + ("PASS" if passed else "below threshold, recommend replan"),
        "positive_rate": rate,
        "passed": passed,
        "output_files": {"colony_pcr_report_json": report_path},
        "error": None,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
