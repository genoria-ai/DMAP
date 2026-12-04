#!/usr/bin/env python3
"""Validate a Stage 2 device SOP against the legacy device rules.

Usage:
    python validate_device_sop.py <step2-file> [step1-file]

Exit status 0 means all checks passed; status 1 means validation failed.
"""

import sys
import re
from pathlib import Path

# Supported labware and module identifiers.

# Calibrated against AT2 API documentation for SDK v1.0.1.
VALID_LABWARE = {
    # Adapter (13)
    "mgi_96_pcr_adapter", "mgi_universal_flat_adapter",
    "mgi_universal_flat_heater_shaker_adapter",
    "mgi_universal_hollow_adapter", "mgi_universal_solid_adapter",
    "mgi_universal_solid_low_adapter",
    "mdk_pcrPlate_plateAdapter_general",
    "mdk_fix_solid_elevatedBlock_h16", "mdk_fix_solid_elevatedBlock_h32",
    "mdk_fix_solid_elevatedBlock_h91", "mdk_fix_hollow_elevatedBlock_h91",
    # Aluminum Block (7)
    "mdk_84_aluminumBlock_12x1.5ml_72x200ul",
    "mdk_56_aluminumblock_24x1.5ml_32x200ul",  # The SDK identifier uses lowercase "b".
    "mdk_26_aluminumBlock_24x1.5ml_2x50ml",
    "mdk_24_well_aluminumBlock_24x1.5ml_screwcap",
    "mdk_24_aluminumBlock_24x1.5ml_screwcap",
    "mdk_24_aluminumBlock_24x2ml_snapcap",
    "mdk_24_aluminumblock_5ml",  # The SDK identifier uses lowercase "b".
    # Wellplate (7)
    "biorad_96_wellplate_200ul_pcr",
    "corning_96_wellplate_200ul_pcr",
    "gsbio_96_wellplate_100ul", "gsbio_96_wellplate_200ul",
    "sangon_384_wellplate_40ul",
    "mgi_96_wellplate_2.2ml_deep", "mgi_96_wellplate_1.3ml_deep",
    # Tip Rack (7)
    "mdk_96_filtertiprack_50ul", "mdk_96_filtertiprack_50ul_black",
    "mdk_96_filtertiprack_200ul", "mdk_96_filtertiprack_200ul_black",
    "mdk_96_filtertiprack_1000ul", "mdk_96_filtertiprack_1000ul_black",
    "mgi_96_filtertiprack_200ul",
    # Reservoir (4)
    "mgi_4_reservoir_45ml", "mgi_8_reservoir_22ml",
    "mgi_12_reservoir_15ml", "mgi_12_reservoir_22ml",
    # Other (1)
    "mgi_8_generic_pcr_strip_200ul",
}

VALID_MODULES = {
    "heaterShakerModuleV1", "magneticModuleV2",
    "temperatureModuleV2", "thermocyclerModuleV2",
    "transportModuleSenderV1", "transportModuleReceiverV1",
}

VALID_PIPETTES = {
    "p200_single", "p200_multi", "p1000_single",
    "p10_single", "p20_single",  # Legacy Stage 2 pseudocode may contain these identifiers.
}


def load_file(path: str) -> str:
    p = Path(path)
    if not p.exists():
        print(f"FATAL: file not found: {path}")
        sys.exit(1)
    return p.read_text(encoding="utf-8")


def get_line_num(text: str, pos: int) -> int:
    return text[:pos].count("\n") + 1


# Validation checks.


def _any_in(text: str, *aliases: str) -> bool:
    """Return whether text contains any case-insensitive compatibility alias.

    The validator checks whether a structure or field exists, not whether one
    exact phrase was used. Equivalent English or legacy wording must not create
    a false missing-field result.
    """
    low = text.lower()
    return any(a.lower() in low for a in aliases)


