"""口径-A-compatible aggregator: per-metric stratified bootstrap over only the tasks
that carry that metric (empty-denominator rows are n/a and excluded per metric).
Identical to canonical reproduce_s13 when every task has every metric.
Run: python3 reproduce_s13_caliberA.py paired_counts.csv
Seed PCG64(20261118), 10000 draws, strata by (family, level)."""
import csv, json, sys
from pathlib import Path
import numpy as np


def summarize(path):
    rows = list(csv.DictReader(path.open(encoding="utf-8", newline="")))
    levels = {r["task"]: (r["family"], r["level"]) for r in rows}
    observed = {}
    for r in rows:
        if not r["denominator"]:
            assert not r["numerator"]
            continue
        key = (r["task"], r["arm"], r["metric"])
        assert key not in observed, key
        n, d = int(r["numerator"]), int(r["denominator"])
        assert 0 <= n <= d
        observed[key] = [n, d]
    metrics = sorted({k[2] for k in observed})
    rng = np.random.Generator(np.random.PCG64(20261118))
    outcomes = {}
    for metric in metrics:
        # tasks carrying this metric for BOTH arms
        tasks = sorted({k[0] for k in observed if k[2] == metric and (k[0], "AIO", metric) in observed
                        and (k[0], "RULE", metric) in observed}, key=lambda x: int(x[1:]))
        if not tasks:
            continue
        subdraws = []
        for stratum in sorted(set(levels[t] for t in tasks)):
            group = [i for i, t in enumerate(tasks) if levels[t] == stratum]
            if group:
                subdraws.append(rng.choice(group, size=(10000, len(group)), replace=True))
        draws = np.concatenate(subdraws, axis=1)
        arr = np.asarray([[observed[t, arm, metric] for arm in ("AIO", "RULE")] for t in tasks])
        counts = arr.sum(axis=0)
        resampled = arr[draws].sum(axis=1)
        ci = None
        if np.all(resampled[:, :, 1] > 0):
            rates = 100.0 * resampled[:, :, 0] / resampled[:, :, 1]
            ci = np.percentile(rates[:, 0] - rates[:, 1], [2.5, 97.5], method="linear").tolist()
        outcomes[metric] = {"n_tasks": len(tasks), "AIO": counts[0].tolist(),
                            "RULE": counts[1].tolist(), "difference_pp_95_interval": ci}
    return {"planned": len(levels), "metrics": outcomes}


if __name__ == "__main__":
    p = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).with_name("paired_counts.csv")
    print(json.dumps(summarize(p), indent=2))
