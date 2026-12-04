#!/usr/bin/env python3
"""Extract a structured operator preparation manual from a Stage 1 manual SOP.

Stage 1 is device-independent. This parser extracts reagent, consumable, and
pre-treatment information while leaving deck and well loading to Stage 2. It
accepts historical Chinese headings as input-only compatibility aliases, but
all generated labels and prose are English.
"""

from __future__ import annotations

import re
from typing import Any

SCHEMA_VERSION = "fr_d.prep_manual.v1"

# Historical input aliases map common consumable names to labware with a
# rendered image. Unknown items remain unmapped so the UI can show a placeholder.
_CONSUMABLE_IMAGE_MAP: list[tuple[tuple[str, ...], str]] = [
    (("200", "filtered", "tip"), "mgi_prepall_96_filtertiprack_200ul_sterile"),
    (("200", "standard", "tip"), "mgi_prepall_96_filtertiprack_200ul_sterile"),
    (("1000", "tip"), "mgi_prepall_96_filtertiprack_1000ul_black_sterile"),
    (("50", "tip"), "mgi_prepall_96_filtertiprack_50ul_sterile"),
    (("10", "tip"), "mgi_prepall_96_filtertiprack_10ul_sterile"),
    (("300", "tip"), "mgi_prepall_96_filtertiprack_300ul_sterile"),
    (("reservoir",), "mgi_4_reservoir_45ml"),
    (("magnet",), "mgi_prepall_magnetic_module_c_adapter"),
    (("200", "\u6ee4\u82af", "\u5438\u5934"), "mgi_prepall_96_filtertiprack_200ul_sterile"),
    (("200", "\u666e\u901a", "\u5438\u5934"), "mgi_prepall_96_filtertiprack_200ul_sterile"),
    (("1000", "\u5438\u5934"), "mgi_prepall_96_filtertiprack_1000ul_black_sterile"),
    (("50", "\u5438\u5934"), "mgi_prepall_96_filtertiprack_50ul_sterile"),
    (("10", "\u5438\u5934"), "mgi_prepall_96_filtertiprack_10ul_sterile"),
    (("300", "\u5438\u5934"), "mgi_prepall_96_filtertiprack_300ul_sterile"),
    (("\u8bd5\u5242\u69fd",), "mgi_4_reservoir_45ml"),
    (("\u78c1\u529b",), "mgi_prepall_magnetic_module_c_adapter"),
]


def _first_number(text: str) -> float | None:
    m = re.search(r"-?\d+(?:\.\d+)?", str(text or ""))
    return float(m.group()) if m else None


def _image_load_name(item: str) -> str | None:
    name = str(item or "").casefold()
    for keywords, load_name in _CONSUMABLE_IMAGE_MAP:
        if all(k.casefold() in name for k in keywords):
            return load_name
    return None


def _parse_md_table(lines: list[str], start: int) -> tuple[list[dict[str, str]], int]:
    """Parse the first Markdown table at or after ``start``."""
    i = start
    while i < len(lines) and not lines[i].lstrip().startswith("|"):
        i += 1
    if i >= len(lines):
        return [], start

    def cells(line: str) -> list[str]:
        parts = [c.strip() for c in line.strip().strip("|").split("|")]
        return parts

    header = cells(lines[i])
    i += 1
    if i < len(lines) and set(lines[i].replace("|", "").strip()) <= set("-: "):
        i += 1  # Skip the separator row.
    rows: list[dict[str, str]] = []
    while i < len(lines) and lines[i].lstrip().startswith("|"):
        vals = cells(lines[i])
        if len(vals) >= 2:
            rows.append({header[j] if j < len(header) else f"col{j}": vals[j] for j in range(len(vals))})
        i += 1
    return rows, i


def _find_section_table(text: str, heading_keywords: tuple[str, ...]) -> list[dict[str, str]]:
    """Return the first table below a heading containing every keyword."""
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        s = line.strip()
        if s.startswith("#") and all(
            k.casefold() in s.casefold() for k in heading_keywords
        ):
            rows, _ = _parse_md_table(lines, idx + 1)
            return rows
    return []