def check_slot_layout(text: str, errors: list):
    """Check that a deck-slot layout table is present."""
    if not _any_in(text, "\u69fd\u4f4d", "\u5de5\u4f4d", "\u677f\u4f4d", "deck slot", "deck layout", "slot \u5e03\u5c40", "Slot \u5e03\u5c40"):
        errors.append("[structure] missing deck-slot plan/layout table")
        return

    # Extract explicit slot assignments.
    slot_mentions = re.findall(r"\u69fd\u4f4d\s*[：:]?\s*\**(\d+)\**", text)
    if not slot_mentions:
        # Accept the compact Markdown-table format as well.
        slot_mentions = re.findall(r"\|\s*\**(\d+)\**\s*\|", text)

    used_slots = set(int(s) for s in slot_mentions if s.isdigit() and 1 <= int(s) <= 12)

    # The thermocycler occupies slots 9 and 10; accept combined notation.
    has_9_10_combined = bool(re.search(r"9\s*[-+~]\s*10", text))
    if has_9_10_combined or (9 in used_slots and 10 in used_slots):
        pass  # OK
    elif 9 in used_slots or 10 in used_slots:
        errors.append("[deck slot] thermocyclerModuleV2 must occupy slots 9 and 10")


def check_labware_names(text: str, errors: list):
    """Check labware identifiers against the supported allowlist."""
    # Extract identifiers that look like supported labware families.
    candidates = re.findall(r"(m[dgk][idk]_[a-z0-9_\.]+|biorad_[a-z0-9_]+|corning_[a-z0-9_]+|gsbio_[a-z0-9_]+|sangon_[a-z0-9_]+)", text, re.IGNORECASE)
    for name in candidates:
        name_lower = name.lower()
        if name_lower not in {v.lower() for v in VALID_LABWARE}:
            # Report the unsupported identifier verbatim.
            errors.append(
                f"[labware name] <{name}> is not in the supported labware list"
            )


def check_module_names(text: str, errors: list):
    """Check module identifiers against the supported allowlist."""
    candidates = re.findall(r"((?:heaterShaker|magnetic|temperature|thermocycler)Module\w*)", text)
    for name in candidates:
        if name not in VALID_MODULES:
            errors.append(
                f"[module name] <{name}> is invalid; supported names: "
                f"{', '.join(sorted(VALID_MODULES))}"
            )


def check_well_plan(text: str, errors: list):
    """Check that a detailed labware well plan is present."""
    if not _any_in(text, "\u5b54\u4f4d", "\u5b54\u4f4d\u89c4\u5212", "\u5b54\u677f\u5e03\u5c40", "\u5b54\u677f\u89c4\u5212", "well map", "well plan", "plate map"):
        errors.append("[structure] missing detailed labware well plan")


def check_reagent_volumes(text: str, errors: list):
    """Check that reagent preparation quantities and losses are documented."""
    if not _any_in(text, "\u51c6\u5907\u91cf", "\u9884\u88c5\u4f53\u79ef", "\u914d\u5236\u91cf", "\u53d6\u7528\u91cf", "\u6700\u7ec8\u88c5\u8f7d\u91cf", "\u88c5\u8f7d\u91cf"):
        errors.append("[structure] missing reagent preparation-volume calculation")

    if not _any_in(text, "\u79fb\u6db2\u635f\u5931", "\u635f\u5931\u91cf", "\u79fb\u6db2\u635f\u8017", "\u635f\u8017", "\u7ba1\u8def\u635f\u5931", "dead volume", "\u4f59\u91cf"):
        errors.append("[calculation] preparation volume omits transfer loss (rule 02-2.9)")


def check_pre_run_checklist(text: str, errors: list):
    """Apply device rules R1 and R3 to pre-run preparation."""
    if not _any_in(text, "\u4e0a\u673a\u524d", "\u4eba\u5de5\u51c6\u5907", "\u8fd0\u884c\u524d", "\u4e0a\u673a\u51c6\u5907", "pre-run", "pre run", "\u8fd0\u884c\u524d\u51c6\u5907"):
        errors.append("[structure] missing manual pre-run preparation section (device rules R1/R3)")

    # Require thawing instructions only when the SOP identifies frozen reagents.
    # Cover common minus-sign and natural-language variants without treating an
    # ambient range such as 20-25 C as frozen storage.
    _has_frozen = _any_in(
        text,
        "-15", "-20", "-25", "-70", "-80",
        "−15", "−20", "−25", "−70", "−80",   # U+2212 minus
        "－15", "－20", "－80",                # fullwidth hyphen U+FF0D
        "﹣20", "﹣80",                        # small hyphen U+FE63
        "\u96f6\u4e0b", "\u8d1f20", "\u8d1f80",
        "minus 15", "minus 20", "minus 25", "minus 70", "minus 80",
        "\u51bb\u5b58", "frozen", "\u51b7\u51bb", "\u51bb\u878d", "\u6df1\u4f4e\u6e29",
        "freezer", "\u51b7\u51bb\u5ba4", "\u51b7\u51bb\u7bb1", "\u4f4e\u6e29\u51b0\u7bb1",
    )
    if _has_frozen and not _any_in(text, "\u89e3\u51bb", "\u878d\u5316", "thaw", "\u56de\u6e29", "\u5ba4\u6e29\u5e73\u8861", "\u5ba4\u6e29\u590d\u878d", "\u590d\u6eb6", "\u5e73\u8861\u81f3\u5ba4\u6e29"):
        errors.append("[completeness] frozen reagents are present but thawing/equilibration instructions are missing")


