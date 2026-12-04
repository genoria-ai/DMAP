#!/usr/bin/env python3
"""Static preflight checks for Stage 3 AlphaTool code-design artifacts.

This validator reads only files. It does not import AlphaTool runtime modules,
connect to hardware, submit a protocol, or consume chat history.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


STAGE = "stage3_device_sop_to_script"

MODULE_NAMES = {
    "heaterShakerModuleV1",
    "magneticModuleV2",
    "temperatureModuleV2",
    "thermocyclerModuleV2",
    "transportModuleSenderV1",
    "transportModuleReceiverV1",
}
PIPETTE_NAMES = {"p200_single", "p200_multi", "p1000_single"}
ADAPTER_NAMES = {
    "mgi_96_pcr_adapter",
    "mgi_universal_solid_adapter",
    "mgi_universal_solid_low_adapter",
    "mgi_universal_hollow_adapter",
    "mgi_universal_flat_adapter",
    "mgi_universal_flat_heater_shaker_adapter",
    "mdk_pcrPlate_plateAdapter_general",
    "mdk_fix_solid_elevatedBlock_h16",
    "mdk_fix_solid_elevatedBlock_h32",
    "mdk_fix_solid_elevatedBlock_h91",
    "mdk_fix_hollow_elevatedBlock_h91",
}
LABWARE_NAMES = {
    *ADAPTER_NAMES,
    "mdk_84_aluminumBlock_12x1.5ml_72x200ul",
    "mdk_56_aluminumblock_24x1.5ml_32x200ul",
    "mdk_26_aluminumBlock_24x1.5ml_2x50ml",
    "mdk_24_well_aluminumBlock_24x1.5ml_screwcap",
    "mdk_24_aluminumBlock_24x1.5ml_screwcap",
    "mdk_24_aluminumBlock_24x2ml_snapcap",
    "mdk_24_aluminumblock_5ml",
    "biorad_96_wellplate_200ul_pcr",
    "corning_96_wellplate_200ul_pcr",
    "gsbio_96_wellplate_100ul",
    "gsbio_96_wellplate_200ul",
    "sangon_384_wellplate_40ul",
    "mgi_96_wellplate_2.2ml_deep",
    "mgi_96_wellplate_1.3ml_deep",
    "mdk_96_filtertiprack_50ul",
    "mdk_96_filtertiprack_50ul_black",
    "mdk_96_filtertiprack_200ul",
    "mdk_96_filtertiprack_200ul_black",
    "mdk_96_filtertiprack_1000ul",
    "mdk_96_filtertiprack_1000ul_black",
    "mgi_96_filtertiprack_200ul",
    "mgi_4_reservoir_45ml",
    "mgi_8_reservoir_22ml",
    "mgi_12_reservoir_15ml",
    "mgi_12_reservoir_22ml",
    "mgi_8_generic_pcr_strip_200ul",
}
TIPRACK_NAMES = {
    "mdk_96_filtertiprack_50ul",
    "mdk_96_filtertiprack_50ul_black",
    "mdk_96_filtertiprack_200ul",
    "mdk_96_filtertiprack_200ul_black",
    "mdk_96_filtertiprack_1000ul",
    "mdk_96_filtertiprack_1000ul_black",
    "mgi_96_filtertiprack_200ul",
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _finding(title: str, description: str, *, severity: str = "major") -> dict[str, Any]:
    return {
        "severity": severity,
        "title": title,
        "description": description,
        "evidence": [],
        "required_fix": description,
    }


def _result(name: str, findings: list[dict[str, Any]], summary: str) -> dict[str, Any]:
    return {
        "name": name,
        "status": "pass" if not findings else "fail",
        "command": [],
        "exit_code": 0 if not findings else 1,
        "summary": summary,
        "findings": findings,
    }


def _aggregate_status(checks: list[dict[str, Any]]) -> str:
    statuses = {str(check.get("status")) for check in checks}
    if "error" in statuses:
        return "error"
    if "fail" in statuses:
        return "fail"
    if "warn" in statuses:
        return "warn"
    if statuses == {"skipped"}:
        return "skipped"
    return "pass"


def _slot_values(item: dict[str, Any]) -> list[int]:
    raw = item.get("slots", item.get("slot"))
    if raw is None:
        return []
    if isinstance(raw, int):
        return [raw]
    if isinstance(raw, list):
        values: list[int] = []
        for entry in raw:
            values.extend(_slot_values({"slot": entry}))
        return values
    text = str(raw).strip()
    if "+" in text:
        return [int(part) for part in text.split("+") if part.strip()]
    if "-" in text:
        start, end = [int(part) for part in text.split("-", maxsplit=1)]
        return list(range(start, end + 1))
    return [int(text)]


def _skip_result(name: str, summary: str) -> dict[str, Any]:
    """Return a passing floor-gated result with an explanatory summary.

    New checks use this path when a ledger, field, or geometry source is absent.
    Missing optional data must not fail the preflight. Keeping the status as
    ``pass`` avoids changing aggregate status or creating a repair finding.
    """
    return _result(name, [], summary)


def _load_alphatool_well_capacities() -> dict[str, dict[str, float]]:
    """Read ``{loadName: {well: totalLiquidVolume}}`` from the vendor wheel.

    Paths are relative to this scripts directory and wildcard the wheel version.
    Return an empty mapping when no geometry can be read so callers can apply the
    floor gate without reporting an error.
    """
    capacities: dict[str, dict[str, float]] = {}
    base = Path(__file__).parent
    pattern = "vendor/.wheel/mgi_alphatool-*/mgi_alphatool/data/labware/*.json"
    for geometry_path in base.glob(pattern):
        try:
            payload = _load_json(geometry_path)
        except Exception:
            continue
        if not isinstance(payload, dict):
            continue
        load_name = (
            (payload.get("parameters") or {}).get("loadName")
            if isinstance(payload.get("parameters"), dict)
            else None
        )
        if not load_name:
            load_name = geometry_path.stem
        wells = payload.get("wells")
        if not isinstance(wells, dict):
            continue
        per_well: dict[str, float] = {}
        for well_name, well in wells.items():
            if not isinstance(well, dict):
                continue
            capacity = well.get("totalLiquidVolume")
            if isinstance(capacity, (int, float)):
                per_well[str(well_name)] = float(capacity)
        if per_well:
            capacities[str(load_name)] = per_well
    return capacities


def _alphatool_safe_well_capacity(total_liquid_volume: float) -> float:
    """Apply a 10% headroom and 5 uL dead-volume safety margin."""
    return total_liquid_volume * 0.9 - 5.0


def _deck_items(path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    findings: list[dict[str, Any]] = []
    if not path.exists():
        return [], [_finding("Missing deck layout", f"{path.name} is required")]
    try:
        payload = _load_json(path)
    except Exception as exc:
        return [], [_finding("Invalid deck layout JSON", str(exc))]
    items = payload.get("items") if isinstance(payload, dict) else payload
    if not isinstance(items, list) or not items:
        findings.append(_finding("Deck layout is empty", "deck_layout must contain items"))
        return [], findings
    return [item for item in items if isinstance(item, dict)], findings


def _check_deck_slots(deck_layout: Path) -> dict[str, Any]:
    if not deck_layout.exists():
        return _skip_result(
            "deck_slot_static_check",
            "deck_layout.json not provided; deck slot check skipped (B21 floor-gate).",
        )
    items, findings = _deck_items(deck_layout)
    occupied: dict[int, str] = {}
    for index, item in enumerate(items):
        try:
            slots = _slot_values(item)
        except Exception as exc:
            findings.append(_finding("Invalid slot value", f"item {index}: {exc}"))
            continue
        if not slots:
            findings.append(_finding("Missing slot", f"item {index} does not declare a slot"))
            continue
        for slot in slots:
            if slot < 1 or slot > 12:
                findings.append(_finding("Slot outside deck range", f"slot {slot} is not in 1..12"))
            if slot in occupied:
                findings.append(
                    _finding(
                        "Duplicate deck slot",
                        f"slot {slot} is used by both {occupied[slot]} and item {index}",
                    )
                )
            occupied[slot] = f"item {index}"
    if 12 not in occupied:
        findings.append(_finding("Missing fixed waste slot", "slot 12 must be represented"))
    return _result(
        "deck_slot_static_check",
        findings,
        "Deck slots are unique, in range, and include the fixed waste slot.",
    )


def _check_labware(deck_layout: Path) -> dict[str, Any]:
    if not deck_layout.exists():
        return _skip_result(
            "labware_static_check",
            "deck_layout.json not provided; labware check skipped (B21 floor-gate).",
        )
    items, findings = _deck_items(deck_layout)
    for index, item in enumerate(items):
        labware = item.get("labware_name") or item.get("labware")
        adapter = item.get("adapter_name") or item.get("adapter")
        if labware and str(labware) not in LABWARE_NAMES:
            findings.append(_finding("Unknown labware", f"item {index}: {labware}"))
        if adapter and str(adapter) not in ADAPTER_NAMES:
            findings.append(_finding("Unknown adapter", f"item {index}: {adapter}"))
        if labware and "tiprack" in str(labware).lower() and str(labware) not in TIPRACK_NAMES:
            findings.append(_finding("Unknown tiprack", f"item {index}: {labware}"))
    return _result(
        "labware_static_check",
        findings,
        "Deck labware, adapters, and tipracks use known AlphaTool names.",
    )


def _check_modules(deck_layout: Path) -> dict[str, Any]:
    if not deck_layout.exists():
        return _skip_result(
            "module_static_check",
            "deck_layout.json not provided; module check skipped (B21 floor-gate).",
        )
    items, findings = _deck_items(deck_layout)
    for index, item in enumerate(items):
        module = item.get("module_name") or item.get("module")
        if not module:
            continue
        try:
            slots = set(_slot_values(item))
        except Exception as exc:
            findings.append(_finding("Invalid module slot", f"item {index}: {exc}"))
            continue
        if str(module) not in MODULE_NAMES:
            findings.append(_finding("Unknown module", f"item {index}: {module}"))
            continue
        if module == "thermocyclerModuleV2":
            if slots != {9, 10}:
                findings.append(
                    _finding(
                        "Thermocycler slot mismatch",
                        "thermocyclerModuleV2 must occupy slots 9 and 10",
                    )
                )
        elif slots & {6, 7}:
            findings.append(
                _finding("Forbidden module slot", "slots 6 and 7 cannot host modules")
            )
    return _result(
        "module_static_check",
        findings,
        "Modules use known names and satisfy reserved slot constraints.",
    )


def _check_tips(path: Path) -> dict[str, Any]:
    findings: list[dict[str, Any]] = []
    if not path.exists():
        return _skip_result(
            "tip_static_check",
            "tip_ledger.json not provided; tip check skipped (B21 floor-gate).",
        )
    try:
        payload = _load_json(path)
    except Exception as exc:
        return _result("tip_static_check", [_finding("Invalid tip ledger JSON", str(exc))], "")
    rows = payload.get("per_rack", []) if isinstance(payload, dict) else []
    if not isinstance(rows, list) or not rows:
        findings.append(_finding("Missing tip rows", "tip_ledger.per_rack must be non-empty"))
        rows = []
    events_total = 0
    physical_total = 0
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            findings.append(_finding("Invalid tip row", f"row {index} is not an object"))
            continue
        tiprack = str(row.get("tiprack_name") or "")
        pipette_mode = str(row.get("pipette_mode") or "")
        pick_up_events = int(row.get("pick_up_events") or 0)
        physical_tip_count = int(row.get("physical_tip_count") or 0)
        events_total += pick_up_events
        physical_total += physical_tip_count
        if tiprack not in TIPRACK_NAMES:
            findings.append(_finding("Unknown tiprack", f"row {index}: {tiprack}"))
        if pipette_mode not in PIPETTE_NAMES:
            findings.append(_finding("Unknown pipette mode", f"row {index}: {pipette_mode}"))
        minimum = pick_up_events * 8 if pipette_mode == "p200_multi" else pick_up_events
        if physical_tip_count < minimum:
            findings.append(
                _finding(
                    "Insufficient physical tips",
                    f"row {index}: physical_tip_count {physical_tip_count} < required {minimum}",
                )
            )
    declared_events = int(payload.get("pick_up_events") or 0)
    declared_physical = int(payload.get("physical_tip_count") or 0)
    available_tips = int(payload.get("available_tips") or 0)
    if rows and declared_events != events_total:
        findings.append(_finding("Tip event total mismatch", "pick_up_events must equal per_rack total"))
    if rows and declared_physical != physical_total:
        findings.append(_finding("Physical tip total mismatch", "physical_tip_count must equal per_rack total"))
    if declared_physical > available_tips:
        findings.append(_finding("Tip capacity exceeded", "physical_tip_count cannot exceed available_tips"))
    return _result(
        "tip_static_check",
        findings,
        "Tip ledger totals, pipette modes, and rack names are consistent.",
    )


def _check_liquids(path: Path) -> dict[str, Any]:
    findings: list[dict[str, Any]] = []
    if not path.exists():
        return _skip_result(
            "volume_static_check",
            "liquid_ledger.json not provided; volume check skipped (B21 floor-gate).",
        )
    try:
        payload = _load_json(path)
    except Exception as exc:
        return _result("volume_static_check", [_finding("Invalid liquid ledger JSON", str(exc))], "")
    liquids = payload.get("liquids") or payload.get("sources") or []
    if not isinstance(liquids, list) or not liquids:
        findings.append(_finding("Missing liquid rows", "liquid_ledger must contain liquids"))
        liquids = []
    for index, liquid in enumerate(liquids):
        if not isinstance(liquid, dict):
            findings.append(_finding("Invalid liquid row", f"row {index} is not an object"))
            continue
        carrier = liquid.get("carrier_labware_name")
        if carrier and str(carrier) not in LABWARE_NAMES:
            findings.append(_finding("Unknown carrier labware", f"row {index}: {carrier}"))
        final_load = float(liquid.get("final_load_ul") or 0)
        theoretical = float(liquid.get("theoretical_use_ul") or 0)
        loss = float(liquid.get("transfer_loss_ul") or 0)
        if final_load <= 0:
            findings.append(_finding("Invalid final load", f"row {index}: final_load_ul must be positive"))
        if final_load < theoretical + loss:
            findings.append(
                _finding(
                    "Insufficient liquid load",
                    f"row {index}: final_load_ul is lower than theoretical_use_ul + transfer_loss_ul",
                )
            )
    return _result(
        "volume_static_check",
        findings,
        "Liquid ledger volumes are positive and cover declared transfer losses.",
    )


def _check_flow_rates(script_path: Path) -> dict[str, Any]:
    findings: list[dict[str, Any]] = []
    if not script_path.exists():
        return _result("flow_rate_static_check", [_finding("Missing script", f"{script_path.name} is required")], "")
    text = script_path.read_text(encoding="utf-8")
    # The left boundary makes a bare ``rate=`` count only when it is not part
    # of an identifier. This avoids reading the suffix of ``pre_aspirate=0`` or
    # ``delay_after_aspirate=0`` as a zero flow rate. Explicit ``flow_rate``,
    # ``aspirate_flow_rate``, and ``dispense_flow_rate`` fields still match, and
    # a genuine ``flow_rate=0`` remains blocking.
    matches = re.findall(
        r"(?:flow_rate|(?<![A-Za-z_])rate)\s*=\s*([-+]?\d+(?:\.\d+)?)", text
    )
    for value in matches:
        rate = float(value)
        if rate <= 0:
            findings.append(_finding("Invalid flow rate", f"flow rate {rate:g} must be positive"))
        elif rate > 1000:
            findings.append(_finding("Suspicious flow rate", f"flow rate {rate:g} exceeds static limit"))
    summary = (
        "Explicit flow-rate values are positive."
        if matches
        else "No explicit flow-rate override found; static preflight accepts SDK defaults."
    )
    return _result("flow_rate_static_check", findings, summary)


def _check_pickup_tip_order(script_path: Path) -> dict[str, Any]:
    """Enforce fatal rubric P4-A10: bottom-to-top pick-up in ``mgi.init()``.

    Picking tips from H toward A keeps inactive followers on an eight-channel
    assembly from sweeping across protruding unused tips in the same column.
    The SDK default, ``top_to_bottom``, therefore presents a physical collision
    risk even when the script runs and exports successfully. An explicit
    ``bottom_to_top`` passes; a missing setting or ``top_to_bottom`` fails.
    """
    findings: list[dict[str, Any]] = []
    if not script_path.exists():
        return _result(
            "pickup_tip_order_check",
            [_finding("Missing script", f"{script_path.name} is required")],
            "",
        )
    text = script_path.read_text(encoding="utf-8")
    # Apply this check only to an AlphaTool artifact that calls mgi.init().
    if "mgi.init" not in text:
        return _result(
            "pickup_tip_order_check",
            [],
            "Script does not call mgi.init(); pick-up tip order check skipped.",
        )
    has_bottom = re.search(r"pick_up_tip_order\s*=\s*['\"]bottom_to_top['\"]", text) is not None
    has_top = re.search(r"pick_up_tip_order\s*=\s*['\"]top_to_bottom['\"]", text) is not None
    if has_top:
        findings.append(
            _finding(
                "Wrong pick-up tip order",
                "mgi.init() sets pick_up_tip_order='top_to_bottom'. AlphaTool "
                "requires 'bottom_to_top' (H toward A) so inactive followers on "
                "the eight-channel assembly do not sweep across protruding unused "
                "tips in the same column. Set pick_up_tip_order='bottom_to_top'.",
                severity="fatal",
            )
        )
    elif not has_bottom:
        findings.append(
            _finding(
                "Missing pick-up tip order",
                "mgi.init() does not explicitly set pick_up_tip_order='bottom_to_top'. "
                "The SDK default, 'top_to_bottom', creates a physical collision risk. "
                "Add pick_up_tip_order='bottom_to_top' to mgi.init(...).",
                severity="fatal",
            )
        )
    return _result(
        "pickup_tip_order_check",
        findings,
        "Script sets pick_up_tip_order='bottom_to_top' to avoid same-column tip collisions.",
    )


def _check_explicit_tiprack_assignment(script_path: Path) -> dict[str, Any]:
    """Reject ``tiprack=None`` only for calls that can pick up a tip.

    AlphaTool permits ``tiprack=None`` in a function signature default and in a
    call with ``use_new_tip="never"``, where an already-held tip is reused. The
    former line-based check rejected both legitimate forms, including multiline
    calls. AST inspection instead evaluates keywords on the same ``Call`` node:
    literal ``never`` is exempt, while another value, no value, or a non-literal
    remains conservatively fatal. Function defaults are not call keywords and
    are naturally excluded. AST ownership also handles multiline and nested
    calls without regular-expression false positives.
    """
    findings: list[dict[str, Any]] = []
    if not script_path.exists():
        return _result(
            "explicit_tiprack_assignment_check",
            [_finding("Missing script", f"{script_path.name} is required")],
            "",
        )
    text = script_path.read_text(encoding="utf-8")
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        # A malformed or null-byte source cannot run. Fall back to reporting
        # every literal occurrence; ast.parse raises ValueError for null bytes.
        for line_no, line in enumerate(text.splitlines(), 1):
            if re.search(r"\btiprack\s*=\s*None\b", line):
                findings.append(
                    _finding(
                        "Forbidden tiprack=None",
                        f"line {line_no}: script failed to parse; tiprack=None cannot be "
                        "statically confirmed as no-pickup reuse. Specify a concrete tiprack.",
                        severity="fatal",
                    )
                )
        return _result("explicit_tiprack_assignment_check", findings, "")

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        tiprack_kw = next(
            (
                kw
                for kw in node.keywords
                if kw.arg == "tiprack"
                and isinstance(kw.value, ast.Constant)
                and kw.value.value is None
            ),
            None,
        )
        if tiprack_kw is None:
            continue
        use_new_tip = next(
            (kw.value for kw in node.keywords if kw.arg == "use_new_tip"), None
        )
        is_no_pickup_reuse = (
            isinstance(use_new_tip, ast.Constant)
            and use_new_tip.value == "never"
        )
        if is_no_pickup_reuse:
            continue  # Reuses the held tip, so this call performs no pick-up.
        line_no = getattr(tiprack_kw.value, "lineno", getattr(node, "lineno", 0))
        findings.append(
            _finding(
                "Forbidden tiprack=None",
                f"line {line_no}: tiprack=None is valid only when reusing an "
                "already-held tip with use_new_tip=\"never\". A pick-up action "
                "must identify a concrete tiprack well or column so tip consumption "
                "can be audited statically.",
                severity="fatal",
            )
        )
    return _result(
        "explicit_tiprack_assignment_check",
        findings,
        "tiprack=None appears only in no-pickup reuse calls with "
        "use_new_tip=\"never\" or in function defaults; every pick-up action "
        "identifies a concrete tiprack.",
    )


# ---------------------------------------------------------------------------
# PR-12: floor-gated static ledger consistency and well-geometry checks.
# These cover structure, consistency, volume conservation, and physical well
# capacity. Formula scaling by reaction count and per-reaction molarity remain
# the responsibility of independent agentic review against the source protocol.
# ---------------------------------------------------------------------------


def _check_deck_collisions(deck_layout: Path) -> dict[str, Any]:
    """Check expanded deck occupancy and adapter/carrier placement semantics.

    A thermocycler occupies slots 9 and 10, so another item cannot use either.
    An adapter and its carrier labware belong in the same item and slot. A module
    and its loaded labware in one item are not a collision; only distinct items
    claiming the same physical slot conflict. Missing or empty data is floor-gated.
    """
    if not deck_layout.exists():
        return _skip_result(
            "deck_collision_check",
            "deck_layout.json not provided; deck collision check skipped.",
        )
    items, deck_findings = _deck_items(deck_layout)
    if deck_findings or not items:
        # _check_deck_slots owns structural findings; this check cannot proceed.
        return _skip_result(
            "deck_collision_check",
            "deck_layout has no usable items; deck collision check skipped.",
        )
    findings: list[dict[str, Any]] = []
    # Record the item occupying each physical slot; one multi-slot item is valid.
    occupied: dict[int, int] = {}
    for index, item in enumerate(items):
        module = item.get("module_name") or item.get("module")
        adapter = item.get("adapter_name") or item.get("adapter")
        try:
            slots = _slot_values(item)
        except Exception:
            # _check_deck_slots reports malformed slot data; do not duplicate it.
            continue
        if adapter and not (item.get("labware_name") or item.get("labware")):
            findings.append(
                _finding(
                    "Adapter without carrier labware",
                    f"item {index}: adapter {adapter} is declared in a slot without "
                    "carrier labware. The adapter and carrier labware must share "
                    "one item and slot.",
                )
            )
        for slot in slots:
            prior = occupied.get(slot)
            if prior is not None and prior != index:
                prior_module = (
                    items[prior].get("module_name") or items[prior].get("module")
                )
                detail = (
                    f"slot {slot} is already occupied by item {prior}"
                    + (f" (module {prior_module})" if prior_module else "")
                    + f" and is also claimed by item {index}"
                    + (f" (module {module})" if module else "")
                    + ". Slots 9 and 10 cannot host other labware while occupied "
                    "by the thermocycler."
                )
                findings.append(_finding("Deck slot collision", detail))
            occupied[slot] = index
    return _result(
        "deck_collision_check",
        findings,
        "Deck slot occupancy is collision-free; thermocycler 9+10 and adapter/labware slots are consistent.",
    )


def _check_tip_consumption_consistency(tip_ledger: Path, liquid_ledger: Path) -> dict[str, Any]:
    """Compare declared transfer counts with the tip pick-up lower bound.

    When both ledgers expose the relevant counts, total transfers must not exceed
    ``pick_up_events`` because each transfer needs at least one pick-up. Missing
    files or fields are floor-gated.
    """
    if not tip_ledger.exists() or not liquid_ledger.exists():
        return _skip_result(
            "tip_consumption_consistency_check",
            "tip_ledger or liquid_ledger not provided; tip-consumption consistency check skipped.",
        )
    try:
        tip_payload = _load_json(tip_ledger)
        liquid_payload = _load_json(liquid_ledger)
    except Exception:
        return _skip_result(
            "tip_consumption_consistency_check",
            "tip/liquid ledger not readable as JSON; tip-consumption consistency check skipped.",
        )
    pick_up_events = (
        tip_payload.get("pick_up_events") if isinstance(tip_payload, dict) else None
    )
    if not isinstance(pick_up_events, (int, float)):
        return _skip_result(
            "tip_consumption_consistency_check",
            "tip_ledger has no pick_up_events; tip-consumption consistency check skipped.",
        )
    liquids = (
        liquid_payload.get("liquids") or liquid_payload.get("sources") or []
        if isinstance(liquid_payload, dict)
        else []
    )
    transfer_total = 0
    saw_count_field = False
    for liquid in liquids:
        if not isinstance(liquid, dict):
            continue
        count = None
        for key in ("transfer_count", "transfers", "aspirate_count", "aspirations"):
            if isinstance(liquid.get(key), (int, float)):
                count = liquid.get(key)
                break
        if count is not None:
            saw_count_field = True
            transfer_total += int(count)
    if not saw_count_field:
        return _skip_result(
            "tip_consumption_consistency_check",
            "liquid_ledger declares no transfer/aspirate counts; tip-consumption consistency check skipped.",
        )
    findings: list[dict[str, Any]] = []
    if transfer_total > int(pick_up_events):
        findings.append(
            _finding(
                "Tip consumption below transfer demand",
                f"liquid_ledger declares {transfer_total} transfers, exceeding "
                f"tip_ledger pick_up_events={int(pick_up_events)}. Each transfer "
                "requires at least one tip pick-up, so the event count is insufficient.",
            )
        )
    return _result(
        "tip_consumption_consistency_check",
        findings,
        "Declared transfer count does not exceed the lower bound of tip pick-up events.",
    )


def _check_volume_conservation(liquid_ledger: Path) -> dict[str, Any]:
    """Check conservation for per-target dispense declarations.

    When ``dispense_targets`` and ``per_target_ul`` exist, ``theoretical_use_ul``
    must cover their product. Missing files or fields are floor-gated. This check
    detects dispensing more than was prepared; it cannot detect an overall scale
    error from omitting a reaction-count multiplier, which agentic review owns.
    """
    if not liquid_ledger.exists():
        return _skip_result(
            "volume_conservation_check",
            "liquid_ledger not provided; volume conservation check skipped.",
        )
    try:
        payload = _load_json(liquid_ledger)
    except Exception:
        return _skip_result(
            "volume_conservation_check",
            "liquid_ledger not readable as JSON; volume conservation check skipped.",
        )
    liquids = (
        payload.get("liquids") or payload.get("sources") or []
        if isinstance(payload, dict)
        else []
    )
    findings: list[dict[str, Any]] = []
    checked = 0
    for index, liquid in enumerate(liquids):
        if not isinstance(liquid, dict):
            continue
        per_target = liquid.get("per_target_ul")
        targets = liquid.get("dispense_targets")
        if not isinstance(per_target, (int, float)):
            continue
        if isinstance(targets, list):
            target_count = len(targets)
        elif isinstance(targets, (int, float)):
            target_count = int(targets)
        else:
            continue
        theoretical = liquid.get("theoretical_use_ul")
        if not isinstance(theoretical, (int, float)):
            continue
        checked += 1
        dispensed_total = float(per_target) * target_count
        if float(theoretical) + 1e-6 < dispensed_total:
            findings.append(
                _finding(
                    "Volume not conserved",
                    f"row {index}: theoretical_use_ul {theoretical} < per_target_ul {per_target} "
                    f"x target_count {target_count} = {dispensed_total:g}. The prepared "
                    "volume does not cover the declared dispense total.",
                )
            )
    if checked == 0:
        return _skip_result(
            "volume_conservation_check",
            "liquid_ledger declares no per_target_ul/dispense_targets; volume conservation check skipped.",
        )
    return _result(
        "volume_conservation_check",
        findings,
        "Configured volume covers the declared per-target dispense total (volume conserved).",
    )


def _check_well_overflow(liquid_ledger: Path) -> dict[str, Any]:
    """Check final source loads against conservative physical well capacity.

    Resolve ``source_position``, ``carrier_labware_name``, and ``final_load_ul``
    through the vendor geometry, then fail loads above
    ``totalLiquidVolume * 0.9 - 5``. Rows without resolvable geometry or a source
    position are skipped; an entirely unresolvable or missing ledger is floor-gated.
    """
    if not liquid_ledger.exists():
        return _skip_result(
            "well_overflow_check",
            "liquid_ledger not provided; well overflow check skipped.",
        )
    try:
        payload = _load_json(liquid_ledger)
    except Exception:
        return _skip_result(
            "well_overflow_check",
            "liquid_ledger not readable as JSON; well overflow check skipped.",
        )
    capacities = _load_alphatool_well_capacities()
    if not capacities:
        return _skip_result(
            "well_overflow_check",
            "AlphaTool labware geometry not found in vendor wheel; well overflow check skipped.",
        )
    liquids = (
        payload.get("liquids") or payload.get("sources") or []
        if isinstance(payload, dict)
        else []
    )
    findings: list[dict[str, Any]] = []
    checked = 0
    for index, liquid in enumerate(liquids):
        if not isinstance(liquid, dict):
            continue
        carrier = liquid.get("carrier_labware_name")
        source_position = liquid.get("source_position")
        final_load = liquid.get("final_load_ul")
        if not carrier or not source_position or not isinstance(final_load, (int, float)):
            # This row has no resolvable carrier geometry or source position.
            continue
        per_well = capacities.get(str(carrier))
        if not per_well:
            continue
        capacity = per_well.get(str(source_position))
        if capacity is None:
            continue
        checked += 1
        safe_cap = _alphatool_safe_well_capacity(capacity)
        if float(final_load) > safe_cap:
            findings.append(
                _finding(
                    "Well overflow risk",
                    f"row {index}: final_load_ul {final_load} > safe capacity {safe_cap:g} "
                    f"(carrier {carrier} well {source_position} totalLiquidVolume {capacity:g}, "
                    "including 10% headroom and 5 uL dead volume). This well would overflow.",
                )
            )
    if checked == 0:
        return _skip_result(
            "well_overflow_check",
            "No liquid row resolved to a known carrier well geometry; well overflow check skipped.",
        )
    return _result(
        "well_overflow_check",
        findings,
        "All resolvable well loads stay within physical capacity (with safety margin).",
    )


def _check_reserved_slots(deck_layout: Path) -> dict[str, Any]:
    """Reserve slot 12 for fixed waste and reject modules in that slot.

    Missing or empty deck data is floor-gated. Waste-purpose labware in slot 12
    is valid because it represents waste collection; only a module conflicts
    with the fixed waste bin.
    """
    if not deck_layout.exists():
        return _skip_result(
            "reserved_slot_check",
            "deck_layout.json not provided; reserved slot check skipped.",
        )
    items, deck_findings = _deck_items(deck_layout)
    if deck_findings or not items:
        return _skip_result(
            "reserved_slot_check",
            "deck_layout has no usable items; reserved slot check skipped.",
        )
    findings: list[dict[str, Any]] = []
    for index, item in enumerate(items):
        module = item.get("module_name") or item.get("module")
        if not module:
            continue
        try:
            slots = set(_slot_values(item))
        except Exception:
            continue
        if 12 in slots:
            findings.append(
                _finding(
                    "Module on reserved waste slot",
                    f"item {index}: module {module} occupies slot 12, which is "
                    "reserved for fixed waste and cannot host a module.",
                )
            )
    return _result(
        "reserved_slot_check",
        findings,
        "Reserved slot 12 (fixed waste) hosts no module.",
    )


def _check_output_protocol(path: Path) -> dict[str, Any]:
    findings: list[dict[str, Any]] = []
    if not path.exists():
        return _result("output_protocol_schema_check", [_finding("Missing output protocol", f"{path.name} is required")], "")
    try:
        payload = _load_json(path)
    except Exception as exc:
        return _result("output_protocol_schema_check", [_finding("Invalid output_protocol JSON", str(exc))], "")
    if not isinstance(payload, (dict, list)):
        findings.append(_finding("Invalid output_protocol schema", "top-level JSON must be object or list"))
    if isinstance(payload, dict) and not payload:
        findings.append(_finding("Empty output_protocol", "output_protocol.json must not be an empty object"))
    return _result(
        "output_protocol_schema_check",
        findings,
        "output_protocol.json is valid non-empty JSON.",
    )


def _check_handoff_schema(path: Path) -> dict[str, Any]:
    findings: list[dict[str, Any]] = []
    if not path.exists():
        return _result("stage_handoff_schema_check", [_finding("Missing automation handoff", f"{path.name} is required")], "")
    try:
        payload = _load_json(path)
    except Exception as exc:
        return _result("stage_handoff_schema_check", [_finding("Invalid handoff JSON", str(exc))], "")
    for key in ("stage", "slot_layout", "tip_summary", "deck_layout", "liquid_ledger"):
        if key not in payload:
            findings.append(_finding("Missing handoff key", f"automation_handoff.json missing {key}"))
    return _result(
        "stage_handoff_schema_check",
        findings,
        "automation_handoff.json exposes the artifact paths needed by isolated review.",
    )


def _workflow_id(workspace: Path, context_path: Path, handoff_path: Path, override: str) -> str:
    if override:
        return override
    for path in (context_path, handoff_path):
        if not path.exists():
            continue
        try:
            payload = _load_json(path)
        except Exception:
            continue
        workflow_id = payload.get("workflow_id")
        if workflow_id:
            return str(workflow_id)
    return f"workflow_{workspace.name or 'stage3'}"


def main() -> None:
    parser = argparse.ArgumentParser(description="Run static Stage 3 preflight checks")
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--script", default="")
    parser.add_argument("--output-json", default="")
    parser.add_argument("--handoff", default="")
    parser.add_argument("--context", default="")
    parser.add_argument("--deck-layout", default="")
    parser.add_argument("--tip-ledger", default="")
    parser.add_argument("--liquid-ledger", default="")
    parser.add_argument("--report", default="")
    parser.add_argument("--workflow-id", default="")
    args = parser.parse_args()

    workspace = Path(args.workspace).resolve()
    script_path = Path(args.script).resolve() if args.script else workspace / "alphatool.py"
    output_json = Path(args.output_json).resolve() if args.output_json else workspace / "output_protocol.json"
    handoff_path = Path(args.handoff).resolve() if args.handoff else workspace / "automation_handoff.json"
    context_path = Path(args.context).resolve() if args.context else workspace / "experiment_context.json"
    deck_layout = Path(args.deck_layout).resolve() if args.deck_layout else workspace / "deck_layout.json"
    tip_ledger = Path(args.tip_ledger).resolve() if args.tip_ledger else workspace / "tip_ledger.json"
    liquid_ledger = Path(args.liquid_ledger).resolve() if args.liquid_ledger else workspace / "liquid_ledger.json"
    report_path = Path(args.report).resolve() if args.report else workspace / "static_preflight_report.json"

    checks = [
        _check_deck_slots(deck_layout),
        _check_labware(deck_layout),
        _check_modules(deck_layout),
        _check_tips(tip_ledger),
        _check_liquids(liquid_ledger),
        _check_flow_rates(script_path),
        _check_pickup_tip_order(script_path),
        _check_explicit_tiprack_assignment(script_path),
        _check_deck_collisions(deck_layout),
        _check_tip_consumption_consistency(tip_ledger, liquid_ledger),
        _check_volume_conservation(liquid_ledger),
        _check_well_overflow(liquid_ledger),
        _check_reserved_slots(deck_layout),
        _check_output_protocol(output_json),
        _check_handoff_schema(handoff_path),
    ]
    status = _aggregate_status(checks)
    workflow_id = _workflow_id(workspace, context_path, handoff_path, args.workflow_id)
    preflight_digest = hashlib.sha256(
        f"{workflow_id}:{report_path}".encode("utf-8")
    ).hexdigest()[:16]
    preflight_result = {
        "preflight_id": f"preflight_{preflight_digest}",
        "workflow_id": workflow_id,
        "stage": STAGE,
        "status": status,
        "checks": checks,
        "report_artifact": {
            "path": str(report_path),
            "role": "preflight_report",
            "stage": STAGE,
            "required": True,
            "media_type": "application/json",
        },
        "summary": (
            "Static preflight passed."
            if status == "pass"
            else "Static preflight found blocking issues."
        ),
        "created_at": _utc_now(),
    }
    report = {
        "schema_version": "code_design.static_preflight_report.v1",
        "preflight_result": preflight_result,
        "inputs": {
            "script": str(script_path),
            "output_protocol": str(output_json),
            "automation_handoff": str(handoff_path),
            "deck_layout": str(deck_layout),
            "tip_ledger": str(tip_ledger),
            "liquid_ledger": str(liquid_ledger),
        },
        "device_runtime_invoked": False,
    }
    _write_json(report_path, report)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    sys.exit(0 if status in {"pass", "warn"} else 1)


if __name__ == "__main__":
    main()