def _col(row: dict[str, str], *keywords: str) -> str:
    """Return the cell whose column label contains every keyword."""
    for key, val in row.items():
        if all(k.casefold() in key.casefold() for k in keywords):
            return val
    return ""


def _overage_pct_from_row(row: dict[str, str]) -> float | None:
    joined = " ".join([*row.keys(), *row.values()])
    match = re.search(r"(?:×|x|\*)\s*1\.(\d+)", joined, re.IGNORECASE)
    if match:
        return round(float(f"0.{match.group(1)}") * 100, 2)
    joined_folded = joined.casefold()
    if any(
        marker.casefold() in joined_folded
        for marker in (
            "safety margin",
            "overage included",
            "overage",
            "\u5b89\u5168\u4f59\u91cf",
            "\u542b\u4f59\u91cf",
            "\u4f59\u91cf",
        )
    ):
        return 10.0
    return None


def _build_reagents(text: str, sample_count: int) -> list[dict[str, Any]]:
    # Support both current English headings and historical input aliases.
    rows: list[dict[str, str]] = []
    for kws in (
        ("reagent", "volume"),
        ("reagent", "working solution"),
        ("shared reagent",),
        ("reagent", "preparation"),
        ("reagent", "list"),
        ("\u8bd5\u5242", "\u7528\u91cf"),
        ("\u8bd5\u5242", "\u5de5\u4f5c\u6db2"),
        ("\u5171\u7528\u8bd5\u5242",),
        ("\u8bd5\u5242", "\u51c6\u5907"),
        ("\u8bd5\u5242", "\u6e05\u5355"),
    ):
        rows = _find_section_table(text, kws)
        if rows and any(
            any(
                marker.casefold() in k.casefold()
                for marker in (
                    "preparation volume",
                    "volume to use",
                    "storage",
                    "\u51c6\u5907\u91cf",
                    "\u53d6\u7528\u91cf",
                    "\u4fdd\u5b58",
                )
            )
            for row in rows
            for k in row
        ):
            break
    reagents: list[dict[str, Any]] = []
    for row in rows:
        name = (
            _col(row, "reagent")
            or _col(row, "sample")
            or _col(row, "\u8bd5\u5242")
            or _col(row, "\u6837\u672c")
        )
        if not name or name.startswith("**"):
            continue
        take_volume = _first_number(
            _col(row, "volume to use") or _col(row, "\u53d6\u7528\u91cf")
        )
        prep_total = _first_number(
            _col(row, "preparation volume") or _col(row, "\u51c6\u5907\u91cf")
        ) or take_volume
        per = _first_number(
            _col(row, "per reaction")
            or _col(row, "per sample")
            or _col(row, "\u5355\u53cd\u5e94")
            or _col(row, "\u5355\u6837\u672c")
        )
        reagents.append(
            {
                "name": name,
                "per_sample_uL": per,
                "samples": sample_count,
                "overage_pct": _overage_pct_from_row(row),
                "working_total_uL": prep_total,
                "take_volume_uL": take_volume,
                "prep_note": _col(row, "storage") or _col(row, "\u4fdd\u5b58"),
            }
        )
    return reagents


def _build_bom(text: str) -> list[dict[str, Any]]:
    rows = (
        _find_section_table(text, ("consumables",))
        or _find_section_table(text, ("\u8017\u6750\u6e05\u5355",))
        or _find_section_table(text, ("\u8017\u6750",))
    )
    bom: list[dict[str, Any]] = []
    for row in rows:
        item = _col(row, "consumable") or _col(row, "\u8017\u6750")
        if not item:
            continue
        spec = (
            _col(row, "specification")
            or _col(row, "model")
            or _col(row, "\u89c4\u683c")
            or _col(row, "\u578b\u53f7")
        )
        qty_cell = (
            _col(row, "minimum quantity")
            or _col(row, "quantity")
            or _col(row, "\u6700\u5c11\u6570\u91cf")
            or _col(row, "\u6570\u91cf")
        )
        # Combine name and specification when resolving the rendered labware image.
        bom.append(
            {
                "item": item,
                "spec": spec,
                "qty": _first_number(qty_cell),
                "unit": re.sub(r"[\d\s.]+", "", qty_cell) or "",
                "purpose": _col(row, "purpose") or _col(row, "\u7528\u9014"),
                "image_load_name": _image_load_name(f"{item} {spec}"),
            }
        )
    return bom