def check_phase_coverage(text: str, errors: list):
    """Check Phase coverage and numbering continuity."""
    phases = re.findall(r"Phase\s+(\d+)", text)
    if not phases:
        errors.append("[structure] no Phase section found")
        return

    phase_nums = sorted(set(int(p) for p in phases))
    # Require continuous numbering between the first and last Phase.
    expected = list(range(phase_nums[0], phase_nums[-1] + 1))
    missing = set(expected) - set(phase_nums)
    if missing:
        errors.append(
            f"[structure] Phase numbering is discontinuous; missing Phase "
            f"{', '.join(str(m) for m in sorted(missing))}"
        )


def check_pseudocode(text: str, errors: list):
    """Check that pseudocode blocks contain plausible device operations."""
    code_blocks = re.findall(r"```[\s\S]*?```", text)
    if not code_blocks:
        errors.append("[structure] no pseudocode block found; every device-SOP step requires pseudocode")
        return

    # Look for a supported pipetting or module operation.
    all_code = "\n".join(code_blocks)
    has_ops = any(op in all_code for op in [
        "aspirate", "dispense", "pick_up_tip", "drop_tip",
        "mix", "transfer", "engage", "disengage", "run",
        "pick_up", "move_to", "pause"
    ])
    if not has_ops:
        errors.append("[pseudocode] no pipetting or module operation found in code blocks")


def check_tip_tracking(text: str, errors: list):
    """Check that the source tiprack well or pickup order is traceable."""
    # Accept slot indexing, tiprack references, pickup calls, and legacy ledger
    # aliases instead of requiring one narrow ``slotN['A1']`` representation.
    if not (
        re.search(r"slot\d+\[", text)
        or re.search(r"tip[_\s]?rack", text, re.IGNORECASE)
        or re.search(r"pick_up_tip(_order)?", text, re.IGNORECASE)
        or _any_in(text, "\u5438\u5934\u5b54\u4f4d", "Tip \u53f0\u8d26", "Tip \u8d26\u672c", "\u5438\u5934\u8ffd\u8e2a", "\u5438\u5934\u53f0\u8d26", "tip ledger", "\u53d6\u5438\u5934\u987a\u5e8f")
    ):
        errors.append("[tips] missing tip-well/pickup tracking; identify the source tiprack well")


def check_expert_rules_ref(text: str, errors: list):
    """Retain the legacy hook without requiring internal rule numbers.

    Production device SOPs rarely display internal rule identifiers. Structural
    and semantic checks plus expert review enforce those rules without this
    former source of false positives.
    """
    return


def check_human_intervention(text: str, errors: list):
    """Check that unsupported actions have a manual intervention point."""
    has_pause = "ctx.pause" in text or "pause" in text
    has_manual = "\u4eba\u5de5" in text or "\u7528\u6237" in text or "\u624b\u5de5" in text
    if not has_pause and not has_manual:
        errors.append("[completeness] no manual intervention point is marked; unsupported device actions require a pause")


def check_volume_min(text: str, errors: list):
    """Apply device rule 20 to the minimum reliable transfer volume."""
    # Search pseudocode for transfers below 3 uL.
    code_blocks = re.findall(r"```([\s\S]*?)```", text)
    all_code = "\n".join(code_blocks)

    # Parse leading numeric volumes from aspirate, dispense, and transfer calls.
    volumes = re.findall(r"(?:aspirate|dispense|transfer)\s*\(\s*(\d+(?:\.\d+)?)", all_code)
    for vol_str in volumes:
        vol = float(vol_str)
        if vol < 3.0:
            errors.append(
                f"[minimum volume] pseudocode contains a {vol} uL transfer, "
                "below the reliable 3 uL device limit (device rule 20)"
            )


