#!/usr/bin/env python3
"""Validate parameter alignment between a Step 3 Python script and Step 2 SOP.

Run this after the Python syntax check (direct script execution exits zero).

Usage:
    .venv/bin/python support_files/validate_step3.py output/step3_*_vNNN.py output/step2-XXX.md

Exit codes: 0 = all checks passed; 1 = one or more errors.
"""

import sys
import re
from pathlib import Path


def load_file(path: str) -> str:
    p = Path(path)
    if not p.exists():
        print(f"FATAL: file does not exist: {path}")
        sys.exit(1)
    return p.read_text(encoding="utf-8")


# ==========================================
# Extract parameters from the Step 3 Python script
# ==========================================


def extract_script_volumes(script: str) -> list:
    """Extract volume arguments from transfer, aspirate, dispense, and mix calls."""
    vols = re.findall(
        r"(?:transfer|aspirate|dispense)\s*\(\s*(\d+(?:\.\d+)?)",
        script,
    )
    # The second mix argument is the volume: mix(repetitions, volume, ...).
    mix_vols = re.findall(
        r"\.mix\s*\(\s*\d+\s*,\s*(\d+(?:\.\d+)?)",
        script,
    )
    return [float(v) for v in vols + mix_vols]


def extract_script_pcr_cycles(script: str) -> list:
    """Extract PCR cycle values from run() calls."""
    cycles = re.findall(
        r"cycle\s*=\s*(\d+)",
        script, re.IGNORECASE,
    )
    return [int(c) for c in cycles if int(c) > 1]


def extract_script_pcr_temps(script: str) -> set:
    """Extract temperature values from PCR steps."""
    temps = re.findall(
        r"['\"]celsius['\"]\s*:\s*(\d+)",
        script,
    )
    return set(int(t) for t in temps if 20 <= int(t) <= 105)


def extract_script_flow_rates(script: str) -> list:
    """Extract flow_rate values from the script."""
    rates = re.findall(
        r"flow_rate\s*=\s*(\d+(?:\.\d+)?)",
        script,
    )
    return [float(r) for r in rates]


# ==========================================
# Extract parameters from Step 2 pseudocode
# ==========================================


def extract_step2_volumes(step2: str) -> list:
    """Extract liquid-handling volumes from Step 2 pseudocode."""
    code_blocks = re.findall(r"```([\s\S]*?)```", step2)
    all_code = "\n".join(code_blocks)
    vols = re.findall(
        r"(?:aspirate|dispense|transfer)\s*\(\s*(\d+(?:\.\d+)?)",
        all_code,
    )
    mix_vols = re.findall(
        r"\.mix\s*\(\s*\d+\s*,\s*(\d+(?:\.\d+)?)",
        all_code,
    )
    return [float(v) for v in vols + mix_vols]


def extract_step2_pcr_cycles(step2: str) -> list:
    """Extract PCR cycle counts from Step 2 pseudocode."""
    code_blocks = re.findall(r"```([\s\S]*?)```", step2)
    all_code = "\n".join(code_blocks)
    cycles = re.findall(r"cycle\s*[=:]\s*(\d+)", all_code, re.IGNORECASE)
    return [int(c) for c in cycles if int(c) > 1]


def extract_step2_pcr_temps(step2: str) -> set:
    """Extract PCR temperatures from Step 2 pseudocode."""
    code_blocks = re.findall(r"```([\s\S]*?)```", step2)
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


# ==========================================
# Alignment checks
# ==========================================


def check_pcr_cycle_alignment(
    script: str, step2: str, errors: list
):
    """Check that Step 3 PCR cycle counts match Step 2."""
    script_cycles = set(extract_script_pcr_cycles(script))
    step2_cycles = set(extract_step2_pcr_cycles(step2))

    if not step2_cycles:
        return

    if script_cycles != step2_cycles:
        script_only = script_cycles - step2_cycles
        step2_only = step2_cycles - script_cycles

        if script_only:
            errors.append(
                f"[PCR cycle count] Step 3 contains cycle count(s) "
                f"{', '.join(str(c) for c in sorted(script_only))}, "
                f"which do not appear in Step 2. Step 2 cycle count(s): "
                f"{', '.join(str(c) for c in sorted(step2_cycles))}."
            )
        if step2_only:
            errors.append(
                f"[PCR cycle count] Step 2 contains cycle count(s) "
                f"{', '.join(str(c) for c in sorted(step2_only))}, "
                "but Step 3 does not implement them. Check for a missing PCR program."
            )