def _build_thaw_and_checklist(text: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract thawing and operator checks from the reagent pre-treatment list."""
    lines = text.splitlines()
    bullets: list[str] = []
    capture = False
    for line in lines:
        s = line.strip()
        if s.startswith("#"):
            capture = any(
                marker in s.casefold()
                for marker in (
                    "reagent pre-treatment",
                    "pretreatment",
                    "pre-treatment",
                    "\u8bd5\u5242\u9884\u5904\u7406",
                    "\u9884\u5904\u7406",
                )
            )
            continue
        if capture and s.startswith("-"):
            bullets.append(s.lstrip("- ").strip())

    thaw: list[dict[str, Any]] = []
    checklist: list[dict[str, Any]] = []
    for i, b in enumerate(bullets):
        lead = _first_number(re.search(r"(\d+)\s*min", b).group()) if re.search(r"\d+\s*min", b) else None
        if any(
            k in b.casefold()
            for k in (
                "thaw",
                "equilibrate",
                "remove from storage",
                "\u89e3\u51bb",
                "\u56de\u6e29",
                "\u53d6\u51fa",
            )
        ):
            thaw.append({"name": b, "method": b, "lead_time_min": int(lead) if lead else None})
        checklist.append(
            {
                "id": f"prep_{i}",
                "text": b,
                "category": "reagent pre-treatment",
                "required": True,
            }
        )
    return thaw, checklist


def _build_summary_spoken(
    reagents: list[dict[str, Any]], thaw: list[dict[str, Any]], protocol_name: str
) -> str:
    parts: list[str] = [f"Complete bench preparation before starting {protocol_name}:"]
    if thaw:
        first = thaw[0]["name"]
        parts.append(
            "1. Follow the thawing list, remove -20°C reagents in advance, "
            f"and equilibrate beads for 30 minutes ({first[:40]}…)."
        )
    if reagents:
        parts.append(
            f"2. Prepare {len(reagents)} working solutions according to the "
            "reagent table, including the specified overage."
        )
    parts.append(
        "3. Gather every listed tip, tube, and plate and verify the checklist "
        "before starting. Follow the device SOP for the loading layout."
    )
    return " ".join(parts)


def build_prep_manual(
    *,
    manual_sop_text: str,
    sample_count: int = 8,
    device_type: str = "prepall",
    protocol_name: str = "",
    locale: str = "en",
) -> dict[str, Any]:
    """Build the device-independent preparation-manual payload without raising."""
    try:
        reagents = _build_reagents(manual_sop_text, sample_count)
    except Exception:  # noqa: BLE001
        reagents = []
    try:
        bom = _build_bom(manual_sop_text)
    except Exception:  # noqa: BLE001
        bom = []
    try:
        thaw, checklist = _build_thaw_and_checklist(manual_sop_text)
    except Exception:  # noqa: BLE001
        thaw, checklist = [], []

    # Stage 2 determines deck and well loading; Stage 1 leaves both lists empty.
    summary = _build_summary_spoken(reagents, thaw, protocol_name or "this experiment")
    return {
        "schema_version": SCHEMA_VERSION,
        "protocol_name": protocol_name,
        "sample_count": sample_count,
        "device_type": device_type,
        "locale": locale,
        "reagents": reagents,
        "consumables_bom": bom,
        "thaw_list": thaw,
        "operator_checklist": checklist,
        "deck_loading": [],  # Populated only after the Stage 2 device SOP is confirmed.
        "well_loading": [],
        "deck_note": "See the Stage 2 device SOP for the exact deck layout and well loading.",
        "summary_spoken": summary,
    }


def render_prep_manual_md(pm: dict[str, Any]) -> str:
    """Render a printable operator preparation manual in Markdown."""
    out: list[str] = []
    out.append(f"# Operator Preparation Manual — {pm.get('protocol_name') or 'Experiment Setup'}")
    out.append("")
    if pm.get("sample_count") is not None:
        out.append(f"- Sample count: {pm.get('sample_count')}")
    out.append(f"- Target device: {pm.get('device_type')}")
    out.append("")
    if pm.get("summary_spoken"):
        out.append("## Preparation Summary")
        out.append("")
        out.append(str(pm["summary_spoken"]))
        out.append("")
    checklist = pm.get("operator_checklist") or []
    if checklist:
        out.append("## Pre-Run Checklist")
        out.append("")
        for c in checklist:
            out.append(f"- [ ] {c.get('text', '')}")
        out.append("")
    bom = pm.get("consumables_bom") or []
    if bom:
        out.append("## Consumables Bill of Materials")
        out.append("")
        out.append("| Consumable | Quantity | Purpose |")
        out.append("| --- | --- | --- |")
        for b in bom:
            qty = b.get("qty")
            out.append(f"| {b.get('item', '')} | {qty if qty is not None else ''} {b.get('unit', '')} | {b.get('purpose', '')} |")
        out.append("")
    reagents = pm.get("reagents") or []
    if reagents:
        out.append("## Reagent Working Solutions (Including Overage)")
        out.append("")
        out.append("| Reagent | Per sample (µL) | Overage | Total preparation volume (µL) | Volume to use (µL) | Notes |")
        out.append("| --- | --- | --- | --- | --- | --- |")
        for r in reagents:
            overage = (
                f"+{r.get('overage_pct')}%" if r.get("overage_pct") is not None else ""
            )
            out.append(
                f"| {r.get('name', '')} | {r.get('per_sample_uL') or ''} | "
                f"{overage} | {r.get('working_total_uL') or ''} | "
                f"{r.get('take_volume_uL') or ''} | {r.get('prep_note', '')} |"
            )
        out.append("")
    deck = pm.get("deck_loading") or []
    if deck or pm.get("deck_note"):
        out.append("## Deck Layout")
        out.append("")
        if pm.get("deck_note"):
            out.append(str(pm["deck_note"]))
            out.append("")
        if deck:
            out.append("| Lane/Slot | Code | Labware/Module | loadName | Contents/Purpose |")
            out.append("| --- | --- | --- | --- | --- |")
            for d in deck:
                if not isinstance(d, dict):
                    continue
                out.append(
                    f"| {d.get('slot') or d.get('position') or ''} | "
                    f"{d.get('code') or ''} | {d.get('labware_label') or ''} | "
                    f"{d.get('load_name') or ''} | {d.get('contents') or ''} |"
                )
            out.append("")
    well_loading = pm.get("well_loading") or []
    if well_loading:
        out.append("## Well Loading")
        out.append("")
        out.append("| Position/Code | Labware | Well | Reagent/Sample | Load volume (µL) |")
        out.append("| --- | --- | --- | --- | --- |")
        for group in well_loading:
            if not isinstance(group, dict):
                continue
            wells = group.get("wells") if isinstance(group.get("wells"), list) else []
            for cell in wells:
                if not isinstance(cell, dict):
                    continue
                out.append(
                    f"| {group.get('slot') or group.get('code') or ''} | "
                    f"{group.get('labware_label') or group.get('load_name') or ''} | "
                    f"{cell.get('well') or ''} | {cell.get('reagent') or ''} | "
                    f"{cell.get('volume_uL') or ''} |"
                )
        out.append("")
    return "\n".join(out)