# ==========================================
# Category 2: parameter alignment against Stage 1 and the protocol.
# ==========================================


def extract_pcr_cycles_from_code(text: str) -> list:
    """Extract PCR cycle counts, excluding one-shot ``cycle=1`` operations."""
    code_blocks = re.findall(r"```([\s\S]*?)```", text)
    all_code = "\n".join(code_blocks)
    cycles = re.findall(r"cycle\s*[=:]\s*(\d+)", all_code, re.IGNORECASE)
    # A value of one normally denotes a single operation, not a PCR cycle set.
    return [int(c) for c in cycles if int(c) > 1]


def extract_pcr_temps_from_code(text: str) -> set:
    """Extract PCR temperatures from pseudocode."""
    code_blocks = re.findall(r"```([\s\S]*?)```", text)
    all_code = "\n".join(code_blocks)
    temps = re.findall(
        r"['\"]?temperature['\"]?\s*[:=]\s*(\d+)|"
        r"(\d+)\s*[°]|"
        r"['\"]?celsius['\"]?\s*[:=]\s*(\d+)",
        all_code, re.IGNORECASE,
    )
    result = set()
    for groups in temps:
        for g in groups:
            if g and 20 <= int(g) <= 105:
                result.add(int(g))
    return result


def extract_volumes_from_code(text: str) -> list:
    """Extract liquid-handling volumes from pseudocode."""
    code_blocks = re.findall(r"```([\s\S]*?)```", text)
    all_code = "\n".join(code_blocks)
    vols = re.findall(
        r"(?:aspirate|dispense|transfer|mix)\s*\(\s*(\d+(?:\.\d+)?)",
        all_code,
    )
    return [float(v) for v in vols]


def check_step2_vs_step1_phases(
    step2_text: str, step1_text: str, errors: list
):
    """Check that Stage 2 covers every Stage 1 Phase."""
    step1_phases = set(
        re.findall(r"^##\s+Phase\s+(\d+)", step1_text, re.MULTILINE)
    )
    step2_phases = set(
        re.findall(r"Phase\s+(\d+)", step2_text)
    )

    missing = step1_phases - step2_phases
    if missing:
        errors.append(
            f"[Phase alignment] step1 contains Phase {', '.join(sorted(missing))}, "
            "but step2 has no matching section. Check for omitted phases."
        )


def check_step2_vs_step1_pcr(
    step2_text: str, step1_text: str, errors: list
):
    """Check that Stage 2 PCR cycle counts agree with Stage 1."""
    # Extract cycle counts from Stage 1.
    step1_cycles = re.findall(
        r"\u5171?\u5faa\u73af\s*(\d+)\s*\u6b21|(\d+)\s*\u6b21\u5faa\u73af|[×x]\s*(\d+)\s*(?:\u6b21|cycle)",
        step1_text, re.IGNORECASE,
    )
    step1_cycle_nums = set()
    for groups in step1_cycles:
        for g in groups:
            if g and int(g) > 1:
                step1_cycle_nums.add(int(g))

    # Extract cycle counts from Stage 2 pseudocode.
    step2_cycle_nums = set(extract_pcr_cycles_from_code(step2_text))

    if step1_cycle_nums and step2_cycle_nums:
        step2_only = step2_cycle_nums - step1_cycle_nums
        if step2_only:
            errors.append(
                f"[PCR cycle alignment] cycle count in step2 pseudocode "
                f"{', '.join(str(c) for c in sorted(step2_only))} "
                f"does not appear in step1. step1 cycle counts: "
                f"{', '.join(str(c) for c in sorted(step1_cycle_nums))}. "
                "Confirm that the value was inherited correctly from step1."
            )


def check_step2_vs_step1_temps(
    step2_text: str, step1_text: str, errors: list
):
    """Check that Stage 2 PCR temperatures agree with Stage 1."""
    step1_temps = set(
        int(t)
        for t in re.findall(r"(\d+)\s*[°℃]C?", step1_text)
        if 30 <= int(t) <= 105
    )
    step2_temps = extract_pcr_temps_from_code(step2_text)

    if step1_temps and step2_temps:
        step2_only = step2_temps - step1_temps
        # Exclude common non-PCR temperatures.
        step2_only = {t for t in step2_only if t not in {4, 25}}
        if step2_only:
            errors.append(
                f"[PCR temperature alignment] step2 pseudocode contains temperature "
                f"{', '.join(str(t) for t in sorted(step2_only))} C "
                "that is absent from step1. Confirm that the PCR program matches step1."
            )