def check_pcr_temp_alignment(
    script: str, step2: str, errors: list, warnings: list = None
):
    """Check PCR temperatures, reporting missing values as v0.1.7 warnings."""
    if warnings is None:
        warnings = []
    script_temps = extract_script_pcr_temps(script)
    step2_temps = extract_step2_pcr_temps(step2)

    if not step2_temps or not script_temps:
        return

    missing = step2_temps - script_temps
    # Exclude non-core temperatures such as a 4 C hold.
    missing = {t for t in missing if t > 10}
    if missing:
        warnings.append(
            f"[PCR temperature] Step 2 contains temperature value(s) "
            f"{', '.join(str(t) for t in sorted(missing))} C, but they were not "
            "found in the Step 3 script. Check that the PCR program was translated "
            "completely (non-blocking warning)."
        )


def check_volume_alignment(
    script: str, step2: str, errors: list, warnings: list = None
):
    """Check whether each Step 3 transfer volume is grounded in Step 2.

    This is intentionally one-way: each liquid-handling volume introduced by
    the script must have a matching value in Step 2 pseudocode or prose within
    a 1 uL tolerance. The reverse check is intentionally omitted because Step 2
    includes aggregate preparation and loading volumes that do not become
    individual transfer calls.

    Since v0.1.7, B6/B18 reports unmatched derived, aggregated, or rounded values
    as non-blocking warnings rather than errors. SDK execution, CLI export, JSON
    validation, and agentic device-SOP review remain the authoritative gates.
    The build gate therefore considers only ``errors`` and exits zero for a
    warnings-only result, matching the workbench copy.
    """
    if warnings is None:
        warnings = []
    script_vols = set(extract_script_volumes(script))
    step2_vols = set(extract_step2_volumes(step2))

    if not script_vols or not step2_vols:
        return

    # A script volume with no Step 2 match within 1 uL may be ungrounded.
    # Ignore noisy trace volumes below 3 uL, such as air gaps.
    ungrounded = sorted(
        scv
        for scv in script_vols
        if scv >= 3 and not any(abs(scv - sv) <= 1 for sv in step2_vols)
    )

    if ungrounded:
        warnings.append(
            f"[Volume alignment] Step 3 script volume(s) "
            f"{', '.join(str(v) for v in ungrounded)} uL "
            "have no supporting value in the Step 2 device SOP pseudocode or prose "
            "within a 1 uL tolerance. Verify their source or use values from Step 2 "
            "(non-blocking warning; derived or rounded values often lack an exact literal)."
        )


def check_phase_comments(script: str, step2: str, errors: list):
    """Check that Step 3 has comments for every Phase declared in Step 2."""
    step2_phases = set(
        re.findall(r"Phase\s+(\d+)", step2)
    )
    script_phases = set(
        re.findall(r"Phase\s+(\d+)", script)
    )

    if step2_phases and not script_phases:
        errors.append(
            "[Structure] No Phase comment was found in the Step 3 script. "
            "Add comments such as # Phase 1 and # Phase 2 so the script can be "
            "compared with Step 2."
        )
    elif step2_phases and script_phases:
        missing = step2_phases - script_phases
        if missing:
            errors.append(
                f"[Phase completeness] Step 2 contains Phase "
                f"{', '.join(sorted(missing))}, but the corresponding comment or "
                "code block is absent from Step 3. Check for a missing Phase implementation."
            )


def check_sample_loop(script: str, errors: list):
    """Check whether the script contains processing logic for eight samples."""
    has_loop = (
        "range(8)" in script
        or "range(0, 8)" in script
        or "for i in range" in script
    )
    has_column = (
        "columns()" in script
        or "column" in script.lower()
        or "[0]" in script  # Column index.
    )
    has_list_8 = bool(re.search(r"\[.*,.*,.*,.*,.*,.*,.*,.*\]", script))
    # Iterating A-H is the customary AlphaTool representation of eight samples
    # across the eight rows of one column.
    has_rows = "ABCDEFGH" in script

    if not has_loop and not has_column and not has_list_8 and not has_rows:
        errors.append(
            "[Sample coverage] No eight-sample processing logic was found in the "
            "script (for example, range(8), columns(), or an eight-element list). "
            "Confirm that every sample is covered."
        )


