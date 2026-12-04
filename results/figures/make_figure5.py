#!/usr/bin/env python3
"""Revised Figure 5 in the style of the current revision draft (返稿工作稿 Figure_5.tif):
Panel A = task coverage line; Panel B = dot plot with AIO / reference counts at right.
Data: paired_counts_flash_R02/R03/R04.csv (k=3). AIO dot = pooled rate over 3 runs; line = per-run range.
Reference = deterministic rule-based pipeline (run once; deterministic)."""
import csv, collections
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

from pathlib import Path
HERE = Path(__file__).resolve().parent
TM = str(HERE.parent / "scoring")   # paired_counts_flash_R0X.csv
OUT = str(HERE)
RUNS = ("R02", "R03", "R04")

# colours sampled from the current revision Figure 5
AIO_MK, AIO_TX = "#087E89", "#07586A"
REF_MK, REF_TX = "#AA641C", "#835016"
GRID, AXIS = "#DCE2E4", "#BCC4C8"

counts = {}
for s in RUNS:
    agg = collections.defaultdict(lambda: {"AIO": [0, 0], "RULE": [0, 0]})
    for r in csv.DictReader(open(f"{TM}/paired_counts_flash_{s}.csv")):
        if r["denominator"]:
            a = agg[r["metric"]][r["arm"]]
            a[0] += int(r["numerator"]); a[1] += int(r["denominator"])
    counts[s] = agg

rows = [("task_completion", "Task completion"),
        ("parameter_fidelity", "Parameter fidelity"),
        ("artifact_completeness", "Artifact completeness"),
        ("milestones", "Milestones"),
        ("strict_success", "Strict success"),
        ("planned_detection", "Detection (all injected)"),
        ("exposure_conditioned_detection", "Detection (delivered)"),
        ("conditional_repair", "Verified repair")]

plt.rcParams["font.family"] = "DejaVu Sans"
fig = plt.figure(figsize=(8.2, 6.6), dpi=360)
fig.text(0.03, 0.965, "A", fontsize=14, fontweight="bold", va="top")
fig.text(0.07, 0.965, "Task coverage", fontsize=14, fontweight="bold", va="top")
fig.text(0.03, 0.915, "24 planned    •    24 evaluable pairs per run    •    3 independent runs (R02–R04)",
         fontsize=11.5, va="top")
fig.text(0.03, 0.855, "B", fontsize=14, fontweight="bold", va="top")
fig.text(0.07, 0.855, "Provisional outcomes: DMAP agent vs deterministic reference",
         fontsize=14, fontweight="bold", va="top")

ax = fig.add_axes([0.32, 0.165, 0.39, 0.625])
n = len(rows)
ys = list(range(n))[::-1]
for x in (0, 25, 50, 75, 100):
    ax.axvline(x, color=GRID, lw=0.9, zorder=0)
for y, (m, _) in zip(ys, rows):
    per_run = [counts[s][m]["AIO"] for s in RUNS]
    rates = [100 * a / b for a, b in per_run if b]
    pn = sum(a for a, _ in per_run); pd = sum(b for _, b in per_run)
    pooled = 100 * pn / pd
    ref = counts["R02"][m]["RULE"]; ref_rate = 100 * ref[0] / ref[1]
    ya, yr = y + 0.13, y - 0.13
    ax.plot([min(rates), max(rates)], [ya, ya], color=AIO_MK, lw=2.2, alpha=0.45,
            solid_capstyle="round", zorder=2)
    ax.plot(pooled, ya, "o", color=AIO_MK, markersize=8.5, zorder=3, clip_on=False)
    ax.plot(ref_rate, yr, "D", color=REF_MK, markersize=8.5, zorder=3, clip_on=False)
    tr = ax.get_yaxis_transform()
    ax.text(1.17, y + 0.08, f"{pn}/{pd}", transform=tr, ha="center", va="center", fontsize=11, color=AIO_TX)
    ax.text(1.52, y + 0.08, f"{ref[0]}/{ref[1]}", transform=tr, ha="center", va="center", fontsize=11, color=REF_TX)
tr = ax.get_yaxis_transform()
ax.text(1.17, n - 0.35, "AIO", transform=tr, ha="center", va="center", fontsize=11.5, fontweight="bold", color=AIO_TX)
ax.text(1.52, n - 0.35, "Reference", transform=tr, ha="center", va="center", fontsize=11.5, fontweight="bold", color=REF_TX)

ax.set_yticks(ys); ax.set_yticklabels([lab for _, lab in rows], fontsize=11.5)
ax.set_ylim(-0.6, n - 0.6)
ax.set_xlim(-2, 102); ax.set_xticks([0, 25, 50, 75, 100])
ax.tick_params(axis="x", labelsize=11, length=0, pad=6)
ax.tick_params(axis="y", length=0, pad=12)
ax.set_xlabel("Rate (%)", fontsize=11.5)
for s in ("top", "right", "left"):
    ax.spines[s].set_visible(False)
ax.spines["bottom"].set_color(AXIS); ax.spines["bottom"].set_linewidth(1.2)

fig.text(0.03, 0.075,
         "AIO: qwen3.8-flash; dot = rate pooled over three runs, line = range of per-run rates. Reference: deterministic "
         "rule-based\npipeline hand-coded per task type (run once). Parameter fidelity covers the 14 design tasks. Failures are retained.\n"
         "Independent review pending.",
         fontsize=8.6, va="top", linespacing=1.4)

fig.savefig(f"{OUT}/Figure_5_revised_k3_20261203.tif", dpi=360, pil_kwargs={"compression": "tiff_lzw"})
fig.savefig(f"{OUT}/Figure_5_revised_k3_20261203.png", dpi=200)
print("saved Figure_5_revised_k3_20261203.tif/.png")