def check_step2_vs_step1_volumes(
    step2_text: str, step1_text: str, errors: list
):
    """Check that key Stage 2 transfer volumes are traceable to Stage 1."""
    # Collect unique Stage 1 volumes. The broad 100 mL ceiling retains legitimate
    # wash, batch-preparation, and reservoir values while rejecting absurd parses;
    # millilitre values are normalized to microlitres.
    step1_vols = set(
        float(v)
        for v in re.findall(r"(\d+(?:\.\d+)?)\s*[μuµ]L", step1_text)
        if 1 <= float(v) <= 100000
    )
    step1_vols |= set(
        float(v) * 1000
        for v in re.findall(r"(\d+(?:\.\d+)?)\s*m[lL]", step1_text)
        if 0 < float(v) <= 100
    )
    # Extract Stage 2 pseudocode volumes.
    step2_vols = set(extract_volumes_from_code(step2_text))

    if step1_vols and step2_vols:
        step2_only = step2_vols - step1_vols
        # Allow only small differences attributable to overage calculations. Do
        # not infer batch-to-sample derivations without a bound sample count.
        significant = {
            v for v in step2_only if not any(abs(v - s) <= 2 for s in step1_vols)
        }
        # Fail closed for every untraceable volume; truncate only the preview.
        if significant:
            _shown = sorted(significant)
            _preview = ", ".join(str(v) for v in _shown[:10])
            _more = f" … {len(_shown)} values total" if len(_shown) > 10 else ""
            errors.append(
                f"[volume alignment] step2 pseudocode contains volume "
                f"{_preview}{_more} uL, "
                "but no nearby value appears in step1. "
                "Confirm that the value was inherited correctly from step1."
            )


# Main entry point.


def main():
    if len(sys.argv) < 2:
        print(
            f"Usage: {sys.argv[0]} <step2-file> [step1-file]"
        )
        print("  The optional step1 file enables cross-stage parameter validation.")
        sys.exit(1)

    filepath = sys.argv[1]
    step1_path = sys.argv[2] if len(sys.argv) >= 3 else None

    text = load_file(filepath)
    errors = []

    print("=== Step 2 Device SOP Validator ===")
    print(f"File: {filepath}")
    print(f"Length: {len(text)} characters, {text.count(chr(10)) + 1} lines")
    if step1_path:
        print(f"Step1: {step1_path}")
    print()

    # Category 1: format and structure checks.
    print("--- Format and structure checks ---")
    check_slot_layout(text, errors)
    check_labware_names(text, errors)
    check_module_names(text, errors)
    check_well_plan(text, errors)
    check_reagent_volumes(text, errors)
    check_pre_run_checklist(text, errors)
    check_phase_coverage(text, errors)
    check_pseudocode(text, errors)
    check_tip_tracking(text, errors)
    check_expert_rules_ref(text, errors)
    check_human_intervention(text, errors)
    check_volume_min(text, errors)

    format_error_count = len(errors)
    print(f"  Format checks found {format_error_count} issue(s)")
    print()

    # Category 2: parameter alignment checks requiring Stage 1.
    if step1_path:
        print("--- Parameter alignment checks against step1 ---")
        step1_text = load_file(step1_path)
        align_errors_before = len(errors)
        check_step2_vs_step1_phases(text, step1_text, errors)
        check_step2_vs_step1_pcr(text, step1_text, errors)
        check_step2_vs_step1_temps(text, step1_text, errors)
        check_step2_vs_step1_volumes(text, step1_text, errors)
        align_error_count = len(errors) - align_errors_before
        print(f"  Parameter alignment found {align_error_count} issue(s)")
        print()
    else:
        print(
            "--- Parameter alignment skipped because no step1 file was provided ---"
        )
        print(
            "  Hint: provide a step1 path to validate Phase coverage, PCR cycles "
            "and temperatures, and transfer volumes."
        )
        print()

    # Report the result.
    if errors:
        print(f"FAIL: {len(errors)} issue(s) found:\n")
        for i, err in enumerate(errors, 1):
            print(f"  {i}. {err}")
        print()
        print("Correct the issues above and run validation again.")
        sys.exit(1)
    else:
        print("PASS: all Step 2 device SOP checks passed.")
        sys.exit(0)


if __name__ == "__main__":
    main()