def _step2_requires_operation(step2: str, call_patterns: list) -> bool:
    """Return whether Step 2 contains a real call for a module operation.

    Only actual pseudocode calls such as ``thermocycler.run(``, ``.engage(``,
    or ``move_labware(`` count. Prose mentions and negative statements do not.
    The former substring-based implementation produced false positives from
    module names in prose, pipette configuration text, and consumable names.
    Matching real method-call syntax preserves true positives without treating
    mere mentions as operations.

    Keep this compatibility/registry copy logically aligned with
    ``workbench/support_files/validate_step3.py``. The regression test
    ``tests/unit/test_validate_step3_volume_false_positives.py`` checks both.
    """

    return any(re.search(p, step2, re.IGNORECASE) for p in call_patterns)


def check_module_operations(script: str, step2: str, errors: list):
    """Check module operations that Step 2 invokes through real method calls."""
    # Require magnetic operations only for real .engage()/.disengage() calls.
    if _step2_requires_operation(step2, [r"\.\s*engage\s*\("]) and "engage" not in script:
        errors.append(
            "[Module] Step 2 pseudocode calls .engage(), but "
            "mag_module.engage() was not found in the Step 3 script."
        )
    if _step2_requires_operation(step2, [r"\.\s*disengage\s*\("]) and "disengage" not in script:
        errors.append(
            "[Module] Step 2 pseudocode calls .disengage(), but "
            "mag_module.disengage() was not found in the Step 3 script."
        )

    # Require PCR support only for an actual thermocycler/PCR run call. The
    # receiver pattern accepts naming variants such as thermocyclerModuleV2.
    if _step2_requires_operation(
        step2, [r"\b\w*(?:thermocycler|pcr)\w*\s*\.\s*run\s*\("]
    ):
        if "run(" not in script and ".run(" not in script:
            errors.append(
                "[Module] Step 2 pseudocode contains a PCR run call, but "
                "pcr_module.run() was not found in the Step 3 script."
            )
        # Accept both set_lid_temp() and set_lid_temperature().
        if _step2_requires_operation(step2, [r"set_lid_temp(?:erature)?\s*\("]) and "set_lid_temp" not in script:
            errors.append(
                "[Module] Step 2 pseudocode contains a heated-lid setting call, "
                "but set_lid_temp() was not found in the Step 3 script."
            )

    # Require a gripper only for a real move_labware()/gripper method call.
    if _step2_requires_operation(
        step2, [r"move_labware\s*\(", r"gripper\s*\.\s*\w+\s*\("]
    ):
        if "move_labware" not in script and "gripper" not in script:
            errors.append(
                "[Module] Step 2 pseudocode contains a gripper/move_labware call, "
                "but move_labware() was not found in the Step 3 script."
            )


# ==========================================
# CLI entry point
# ==========================================


def main():
    if len(sys.argv) < 3:
        print(
            f"Usage: {sys.argv[0]} <step3-script-path> <step2-file-path>"
        )
        print("  Compare Step 3 Python parameters with the Step 2 device SOP")
        sys.exit(1)

    script_path = sys.argv[1]
    step2_path = sys.argv[2]

    script = load_file(script_path)
    step2 = load_file(step2_path)
    errors = []
    # Non-blocking literal-alignment diagnostics; kept consistent with workbench.
    warnings = []

    print("=== Step 3 Parameter Alignment Validator ===")
    print(f"Script: {script_path}")
    print(f"Step2: {step2_path}")
    print(f"Script length: {len(script)} characters, {script.count(chr(10))+1} lines")
    print()

    print("--- PCR Parameter Alignment ---")
    check_pcr_cycle_alignment(script, step2, errors)
    check_pcr_temp_alignment(script, step2, errors, warnings)

    print("--- Liquid-Handling Volume Alignment ---")
    check_volume_alignment(script, step2, errors, warnings)

    print("--- Structural Completeness ---")
    check_phase_comments(script, step2, errors)
    check_sample_loop(script, errors)
    check_module_operations(script, step2, errors)

    print()

    if warnings:
        print(
            f"Non-blocking warnings (do not affect PASS/FAIL): "
            f"{len(warnings)} literal-alignment warning(s):"
        )
        for w in warnings:
            print(f"  - {w}")
        print()

    if errors:
        print(f"FAIL: found {len(errors)} issue(s):\n")
        for i, err in enumerate(errors, 1):
            print(f"  {i}. {err}")
        print()
        print(
            "Correct the issues above and run validation again.\n"
            "This validator checks parameter alignment, not Python syntax.\n"
            "First ensure that .venv/bin/python <step3-script.py> exits zero."
        )
        sys.exit(1)
    else:
        print("PASS: all Step 3 parameters are aligned.")
        sys.exit(0)


if __name__ == "__main__":
    main()
