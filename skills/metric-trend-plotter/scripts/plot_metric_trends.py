#!/usr/bin/env python3
"""Generate metric trend figures from DBTL iteration metrics.

Usage:
    python /home/user/skills/metric-trend-plotter/scripts/plot_metric_trends.py \
      --input /home/user/bucket/iteration_metrics.json \
      --output-dir /home/user/bucket
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import math
import re
import sys
from pathlib import Path
from typing import Any


METRIC_LABELS = {
    "cai": "CAI",
    "cai_score": "CAI",
    "gc": "GC%",
    "gc_content": "GC%",
    "gc_global": "GC%",
    "tm": "Tm",
    "melting_temperature": "Tm",
    "oligo_count": "Oligo count",
    "homopolymer_max": "Max homopolymer",
    "length": "Length",
    "score": "Score",
}

METRIC_PRIORITY = {
    "cai": 100,
    "cai_score": 100,
    "gc_content": 95,
    "gc": 94,
    "gc_global": 93,
    "tm": 85,
    "melting_temperature": 85,
    "oligo_count": 80,
    "homopolymer_max": 75,
    "length": 70,
    "score": 60,
}


def emit(result: dict[str, Any], exit_code: int = 0) -> None:
    print(json.dumps(result, ensure_ascii=False))
    raise SystemExit(exit_code)


def load_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def canonical_name(name: str) -> str:
    normalized = re.sub(r"[^a-zA-Z0-9]+", "_", name.strip().lower()).strip("_")
    aliases = {
        "cai": "cai",
        "cai_score": "cai_score",
        "codon_adaptation_index": "cai",
        "gc": "gc",
        "gc_percent": "gc_content",
        "gc_percentage": "gc_content",
        "gc_content": "gc_content",
        "tm": "tm",
        "melting_temperature": "melting_temperature",
        "homopolymer": "homopolymer_max",
        "homopolymer_max": "homopolymer_max",
    }
    return aliases.get(normalized, normalized or "metric")


def metric_label(name: str, fallback: str | None = None) -> str:
    return METRIC_LABELS.get(name) or fallback or name.replace("_", " ").title()


def to_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        return float(value)
    if isinstance(value, str):
        text = value.strip().replace("%", "")
        match = re.search(r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?", text)
        if not match:
            return None
        try:
            return float(match.group(0))
        except ValueError:
            return None
    return None


def numeric_target(value: Any) -> float | None:
    if value in (None, ""):
        return None
    return to_number(value)


def is_percent_series(series: dict[str, Any]) -> bool:
    text = f"{series.get('name', '')} {series.get('label', '')} {series.get('unit', '')}".lower()
    return "gc" in text or "%" in text or "percent" in text


def display_value(value: float, series: dict[str, Any]) -> float:
    if is_percent_series(series) and abs(value) <= 1:
        return value * 100
    return value


def format_value(value: float, series: dict[str, Any]) -> str:
    shown = display_value(value, series)
    suffix = "%" if is_percent_series(series) else ""
    if abs(shown) >= 10:
        return f"{shown:.1f}{suffix}"
    return f"{shown:.3g}{suffix}"


def extract_standard_trends(data: Any) -> dict[str, Any] | None:
    if isinstance(data, dict) and isinstance(data.get("iteration_metrics"), dict):
        data = data["iteration_metrics"]
    if not isinstance(data, dict) or not isinstance(data.get("series"), list):
        return None

    normalized_series = []
    for raw_series in data.get("series") or []:
        if not isinstance(raw_series, dict):
            continue
        raw_name = str(raw_series.get("name") or raw_series.get("label") or "metric")
        name = canonical_name(raw_name)
        points = []
        for raw_point in raw_series.get("points") or []:
            if not isinstance(raw_point, dict):
                continue
            iteration = to_number(raw_point.get("iteration"))
            value = to_number(raw_point.get("value"))
            if iteration is None or value is None:
                continue
            points.append(
                {
                    "iteration": int(iteration),
                    "value": value,
                    "status": raw_point.get("status"),
                    "summary": raw_point.get("summary"),
                    "attempt_id": raw_point.get("attempt_id"),
                }
            )
        if points:
            normalized_series.append(
                {
                    "name": name,
                    "label": str(raw_series.get("label") or metric_label(name, raw_name)),
                    "unit": raw_series.get("unit"),
                    "target": raw_series.get("target"),
                    "comparator": raw_series.get("comparator"),
                    "points": sorted(points, key=lambda item: item["iteration"]),
                }
            )

    if not normalized_series:
        return None
    return {
        "todo_id": data.get("todo_id"),
        "attempt_count": data.get("attempt_count"),
        "series": normalized_series,
    }


def iter_metric_entries(value: Any) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    if isinstance(value, dict):
        for key, raw in value.items():
            if isinstance(raw, dict):
                metric_value = raw.get("value")
                entries.append(
                    {
                        "name": raw.get("name") or key,
                        "value": metric_value,
                        "target": raw.get("target"),
                        "comparator": raw.get("comparator"),
                        "status": raw.get("status"),
                    }
                )
            else:
                entries.append({"name": key, "value": raw})
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                entries.append(item)
    return entries


def collect_metrics(payload: Any) -> list[dict[str, Any]]:
    metrics: list[dict[str, Any]] = []
    if not isinstance(payload, dict):
        return metrics

    for key in ("metrics", "optimization_metrics", "validation_metrics"):
        metrics.extend(iter_metric_entries(payload.get(key)))

    validation = payload.get("validation")
    if isinstance(validation, dict):
        metrics.extend(iter_metric_entries(validation.get("metrics")))
        metrics.extend(iter_metric_entries(validation.get("checks")))

    for key in METRIC_LABELS:
        if key in payload:
            metrics.append({"name": key, "value": payload[key]})

    return metrics


def infer_iteration(path: Path, fallback: int) -> int:
    text = path.stem.lower()
    for pattern in (r"(?:^|[_-])v(\d+)(?:$|[_-])", r"(?:iter|iteration|round)[_-]?(\d+)"):
        match = re.search(pattern, text)
        if match:
            return int(match.group(1))
    return fallback


def scan_workspace(workspace: Path, max_files: int = 80) -> dict[str, Any] | None:
    candidates = []
    for path in workspace.rglob("*.json"):
        if not path.is_file():
            continue
        name = path.name.lower()
        if "metric" not in name and "optimization" not in name and "validation" not in name:
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        if stat.st_size > 2_000_000:
            continue
        candidates.append((stat.st_mtime, path))

    candidates = sorted(candidates, key=lambda item: (item[0], str(item[1])))[:max_files]
    series_by_name: dict[str, dict[str, Any]] = {}

    for index, (_, path) in enumerate(candidates, start=1):
        try:
            payload = load_json(path)
        except Exception:
            continue

        standard = extract_standard_trends(payload)
        if standard:
            return standard

        iteration = infer_iteration(path, index)
        for metric in collect_metrics(payload):
            raw_name = str(metric.get("name") or "").strip()
            value = to_number(metric.get("value"))
            if not raw_name or value is None:
                continue
            name = canonical_name(raw_name)
            series = series_by_name.setdefault(
                name,
                {
                    "name": name,
                    "label": metric_label(name, raw_name),
                    "unit": metric.get("unit"),
                    "target": metric.get("target"),
                    "comparator": metric.get("comparator"),
                    "points_by_iteration": {},
                },
            )
            if metric.get("target") is not None:
                series["target"] = metric.get("target")
            if metric.get("comparator") is not None:
                series["comparator"] = metric.get("comparator")
            series["points_by_iteration"][iteration] = {
                "iteration": iteration,
                "value": value,
                "status": metric.get("status") or payload.get("status"),
                "summary": payload.get("summary"),
                "attempt_id": str(path.name),
            }

    rendered = []
    for series in series_by_name.values():
        points = [
            point
            for _, point in sorted(
                series.pop("points_by_iteration").items(),
                key=lambda item: item[0],
            )
        ]
        if points:
            series["points"] = points
            rendered.append(series)

    if not rendered:
        return None
    rendered.sort(
        key=lambda item: (
            -METRIC_PRIORITY.get(str(item.get("name") or ""), 0),
            -len(item.get("points") or []),
            str(item.get("label") or item.get("name") or ""),
        )
    )
    return {"todo_id": None, "attempt_count": len(candidates), "series": rendered}


def limit_trends(trends: dict[str, Any], max_series: int, max_points: int) -> dict[str, Any]:
    series = []
    for item in trends.get("series") or []:
        if not isinstance(item, dict):
            continue
        points = [p for p in item.get("points") or [] if isinstance(p, dict)]
        points = sorted(points, key=lambda point: point.get("iteration", 0))[-max_points:]
        if not points:
            continue
        series.append({**item, "points": points})
    series.sort(
        key=lambda item: (
            -METRIC_PRIORITY.get(str(item.get("name") or ""), 0),
            -len(item.get("points") or []),
            str(item.get("label") or item.get("name") or ""),
        )
    )
    return {**trends, "series": series[:max_series]}


def write_csv(path: Path, trends: dict[str, Any]) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["metric", "label", "iteration", "value", "status", "summary", "attempt_id"])
        for series in trends.get("series") or []:
            for point in series.get("points") or []:
                writer.writerow(
                    [
                        series.get("name"),
                        series.get("label"),
                        point.get("iteration"),
                        point.get("value"),
                        point.get("status"),
                        point.get("summary"),
                        point.get("attempt_id"),
                    ]
                )


def write_svg_fallback(path: Path, trends: dict[str, Any], title: str) -> None:
    """Write a dependency-free SVG so the skill works in minimal sandboxes."""

    series_list = [s for s in trends.get("series") or [] if len(s.get("points") or []) >= 1]
    if not series_list:
        emit({"status": "error", "error": "no numeric metric series found"}, 1)

    width = 960
    row_height = 220
    top = 70
    left = 86
    right = 40
    plot_width = width - left - right
    height = top + row_height * len(series_list) + 30
    colors = ["#0f766e", "#2563eb", "#ea580c", "#7c3aed", "#be123c", "#475569"]

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">',
        '<rect width="100%" height="100%" fill="#ffffff"/>',
        f'<text x="{left}" y="36" font-family="Arial, sans-serif" font-size="22" font-weight="700" fill="#0f172a">{html.escape(title)}</text>',
    ]

    for index, series in enumerate(series_list):
        points = series.get("points") or []
        values = [display_value(float(point.get("value")), series) for point in points]
        iterations = [int(point.get("iteration")) for point in points]
        target = numeric_target(series.get("target"))
        if target is not None:
            values_for_domain = values + [display_value(target, series)]
        else:
            values_for_domain = values

        min_x = min(iterations)
        max_x = max(iterations)
        min_y = min(values_for_domain)
        max_y = max(values_for_domain)
        if min_y == max_y:
            min_y -= 1
            max_y += 1
        y_pad = (max_y - min_y) * 0.12
        min_y -= y_pad
        max_y += y_pad

        row_top = top + index * row_height
        plot_top = row_top + 44
        plot_height = 130
        color = colors[index % len(colors)]

        def sx(iteration: int) -> float:
            if min_x == max_x:
                return left + plot_width / 2
            return left + (iteration - min_x) / (max_x - min_x) * plot_width

        def sy(value: float) -> float:
            return plot_top + (max_y - value) / (max_y - min_y) * plot_height

        label = html.escape(str(series.get("label") or series.get("name") or "Metric"))
        first = format_value(float(points[0].get("value")), series)
        last = format_value(float(points[-1].get("value")), series)
        parts.extend(
            [
                f'<text x="{left}" y="{row_top + 22}" font-family="Arial, sans-serif" font-size="16" font-weight="700" fill="#334155">{label}</text>',
                f'<text x="{left + 220}" y="{row_top + 22}" font-family="Arial, sans-serif" font-size="13" fill="#64748b">{html.escape(first)} → {html.escape(last)}</text>',
                f'<line x1="{left}" y1="{plot_top + plot_height}" x2="{left + plot_width}" y2="{plot_top + plot_height}" stroke="#cbd5e1" stroke-width="1"/>',
                f'<line x1="{left}" y1="{plot_top}" x2="{left}" y2="{plot_top + plot_height}" stroke="#cbd5e1" stroke-width="1"/>',
            ]
        )

        for grid_i in range(4):
            gy = plot_top + grid_i * plot_height / 3
            parts.append(
                f'<line x1="{left}" y1="{gy:.1f}" x2="{left + plot_width}" y2="{gy:.1f}" stroke="#e2e8f0" stroke-width="1" stroke-dasharray="4 4"/>'
            )

        if target is not None:
            ty = sy(display_value(target, series))
            parts.extend(
                [
                    f'<line x1="{left}" y1="{ty:.1f}" x2="{left + plot_width}" y2="{ty:.1f}" stroke="#ef4444" stroke-width="1.5" stroke-dasharray="6 5"/>',
                    f'<text x="{left + plot_width - 6}" y="{ty - 6:.1f}" text-anchor="end" font-family="Arial, sans-serif" font-size="12" fill="#ef4444">target {html.escape(str(series.get("target")))}</text>',
                ]
            )

        polyline = " ".join(f"{sx(i):.1f},{sy(v):.1f}" for i, v in zip(iterations, values))
        parts.append(
            f'<polyline points="{polyline}" fill="none" stroke="{color}" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/>'
        )
        for iteration, value, point in zip(iterations, values, points):
            x = sx(iteration)
            y = sy(value)
            parts.extend(
                [
                    f'<circle cx="{x:.1f}" cy="{y:.1f}" r="5" fill="{color}" stroke="#ffffff" stroke-width="2"/>',
                    f'<text x="{x:.1f}" y="{plot_top + plot_height + 22}" text-anchor="middle" font-family="Arial, sans-serif" font-size="12" fill="#64748b">{iteration}</text>',
                    f'<title>{label} iteration {iteration}: {html.escape(format_value(float(point.get("value")), series))}</title>',
                ]
            )

    parts.append("</svg>")
    path.write_text("\n".join(parts), encoding="utf-8")


def plot_trends(
    output_base: Path,
    trends: dict[str, Any],
    title: str,
    formats: list[str],
) -> tuple[dict[str, str], list[str]]:
    warnings: list[str] = []
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception as exc:
        output_files: dict[str, str] = {}
        svg_path = output_base.with_suffix(".svg")
        write_svg_fallback(svg_path, trends, title)
        output_files["svg"] = str(svg_path)
        if any(fmt.strip().lower() in {"png", "pdf"} for fmt in formats):
            warnings.append(
                f"matplotlib unavailable; generated SVG only for image output ({exc})"
            )
        return output_files, warnings

    series_list = [s for s in trends.get("series") or [] if len(s.get("points") or []) >= 1]
    if not series_list:
        emit({"status": "error", "error": "no numeric metric series found"}, 1)

    rows = len(series_list)
    fig_height = max(3.0, 2.35 * rows)
    fig, axes = plt.subplots(rows, 1, figsize=(8.5, fig_height), squeeze=False)
    fig.suptitle(title, fontsize=13, fontweight="bold")

    colors = ["#0f766e", "#2563eb", "#ea580c", "#7c3aed", "#be123c", "#475569"]
    for index, series in enumerate(series_list):
        ax = axes[index][0]
        points = series.get("points") or []
        x = [int(p.get("iteration")) for p in points]
        y = [display_value(float(p.get("value")), series) for p in points]
        color = colors[index % len(colors)]
        ax.plot(x, y, marker="o", linewidth=2.2, color=color)
        ax.set_title(str(series.get("label") or series.get("name") or "Metric"), loc="left", fontsize=10)
        ax.set_xlabel("Iteration")
        ylabel = str(series.get("unit") or ("%" if is_percent_series(series) else "Value"))
        ax.set_ylabel(ylabel)
        ax.grid(True, alpha=0.25)
        target = numeric_target(series.get("target"))
        if target is not None:
            target_display = display_value(target, series)
            ax.axhline(target_display, color="#ef4444", linestyle="--", linewidth=1, alpha=0.75)
            ax.text(
                x[-1],
                target_display,
                f" target {series.get('target')}",
                color="#ef4444",
                fontsize=8,
                va="bottom",
                ha="right",
            )

    fig.tight_layout(rect=(0, 0, 1, 0.96))
    output_files: dict[str, str] = {}
    for fmt in formats:
        fmt = fmt.strip().lower()
        if fmt not in {"svg", "png", "pdf"}:
            continue
        path = output_base.with_suffix(f".{fmt}")
        fig.savefig(path, dpi=220, bbox_inches="tight")
        output_files[fmt] = str(path)
    plt.close(fig)
    if "svg" not in output_files:
        svg_path = output_base.with_suffix(".svg")
        write_svg_fallback(svg_path, trends, title)
        output_files["svg"] = str(svg_path)
    return output_files, warnings


def build_preview(trends: dict[str, Any]) -> list[str]:
    preview = []
    for series in trends.get("series") or []:
        points = series.get("points") or []
        if not points:
            continue
        first = points[0]
        last = points[-1]
        try:
            start = format_value(float(first.get("value")), series)
            end = format_value(float(last.get("value")), series)
        except Exception:
            continue
        preview.append(f"{series.get('label') or series.get('name')}: {start} -> {end}")
    return preview[:6]


def main() -> None:
    parser = argparse.ArgumentParser(description="Plot DBTL metric trends.")
    parser.add_argument("--input", default="", help="Absolute path to iteration_metrics JSON.")
    parser.add_argument("--workspace", default="", help="Absolute workspace path to scan for metric JSON files.")
    parser.add_argument("--output-dir", required=True, help="Absolute output directory.")
    parser.add_argument("--basename", default="metric_trends", help="Output file basename.")
    parser.add_argument("--title", default="Iteration Metric Trends", help="Figure title.")
    parser.add_argument("--formats", default="svg,png", help="Comma-separated image formats: svg,png,pdf.")
    parser.add_argument("--max-series", type=int, default=6, help="Maximum metric series to plot.")
    parser.add_argument("--max-points", type=int, default=60, help="Maximum points per metric series.")
    args = parser.parse_args()

    input_path = Path(args.input) if args.input else None
    workspace = Path(args.workspace) if args.workspace else None
    output_dir = Path(args.output_dir)

    if input_path is None and workspace is None:
        emit({"status": "error", "error": "one of --input or --workspace is required"}, 1)
    if input_path is not None and not input_path.is_absolute():
        emit({"status": "error", "error": "--input must be an absolute path"}, 1)
    if workspace is not None and not workspace.is_absolute():
        emit({"status": "error", "error": "--workspace must be an absolute path"}, 1)
    if not output_dir.is_absolute():
        emit({"status": "error", "error": "--output-dir must be an absolute path"}, 1)

    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        trends = None
        if input_path is not None:
            trends = extract_standard_trends(load_json(input_path))
        if trends is None and workspace is not None:
            trends = scan_workspace(workspace)
        if trends is None:
            emit({"status": "error", "error": "no metric trend data found"}, 1)

        trends = limit_trends(trends, max(args.max_series, 1), max(args.max_points, 1))
        output_base = output_dir / args.basename
        output_files, warnings = plot_trends(
            output_base,
            trends,
            args.title,
            [item for item in args.formats.split(",") if item.strip()],
        )
        csv_path = output_base.with_suffix(".csv")
        json_path = output_base.with_suffix(".json")
        write_csv(csv_path, trends)
        with json_path.open("w", encoding="utf-8") as f:
            json.dump(trends, f, ensure_ascii=False, indent=2)
        output_files["csv"] = str(csv_path)
        output_files["json"] = str(json_path)

        max_iterations = 0
        for series in trends.get("series") or []:
            max_iterations = max(max_iterations, len(series.get("points") or []))
        emit(
            {
                "status": "success",
                "summary": (
                    f"Generated metric trend figure with {len(trends.get('series') or [])} "
                    f"series and {max_iterations} iterations."
                ),
                "output_files": output_files,
                "metrics": {
                    "series_count": len(trends.get("series") or []),
                    "max_iterations": max_iterations,
                },
                "preview": build_preview(trends),
                "warnings": warnings,
                "error": None,
            }
        )
    except SystemExit:
        raise
    except Exception as exc:
        emit({"status": "error", "error": str(exc)}, 1)


if __name__ == "__main__":
    main()
