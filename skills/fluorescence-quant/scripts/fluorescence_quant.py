#!/usr/bin/env python3
"""ImageJ-style fluorescence quantification for plate / colony images.

Measures per-image (or per-well on a grid) fluorescence: background-subtracted
integrated density (RawIntDen-style), mean intensity, and signal area above an
Otsu threshold, for a chosen channel (green=GFP, red=mCherry). Uses PIL + numpy
only (no ImageJ/scikit-image needed).

Usage:
    python fluorescence_quant.py --input plate.png [--channel green] \
        [--grid 8x12] [--background auto] [--output-dir ./fq]
Output: compact JSON (<2KB) to stdout; fluorescence_report.json to --output-dir.
"""

import argparse
import json
import os
import sys

_CH = {"red": 0, "green": 1, "blue": 2}


def _otsu(a):
    """Otsu threshold on a 0-255 uint array (returns float threshold)."""
    import numpy as np
    hist, _ = np.histogram(a, bins=256, range=(0, 255))
    total = a.size
    sum_all = np.dot(np.arange(256), hist)
    w_b = 0.0
    sum_b = 0.0
    best_t, best_var = 0, -1.0
    for t in range(256):
        w_b += hist[t]
        if w_b == 0:
            continue
        w_f = total - w_b
        if w_f == 0:
            break
        sum_b += t * hist[t]
        m_b = sum_b / w_b
        m_f = (sum_all - sum_b) / w_f
        var = w_b * w_f * (m_b - m_f) ** 2
        if var > best_var:
            best_var, best_t = var, t
    return float(best_t)


def _measure(cell, bg, thr):
    import numpy as np
    sub = np.clip(cell.astype(np.float64) - bg, 0, None)
    area = int((cell > thr).sum())
    return {
        "mean_intensity": round(float(cell.mean()), 2),
        "bgsub_mean": round(float(sub.mean()), 2),
        "integrated_density": round(float(sub.sum()), 1),
        "max_intensity": int(cell.max()),
        "signal_area_px": area,
        "signal_fraction": round(area / cell.size, 4),
    }


def main():
    p = argparse.ArgumentParser(description="ImageJ-style fluorescence quantification")
    p.add_argument("--input", required=True, help="fluorescence image (PNG/JPG/TIFF)")
    p.add_argument("--channel", default="green", choices=["red", "green", "blue", "gray"])
    p.add_argument("--grid", default="", help="ROWSxCOLS to quantify per well, e.g. 8x12")
    p.add_argument("--background", default="auto", help="'auto' (border estimate), 'none', or a number")
    p.add_argument("--output-dir", default="./fq")
    args = p.parse_args()

    try:
        import numpy as np
        from PIL import Image
    except ImportError as e:
        print(json.dumps({"status": "error", "error": f"numpy/PIL not available: {e}"}))
        sys.exit(1)
    if not os.path.isfile(args.input):
        print(json.dumps({"status": "error", "error": f"input not found: {args.input}"}))
        sys.exit(1)

    im = Image.open(args.input)
    arr = np.asarray(im.convert("RGB")) if args.channel != "gray" else np.asarray(im.convert("L"))
    chan = arr if args.channel == "gray" else arr[:, :, _CH[args.channel]]
    chan = chan.astype(np.float64)

    # background
    if args.background == "none":
        bg = 0.0
    elif args.background == "auto":
        h, w = chan.shape
        b = max(1, min(h, w) // 10)
        border = np.concatenate([chan[:b].ravel(), chan[-b:].ravel(),
                                 chan[:, :b].ravel(), chan[:, -b:].ravel()])
        bg = float(np.median(border))
    else:
        bg = float(args.background)

    thr = _otsu(chan.astype(np.uint8)) if chan.max() > chan.min() else 0.0

    os.makedirs(args.output_dir, exist_ok=True)
    report = {"schema_version": "fluorescence_report.v1", "channel": args.channel,
              "background": round(bg, 2), "otsu_threshold": round(thr, 1)}

    if args.grid:
        rows, cols = (int(x) for x in args.grid.lower().split("x"))
        h, w = chan.shape
        wells = []
        for r in range(rows):
            for c in range(cols):
                cell = chan[r * h // rows:(r + 1) * h // rows, c * w // cols:(c + 1) * w // cols]
                m = _measure(cell, bg, thr)
                wells.append({"well": f"{chr(ord('A') + r)}{c + 1}", **m})
        report["grid"] = f"{rows}x{cols}"
        report["wells"] = wells
        vals = [wv["integrated_density"] for wv in wells]
        summary = (f"{len(wells)} wells, {args.channel} channel; integrated density "
                   f"{min(vals):.0f}–{max(vals):.0f} (bg={bg:.0f})")
    else:
        report["whole_image"] = _measure(chan, bg, thr)
        summary = (f"{args.channel} channel: bgsub_mean={report['whole_image']['bgsub_mean']}, "
                   f"integrated_density={report['whole_image']['integrated_density']}, "
                   f"signal_area={report['whole_image']['signal_fraction']:.1%}")

    report_path = os.path.join(args.output_dir, "fluorescence_report.json")
    with open(report_path, "w") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print(json.dumps({"status": "success", "summary": summary,
                      "output_files": {"fluorescence_report_json": report_path},
                      "error": None}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
