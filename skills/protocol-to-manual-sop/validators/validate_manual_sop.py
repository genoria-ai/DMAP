#!/usr/bin/env python3
"""Validate a generated Stage 1 manual SOP against its frozen inputs.

Usage:
    python validate_manual_sop.py <manual-sop> [protocol] [parameter-manifest] [review-payload]

Exit status 0 means all checks passed; status 1 means validation failed.
"""

import hashlib
import importlib.util
import json
import math
import sys
import re
from pathlib import Path


def load_file(path: str) -> str:
    p = Path(path)
    if not p.exists():
        print(f"FATAL: File does not exist: {path}")
        sys.exit(1)
    return p.read_text(encoding="utf-8")


def get_line_num(text: str, pos: int) -> int:
    return text[:pos].count("\n") + 1


# ==========================================
# Category 1: format checks based on rules 01 and 02.
# ==========================================


def check_forbidden_phrases(text: str, errors: list):
    """Reject ambiguous shorthand defined by rules 02-1.2 and 02-3.6."""
    forbidden = [
        (r"\u91cd\u590d\u6b65\u9aa4\s*S?\d", "Do not abbreviate repeated steps (rule 02-3.6)."),
        (r"(?<!\|)\u540c\u4e0a(?!\|)", "Do not use 'same as above' shorthand (rule 02-1.2)."),
        (r"\u6309\u524d\u8ff0\u64cd\u4f5c", "Do not refer to an earlier operation without restating it (rule 02-1.2)."),
        (r"\u4f9d\u6b64\u7c7b\u63a8", "Do not use 'and so on' shorthand (rule 02-1.2)."),
        (r"\u6309\u76f8\u540c\u64cd\u4f5c\u6267\u884c", "Do not omit repeated operations (rule 02-3.6)."),
        (r"\u6309\u8bf4\u660e\u4e66\u64cd\u4f5c", "Do not replace explicit steps with a manual reference (rule 02-1.2)."),
        (r"\u89c6\u60c5\u51b5\u51b3\u5b9a", "Replace conditional shorthand with an explicit decision rule (rule 02-1.2)."),
        (r"\u5438\u53d6\u9002\u91cf", "Specify an exact aspiration volume (rule 02-1.2)."),
        (r"\u77ed\u6682\u7b49\u5f85", "Specify an exact wait time (rule 02-1.2)."),
        (r"\u51c6\u5907\u9002\u91cf", "Specify an exact preparation quantity (rule 31)."),
    ]
    for pattern, msg in forbidden:
        for m in re.finditer(pattern, text):
            ln = get_line_num(text, m.start())
            errors.append(f"[Forbidden wording] Line {ln}: {msg}")


def check_phase_structure(text: str, errors: list):
    """Check that the SOP contains a complete Phase structure."""
    phases = re.findall(r"^##\s+Phase\s+(\d+)", text, re.MULTILINE)
    if not phases:
        errors.append("[Structure] No Phase section found; expected headings such as '## Phase N: ...'.")
        return

    for m in re.finditer(
        r"^(##\s+Phase\s+\d+[^\n]*)\n((?:.*\n){0,5})", text, re.MULTILINE
    ):
        header = m.group(1).strip()
        following = m.group(2)
        if "Work area:" not in following and "\u64cd\u4f5c\u533a\u57df" not in following:
            errors.append(f"[Structure] {header} is missing a 'Work area:' annotation (rule 15).")
        if (
            "Estimated duration:" not in following
            and "\u9884\u8ba1\u8017\u65f6" not in following
            and "\u8017\u65f6" not in following
        ):
            errors.append(f"[Structure] {header} is missing an 'Estimated duration:' annotation.")


def check_step_numbering(text: str, errors: list):
    """Check the Step-number format."""
    steps = re.findall(r"###\s+(S\d+-\d+)", text)
    if not steps:
        errors.append("[Structure] No Step number found; expected headings in the '### SN-M' format.")


def check_container_ids(text: str, errors: list):
    """Check container identifiers under rules 5 and 02-4."""
    definitions = re.findall(r"\*\*(?:Tube|\u7ba1)#([^*]+)\*\*", text)
    if not definitions:
        errors.append(
            "[Container ID] No container definition found; define each container first using the '**Tube#XXX**' format."
        )
        return

    all_refs = re.findall(r"(?:Tube|\u7ba1)#([A-Za-z0-9_\-]+)", text)
    defined_set = set(d.strip() for d in definitions)
    undefined = set()
    for ref in all_refs:
        ref = ref.strip()
        if ref and ref not in defined_set:
            undefined.add(ref)
    # Fail closed for every undefined container. The former ``len <= 5`` guard
    # silently accepted the worst cases; only the displayed preview is truncated.
    if undefined:
        _shown = sorted(undefined)
        _preview = ", ".join(_shown[:5])
        _more = f" ... ({len(_shown)} total)" if len(_shown) > 5 else ""
        errors.append(
            f"[Container ID] Possibly undefined containers were referenced: "
            f"{_preview}{_more} (rule 02-4.2 requires definition before use)."
        )


def check_reagent_list(text: str, errors: list):
    """Apply rule 31-2 to the reagent and consumables quantity lists."""
    first_phase = text.find("Phase")
    if first_phase == -1:
        first_phase = len(text)
    preamble = text[:first_phase]

    if "Reagents" not in preamble and "\u8bd5\u5242" not in preamble:
        errors.append("[Completeness] The preparation section is missing reagent information (rule 31, check 2).")
    if "Consumables" not in preamble and "\u8017\u6750" not in preamble:
        errors.append("[Completeness] The preparation section is missing a consumables list (rule 31, check 2).")


def check_sample_info(text: str, errors: list):
    """Apply rule 1 to sample-information confirmation."""
    header_area = text[:3000]
    if (
        "Sample count" not in header_area
        and "Sample ID" not in header_area
        and "\u6837\u672c\u6570\u91cf" not in header_area
        and "\u6837\u672c\u7f16\u53f7" not in header_area
    ):
        errors.append("[Completeness] The document header does not confirm sample count or sample IDs (rule 1).")


def check_thawing_info(text: str, errors: list):
    """Apply rules 9 and 27 to reagent-thawing instructions."""
    if not re.search(r"\bthaw(?:ed|ing)?\b|\u89e3\u51bb", text, re.IGNORECASE):
        errors.append("[Completeness] Reagent thawing instructions are missing (rules 9 and 27).")


def check_stop_points(text: str, errors: list):
    """Apply rules 12 and 30 to stop-point annotations."""
    has_stop = (
        "Optional stop point" in text
        or "No-stop point" in text
        or "Required hold" in text
        or "\u53ef\u9009\u505c\u6b62\u70b9" in text
        or "\u53ef\u505c\u6b62" in text
        or "\u4e0d\u53ef\u505c\u6b62" in text
        or "\u5f3a\u5236\u8981\u6c42" in text
    )
    if not has_stop:
        errors.append(
            "[Completeness] No stop-point annotation was found; add an optional stop point, no-stop point, or required hold (rules 12 and 30)."
        )


def check_mix_params(text: str, errors: list):
    """Require repetition count, volume, and speed for pipette mixing."""
    for m in re.finditer(r"pipette-mix|\u5439\u6253\u6df7\u5300", text, re.IGNORECASE):
        ctx = text[m.start() : m.start() + 100]
        ln = get_line_num(text, m.start())
        if "times" not in ctx and "\u6b21" not in ctx:
            errors.append(f"[Parameter] Line {ln}: pipette mixing is missing a repetition count (rule 3c).")
        if "μL" not in ctx and "uL" not in ctx:
            errors.append(f"[Parameter] Line {ln}: pipette mixing is missing an aspiration/dispense volume (rule 3a).")
        if not re.search(r"\b(?:low|medium|high) speed\b|\u901f|\u6162|\u4e2d|\u5feb", ctx, re.IGNORECASE):
            errors.append(f"[Parameter] Line {ln}: pipette mixing is missing a speed annotation (rule 3b).")


def check_pcr_program(text: str, errors: list):
    """Apply rule 7 to PCR-program tables."""
    pcr_run = list(
        re.finditer(r"(?:run.*?[Pp][Cc][Rr].*?(?:program|\u7a0b\u5e8f)|\u8fd0\u884c.*?[Pp][Cc][Rr].*?\u7a0b\u5e8f)", text, re.IGNORECASE)
    )
    for m in pcr_run:
        following = text[m.start() : m.start() + 500]
        if "C" not in following:
            ln = get_line_num(text, m.start())
            errors.append(
                f"[PCR] Line {ln}: the PCR program is missing a temperature/time table (rule 7)."
            )


def check_barcode(text: str, errors: list):
    """Apply rule 2 to barcode-allocation tables."""
    if "Barcode" in text or "barcode" in text:
        if (
            "Barcode\u5206\u914d" not in text
            and "Barcode\u7f16\u53f7" not in text
            and "\u5206\u914d\u8868" not in text
        ):
            errors.append("[Completeness] Barcodes are mentioned, but the barcode-allocation table is missing (rule 2).")


def check_equipment(text: str, errors: list):
    """Apply rules 15 and 31 to the equipment-preparation checklist."""
    first_phase = text.find("Phase")
    if first_phase == -1:
        first_phase = len(text)
    preamble = text[:first_phase]
    if (
        "Equipment" not in preamble
        and "pipette" not in preamble.lower()
        and "\u8bbe\u5907" not in preamble
        and "\u79fb\u6db2\u5668" not in preamble
    ):
        errors.append("[Completeness] The preparation section is missing an equipment list (rules 15 and 31).")


def check_multi_sample_expansion(text: str, errors: list):
    """Apply rule 02-3.6: do not abbreviate multi-sample operations."""
    shorthand = list(re.finditer(r"\u5bf9\u7ba1#\S+[~\-]\u7ba1#\S+\s*\u6309", text))
    for m in shorthand:
        ln = get_line_num(text, m.start())
        errors.append(
            f"[Abbreviated operation] Line {ln}: each tube operation must be written explicitly (rule 02-3.6)."
        )

    shorthand2 = list(re.finditer(r"\u6362\u65b0\u5438\u5934[,，]\s*\u5bf9\u7ba1#", text))
    for m in shorthand2:
        ln = get_line_num(text, m.start())
        errors.append(
            f"[Abbreviated operation] Line {ln}: each tube operation must be written explicitly (rule 02-3.6)."
        )


def check_appendix(text: str, errors: list):
    """Check that the required appendix is present."""
    has_appendix = "Appendix" in text or "\u9644\u5f55" in text
    if not has_appendix:
        errors.append(
            "[Completeness] The appendix is missing; it must include PCR parameters, bead-volume selection, stop-point summary, parameter quick reference, and troubleshooting."
        )
        return

    # Check the required appendix sections.
    if (
        "Stop-point summary" not in text
        and "\u505c\u6b62\u70b9\u6c47\u603b" not in text
        and "\u505c\u6b62\u70b9" not in text.split("\u9644\u5f55")[-1]
    ):
        errors.append("[Appendix] The stop-point summary is missing.")


# ==========================================
# Category 2: content-completeness checks against the source protocol.
# ==========================================


def extract_protocol_sections(protocol_text: str) -> list:
    """Extract the main experimental section titles from a protocol."""
    sections = []
    # Match common protocol section formats.
    # Format 1: "3.1 Reverse transcription" or "3.2 1st PCR reaction".
    for m in re.finditer(
        r"^#+\s*\d+\.\d+\s+(.+?)$", protocol_text, re.MULTILINE
    ):
        title = m.group(1).strip()
        sections.append(title)

    # Format 2: "## 3.1 xxx" or "# 3 Library preparation".
    if not sections:
        for m in re.finditer(
            r"^\d+\.\d+\s+(.+?)$", protocol_text, re.MULTILINE
        ):
            title = m.group(1).strip()
            sections.append(title)

    return sections


def check_phase_vs_protocol(
    sop_text: str, protocol_text: str, errors: list
):
    """Check that SOP phases cover all applicable protocol sections."""
    # Count the SOP phases.
    sop_phases = re.findall(r"^##\s+Phase\s+(\d+)", sop_text, re.MULTILINE)
    sop_phase_count = len(set(sop_phases))

    # Extract the experimental protocol sections.
    protocol_sections = extract_protocol_sections(protocol_text)

    # Keep core experimental steps and exclude non-library sections.
    include_keywords = [
        "reverse transcription",
        "cleanup",
        "purification",
        "reaction",
        "ligation",
        "qc",
        "quality",
        "pooling",
        "library",
        "hybridization",
        "capture",
        "fragmentation",
        "end repair",
        "adapter",
    ]
    # Exclude downstream workflows, platform selection, and strategy notes.
    exclude_keywords = [
        "sequencing",
        "platform",
        "strategies",
        "appendix",
        "conditions",
        "overview",
        "storage",
        "transport",
        "precaution",
        "user-supplied",
        "component",
    ]
    experiment_sections = []
    for s in protocol_sections:
        s_lower = s.lower()
        if any(kw in s_lower for kw in include_keywords):
            if not any(ex in s_lower for ex in exclude_keywords):
                experiment_sections.append(s)

    if not experiment_sections:
        return

    # Detect the barcode module used by the SOP and exclude inapplicable branches.
    sop_lower = sop_text.lower()
    uses_single_bc = "single bc" in sop_lower or "single bc" in sop_lower
    uses_dual_bc = "dual bc" in sop_lower

    filtered_sections = []
    for s in experiment_sections:
        s_lower = s.lower()
        # A Single BC SOP does not need the Dual BC section.
        if "dual bc" in s_lower and uses_single_bc and not uses_dual_bc:
            continue
        # A Dual BC SOP does not need the Single BC section.
        if "single bc" in s_lower and uses_dual_bc and not uses_single_bc:
            continue
        filtered_sections.append(s)

    protocol_step_count = len(filtered_sections)
    if sop_phase_count < protocol_step_count:
        missing = filtered_sections[sop_phase_count:]
        errors.append(
            f"[Phase completeness] The SOP has {sop_phase_count} Phase sections, "
            f"but the protocol has {protocol_step_count} applicable sections. "
            f"Possible omissions: {', '.join(missing)}"
        )
    print(
        f"  Applicable protocol sections ({protocol_step_count}): "
        f"{', '.join(filtered_sections)}"
    )
    print(f"  SOP Phase count: {sop_phase_count}")
    print()


def check_pcr_completeness(sop_text: str, protocol_text: str, errors: list):
    """Check that every applicable protocol temperature appears in the SOP."""
    # Extract all temperatures from the protocol.
    protocol_temps = set(
        re.findall(r"(\d+)\s*[°℃]C?", protocol_text)
    )
    # Extract all temperatures from the SOP.
    sop_temps = set(re.findall(r"(\d+)\s*[°℃]C?", sop_text))

    # Find protocol temperatures that are absent from the SOP.
    missing_temps = protocol_temps - sop_temps
    # Exclude non-PCR storage temperatures such as -20, -80, and 2-8 C.
    pcr_relevant = {
        t for t in missing_temps if 20 <= int(t) <= 105 and int(t) != 25
    }
    if pcr_relevant:
        errors.append(
            f"[PCR completeness] The protocol contains temperatures "
            f"{', '.join(sorted(pcr_relevant, key=int))} C that are absent "
            "from the SOP. Verify that the complete PCR program was transcribed."
        )


def check_barcode_numbers(sop_text: str, protocol_text: str, errors: list):
    """Check that barcode identifiers agree with the source protocol."""
    protocol_barcodes = set(
        re.findall(r"[Bb]arcode\s*#?\s*(\d+)", protocol_text)
    )
    sop_barcodes = set(
        re.findall(r"[Bb]arcode\s*#?\s*(\d+)", sop_text)
    )

    if protocol_barcodes and sop_barcodes:
        sop_only = sop_barcodes - protocol_barcodes
        if sop_only:
            errors.append(
                f"[Barcode] The SOP uses barcode numbers "
                f"{', '.join(sorted(sop_only, key=int))}, but those numbers "
                "do not appear in the source protocol. Verify their provenance."
            )


def extract_volumes(text: str) -> dict:
    """Extract the set of per-sample working volumes for each reagent.

    Volume alignment compares the physical amount added per sample. It excludes
    batch stock-preparation rows, whose values include sample count and overage,
    and pipette-mixing stroke volumes, which are not reagent additions. Values
    are normalized as floats so representations such as ``35`` and ``35.0``
    compare identically.
    """
    volumes: dict = {}

    def _add(name: str, vol: str) -> None:
        name = name.strip()
        if len(name) > 3:
            try:
                volumes.setdefault(name.lower(), set()).add(float(vol))
            except ValueError:
                pass

    for line in text.splitlines():
        if "\u914d\u5236" in line:
            continue  # Batch preparation volume is not a per-sample working volume.
        # Remove pipette-mixing stroke volumes before parsing reagent additions.
        scrub = re.sub(r"\u5438\u6392\u4f53\u79ef\s*\d+(?:\.\d+)?\s*[μu]L", " ", line)
        # Pattern 1: numeric volume followed by a reagent name.
        for m in re.finditer(
            r"(\d+(?:\.\d+)?)\s*[μu]L\s+([A-Za-z][A-Za-z0-9\s]{2,30}?)(?=[，。\n(（])",
            scrub,
        ):
            _add(m.group(2), m.group(1))
        # Pattern 2: reagent name followed by a numeric volume.
        for m in re.finditer(
            r"([A-Za-z][A-Za-z0-9\s]{2,30}?)\s+(\d+(?:\.\d+)?)\s*[μu]L",
            scrub,
        ):
            _add(m.group(1), m.group(2))
    return volumes


def _format_volume(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else str(value)


def check_volume_alignment(
    sop_text: str, protocol_text: str, errors: list
):
    """Check that each key SOP volume is attested by the source protocol.

    A reagent may have several legitimate protocol volumes. An SOP value is
    aligned when it appears in any protocol context for that reagent; only an
    unattested value is a mismatch. This avoids comparing a batch preparation
    quantity with its per-sample working volume.
    """
    protocol_vols = extract_volumes(protocol_text)
    sop_vols = extract_volumes(sop_text)

    if not protocol_vols:
        return

    # Some protocols explicitly defer a volume to expert review. Such a step has
    # no protocol ground truth, so its recorded estimate is reviewed later rather
    # than failed during the build. Explicit protocol values remain blocking.
    _defer_markers = ("\u9700\u8981\u4e13\u5bb6\u786e\u8ba4", "\u9700\u4e13\u5bb6\u786e\u8ba4", "\u5f85\u786e\u8ba4", "\u5f85\u4e13\u5bb6\u786e\u8ba4")
    deferred_lines = [
        line.lower()
        for line in protocol_text.splitlines()
        if any(mk in line for mk in _defer_markers)
    ]

    mismatches = []
    for name, s_set in sop_vols.items():
        p_set = protocol_vols.get(name)
        if not p_set:
            continue
        if any(name in dl for dl in deferred_lines):
            continue  # The protocol explicitly defers this reagent to expert review.
        unattested = s_set - p_set
        if unattested:
            mismatches.append(
                (
                    name,
                    ", ".join(_format_volume(v) for v in sorted(p_set)),
                    ", ".join(_format_volume(v) for v in sorted(unattested)),
                )
            )

    if mismatches:
        detail = "; ".join(
            f"{n}: protocol-attested={pv}uL vs SOP={sv}uL"
            for n, pv, sv in mismatches[:10]
        )
        errors.append(
            "[Parameter alignment] The following SOP reagent volumes have no "
            "matching value in the protocol. Check for overage or transcription "
            f"errors: {detail}"
        )


def check_pcr_cycle_count(
    sop_text: str, protocol_text: str, errors: list
):
    """Check that PCR cycle counts agree with the source protocol."""
    # Extract cycle counts from the protocol.
    protocol_cycles = re.findall(
        r"(\d+)\s*(?:cycle|cycles|\u6b21\u5faa\u73af|\u5faa\u73af)", protocol_text, re.IGNORECASE
    )
    # Extract cycle counts from the SOP.
    sop_cycles = re.findall(
        r"(?:\u5171?\u5faa\u73af|cycle)\s*(\d+)\s*\u6b21|(\d+)\s*(?:cycle|cycles|\u6b21\u5faa\u73af|\u5faa\u73af)",
        sop_text, re.IGNORECASE,
    )
    sop_cycle_nums = set()
    for groups in sop_cycles:
        for g in groups:
            if g:
                sop_cycle_nums.add(g)

    protocol_cycle_nums = set(protocol_cycles)

    if protocol_cycle_nums and sop_cycle_nums:
        sop_only = sop_cycle_nums - protocol_cycle_nums
        if sop_only:
            errors.append(
                f"[PCR cycle count] The SOP uses cycle counts "
                f"{', '.join(sorted(sop_only, key=int))}, which are not present "
                "in the protocol. Protocol cycle counts: "
                f"{', '.join(sorted(protocol_cycle_nums, key=int))}. "
                "Verify that the values were transcribed correctly."
            )


def _sha256_file(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def _experimental_scalar_snapshot(manifest: dict) -> dict:
    """Independently derive every protocol-affecting scalar marker."""

    snapshot = {}

    def visit(pointer, value):
        if isinstance(value, dict):
            for key in sorted(value):
                if key == "provenance":
                    continue
                visit(f"{pointer}/{key}", value[key])
        elif isinstance(value, list):
            for index, item in enumerate(value):
                visit(f"{pointer}/{index}", item)
        elif isinstance(value, (str, int, float, bool)) or value is None:
            snapshot[pointer] = value

    for section in ("identity", "design", "vector", "error_correction"):
        payload = dict(manifest.get(section) or {})
        payload.pop("provenance", None)
        payload.pop("sequence_identity_artifact", None)
        payload.pop("sequence_identity_approval_artifact", None)
        payload.pop("sequence_identity_binding", None)
        visit(f"/{section}", payload)
    visit("/protocol_parameters", manifest.get("protocol_parameters") or {})
    return snapshot


def _semantic_snapshot_json(manifest: dict) -> str:
    return json.dumps(
        _experimental_scalar_snapshot(manifest),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _semantic_snapshot_sha256(manifest: dict) -> str:
    return "sha256:" + hashlib.sha256(
        _semantic_snapshot_json(manifest).encode("utf-8")
    ).hexdigest()


def check_parameter_manifest_alignment(
    sop_text: str,
    manifest_path: str,
    errors: list,
    protocol_path: str | None = None,
    review_payload_path: str | None = None,
) -> None:
    """Check scientific parameters against the frozen design truth.

    This is intentionally value-based.  Passing headings or mentioning a Phase
    cannot compensate for a wrong length, branch decision, or mass formula.
    """

    path = Path(manifest_path).resolve()
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        errors.append(f"[Parameter manifest] Could not read the manifest: {exc}")
        return

    project_root = Path(__file__).resolve().parents[3]
    if str(project_root) not in sys.path:
        sys.path.insert(0, str(project_root))
    try:
        from contracts.code_design import (
            ManualSopReviewPayload,
            ProtocolParameterManifest,
        )

        manifest = ProtocolParameterManifest.model_validate(manifest).model_dump(
            mode="json"
        )
    except Exception as exc:
        errors.append(f"[Parameter manifest] Shared-contract validation failed: {exc}")
        return

    if review_payload_path:
        try:
            review_payload_raw = json.loads(
                Path(review_payload_path).resolve().read_text(encoding="utf-8")
            )
            review_payload = ManualSopReviewPayload.model_validate(
                review_payload_raw
            )
            review_payload.assert_matches_parameter_manifest(manifest)
        except Exception as exc:
            errors.append(
                "[Review payload] Correction disclosure does not match the "
                f"parameter manifest: {exc}"
            )

    if manifest.get("schema_version") != "protocol_parameter_manifest.v1":
        errors.append("[Parameter manifest] Unsupported schema_version.")
        return
    if manifest.get("workflow_type") != "PCA_ASSEMBLY_V1":
        errors.append("[Parameter manifest] Only PCA_ASSEMBLY_V1 is supported.")
    if manifest.get("status") != "ready" or manifest.get("unresolved"):
        errors.append("[Parameter manifest] The manifest is not ready or still has unresolved fields.")

    policy = manifest.get("parameter_policy") or {}
    policy_rel = str(policy.get("resource_path") or "")
    expected_policy_rel = (
        "skills/protocol-to-manual-sop/contracts/"
        "pca_assembly_v1_parameter_policy.json"
    )
    if policy_rel != expected_policy_rel:
        errors.append("[Parameter manifest] The product PCA parameter policy is not bound.")
    else:
        policy_path = (project_root / policy_rel).resolve()
        try:
            policy_path.relative_to(project_root)
        except ValueError:
            errors.append("[Parameter manifest] The parameter-policy path escapes the project root.")
        else:
            if not policy_path.is_file() or policy.get("sha256") != _sha256_file(
                policy_path
            ):
                errors.append("[Parameter manifest] Product PCA parameter-policy hash mismatch.")
            else:
                try:
                    policy_payload = json.loads(
                        policy_path.read_text(encoding="utf-8")
                    )
                except (OSError, json.JSONDecodeError) as exc:
                    errors.append(f"[Parameter manifest] Could not read the product PCA parameter policy: {exc}")
                else:
                    manifest_parameters = manifest.get("protocol_parameters") or {}
                    for group, expected_values in (
                        policy_payload.get("parameters") or {}
                    ).items():
                        actual_values = manifest_parameters.get(group) or {}
                        for field, expected in expected_values.items():
                            actual = actual_values.get(field)
                            if isinstance(expected, (int, float)) and not isinstance(
                                expected, bool
                            ):
                                matches = isinstance(actual, (int, float)) and math.isclose(
                                    float(actual), float(expected), abs_tol=1e-9
                                )
                            else:
                                matches = actual == expected
                            if not matches:
                                errors.append(
                                    "[Parameter manifest] Parameter differs from product policy: "
                                    f"{group}.{field} expected={expected!r} actual={actual!r}"
                                )

    workspace = path.parent
    for artifact in manifest.get("source_artifacts") or []:
        source_path = (workspace / str(artifact.get("path") or "")).resolve()
        try:
            source_path.relative_to(workspace)
        except ValueError:
            errors.append(f"[Parameter manifest] Source-artifact path escapes the workspace: {artifact.get('path')}")
            continue
        if not source_path.is_file():
            errors.append(f"[Parameter manifest] Source artifact is missing: {artifact.get('path')}")
        elif artifact.get("sha256") != _sha256_file(source_path):
            errors.append(f"[Parameter manifest] Source-artifact hash mismatch: {source_path.name}")

    roles = {
        artifact.get("role") for artifact in manifest.get("source_artifacts") or []
    }
    identity_binding = (manifest.get("identity") or {}).get(
        "sequence_identity_binding"
    ) or {}
    if "sequence_identity" in roles and identity_binding.get("status") not in {
        "direct",
        "derived_through_optimization",
    }:
        errors.append("[Parameter manifest] SequenceIdentityV3 is not bound to the actual Primerize input.")

    identity = manifest.get("identity") or {}
    design = manifest.get("design") or {}
    vector = manifest.get("vector") or {}
    parameters = manifest.get("protocol_parameters") or {}
    core_insert_length = int(identity.get("sequence_length_bp") or 0)
    gene_length = int(
        design.get("assembly_target_length_bp") or core_insert_length
    )
    primer_count = int(design.get("primer_count") or 0)
    vector_length = int(vector.get("length_bp") or 0)
    linearized_vector_length = int(
        ((vector.get("linearization") or {}).get("linearized_length_bp")) or 0
    )
    snapshot_hash = _semantic_snapshot_sha256(manifest)
    if f"Parameter semantic snapshot: {snapshot_hash}" not in sop_text:
        errors.append("[Parameter manifest] SOP semantic-snapshot hash does not match the manifest.")
    snapshot_match = re.search(
        r"`protocol_parameter_semantic_snapshot\.v1`\s*\n\s*```json\s*\n(.*?)\n```",
        sop_text,
        re.DOTALL,
    )
    if snapshot_match is None:
        errors.append("[Parameter manifest] The SOP is missing its value-by-value experimental-parameter snapshot.")
    else:
        try:
            observed_snapshot = json.loads(snapshot_match.group(1))
        except json.JSONDecodeError as exc:
            errors.append(f"[Parameter manifest] The SOP value snapshot is not valid JSON: {exc}")
        else:
            expected_snapshot = _experimental_scalar_snapshot(manifest)
            if observed_snapshot != expected_snapshot:
                errors.append("[Parameter manifest] The SOP value snapshot does not match the manifest.")

    pool = parameters.get("oligo_pool") or {}
    pool_total = float(pool.get("total_volume_ul") or 0)
    extension = int((parameters.get("pca") or {}).get("extension_seconds") or 0)
    pca = parameters.get("pca") or {}
    pca_cycles = int(pca.get("cycles") or 0)
    pca_annealing = float(pca.get("annealing_temperature_c") or 0)
    pca_extension_c = float(pca.get("extension_temperature_c") or 0)
    bead = parameters.get("bead_cleanup") or {}
    post = parameters.get("post_pcr") or {}
    colony = parameters.get("colony_pcr") or {}
    annealing = int(colony.get("annealing_temperature_c") or 0)
    colony_extension = int(colony.get("extension_seconds") or 0)
    colony_extension_c = float(colony.get("extension_temperature_c") or 0)
    gibson = parameters.get("gibson") or {}
    transformation = parameters.get("transformation") or {}
    handling = parameters.get("handling") or {}
    vector_mass = float(gibson.get("vector_target_mass_ng") or 0)
    insert_mass = float(gibson.get("insert_target_mass_ng") or 0)
    insert_length = int((vector.get("post_pcr_insert") or {}).get("length_bp") or 0)
    for field, expected in {
        "assembly_method": "clonexpress_ii",
        "kit_vendor": "Vazyme",
        "kit_name": "ClonExpress II One Step Cloning Kit",
        "kit_catalog": "C112",
    }.items():
        if gibson.get(field) != expected:
            errors.append(
                f"[Parameter manifest] Incorrect ClonExpress II product binding: {field}={gibson.get(field)!r}"
            )
    for field, expected in {
        "competent_cell_vendor": "Vazyme",
        "competent_cell_name": "Fast-T1 Chemically Competent Cell",
        "competent_cell_catalog": "C505",
    }.items():
        if transformation.get(field) != expected:
            errors.append(
                f"[Parameter manifest] Incorrect competent-cell product binding: {field}={transformation.get(field)!r}"
            )

    literal_checks = {
        "core_insert_length_bp": f"{core_insert_length} bp",
        "assembly_target_length_bp": f"{gene_length} bp",
        "primer_count": f"{primer_count} oligos",
        "vector_name": str(vector.get("name") or ""),
        "vector_length_bp": f"{vector_length} bp",
        "oligo_pool_total": f"{pool_total:g} μL",
        "PCA_extension": f"{pca_extension_c:g}°C for {extension} sec",
        "PCA_cycles": f"for {pca_cycles} cycles",
        "PCA_annealing": f"{pca_annealing:g}°C",
        "PCA_beads": f"Add {float(bead.get('pca_bead_volume_ul') or 0):g} μL beads",
        "bead_wash": (
            f"{float(bead.get('wash_volume_ul') or 0):g} μL "
            f"{float(bead.get('ethanol_percent') or 0):g}% ethanol"
        ),
        "colony_annealing": (
            f"{annealing}°C for {int(colony.get('annealing_seconds') or 0)} sec"
        ),
        "colony_extension": f"{colony_extension_c:g}°C for {colony_extension} sec",
        "ClonExpress_vector_mass": f"{vector_mass:g} ÷ C_vector",
        "ClonExpress_insert_mass": f"{insert_mass:g} ÷ C_insert",
        "ClonExpress_components": (
            f"{float(gibson.get('buffer_ul') or 0):g} μL 5× CE II Buffer"
        ),
        "ClonExpress_incubation": (
            f"{float(gibson.get('incubation_temperature_c') or 0):g}°C heat block "
            f"and incubate for {int(gibson.get('incubation_minutes') or 0)} min"
        ),
        "ClonExpress_cooling": (
            "cool **Tube#ASSEMBLY** on ice for "
            f"{int(gibson.get('post_reaction_ice_cooling_minutes') or 0)} min"
        ),
        "ClonExpress_deadline": (
            "within "
            f"{int(gibson.get('transformation_deadline_minutes') or 0)} min after the reaction"
        ),
        "competent_cell_product": "Vazyme Fast-T1 Chemically Competent Cell (C505)",
        "transformation_heat_shock": (
            f"{float(transformation.get('heat_shock_temperature_c') or 0):g}°C "
            f"water bath for {int(transformation.get('heat_shock_seconds') or 0)} sec"
        ),
        "handling_short_spin": (
            f"Short-spin for {int(handling.get('short_spin_seconds') or 0)} sec"
        ),
    }
    for name, literal in literal_checks.items():
        if not literal or literal not in sop_text:
            errors.append(f"[Parameter manifest] The SOP is missing the canonical value for {name}: {literal}")

    vector_pmol = float(gibson.get("vector_target_pmol") or 0)
    insert_pmol = float(gibson.get("insert_target_pmol") or 0)
    mass_factor = float(gibson.get("dsdna_mass_ng_per_pmol_bp") or 0)
    if not math.isclose(
        vector_mass,
        vector_pmol * linearized_vector_length * mass_factor,
        abs_tol=0.001,
    ):
        errors.append("[Parameter manifest] ClonExpress II vector-mass derivation mismatch.")
    if not math.isclose(
        insert_mass, insert_pmol * insert_length * mass_factor, abs_tol=0.001
    ):
        errors.append("[Parameter manifest] ClonExpress II insert-mass derivation mismatch.")
    assembly_volume = float(transformation.get("assembly_product_ul") or 0)
    cell_volume = float(transformation.get("competent_cells_ul") or 0)
    max_fraction = float(transformation.get("max_assembly_product_fraction") or 0)
    if assembly_volume <= 0 or assembly_volume > cell_volume * max_fraction:
        errors.append("[Parameter manifest] ClonExpress II product exceeds the C505 competent-cell volume limit.")

    correction = manifest.get("error_correction") or {}
    correction_markers = (
        "T7 Endonuclease",
        "T7 correction",
        "slow-annealing PCA product",
        "T7 \u7ea0\u9519",
        "PCA \u4ea7\u7269\u6162\u9000\u706b",
    )
    if correction.get("recommended") is False:
        leaked = [marker for marker in correction_markers if marker in sop_text]
        if leaked:
            errors.append(
                "[Parameter manifest] correction=false, but the SOP contains an error-correction action."
            )
        if "## Required Stage 1 residual-risk acceptance" in sop_text:
            errors.append(
                "[Parameter manifest] correction=false, but the SOP contains a residual-risk acceptance gate."
            )
    elif correction.get("recommended") is True:
        correction_parameters = parameters.get("error_correction") or {}
        round_assessment = correction.get("round_assessment") or {}
        if correction.get("rounds") != 1:
            errors.append(
                "[Parameter manifest] Only one reviewed T7E1 correction round is supported."
            )
        required_correction_literals = {
            "correction decision": "`recommended=true`, `rounds=1`",
            "PCA concentration": "record `C_PCA` in ng/μL",
            "PCA input formula": (
                f"X = {float(correction_parameters.get('target_dna_ng') or 0):g} ÷ C_PCA"
            ),
            "slow-annealing buffer": (
                f"{float(correction_parameters.get('slow_anneal_buffer_ul') or 0):g} μL T7 10x Reaction Buffer"
            ),
            "slow-annealing total": (
                f"water to {float(correction_parameters.get('slow_anneal_reaction_ul') or 0):g} μL"
            ),
            "digest buffer": (
                f"{float(correction_parameters.get('digest_buffer_ul') or 0):g} μL T7 10x Reaction Buffer"
            ),
            "digest water": (
                f"{float(correction_parameters.get('digest_water_ul') or 0):g} μL Nuclease-free water"
            ),
            "slow-annealed input": (
                f"{float(correction_parameters.get('digest_slow_anneal_product_ul') or 0):g} μL from **Tube#SA-MIX**"
            ),
            "enzyme-last order": (
                f"{float(correction_parameters.get('enzyme_ul') or 0):g} μL T7 Endonuclease I "
                f"({float(correction_parameters.get('enzyme_concentration_u_per_ul') or 0):g} U/μL) last"
            ),
            "corrected template": "**Tube#EC-MIX** last",
        }
        for name, literal in required_correction_literals.items():
            if literal not in sop_text:
                errors.append(
                    f"[Parameter manifest] The correction SOP is missing {name}: {literal}"
                )
        if "Phase 4-6: Not performed" in sop_text:
            errors.append(
                "[Parameter manifest] correction=true, but the SOP contains a skipped-branch marker."
            )
        if round_assessment.get("residual_risk_review_required") is True:
            assessed = round_assessment.get("assessed_rounds")
            executable = round_assessment.get("executable_rounds")
            additional = round_assessment.get("additional_rounds_not_executed")
            review_question = (
                "Do you explicitly accept proceeding with one reviewed T7E1 round while "
                f"{additional} risk-indicated additional round(s) remain unexecuted, "
                "with the associated residual construct-fidelity risk?"
            )
            residual_literals = {
                "residual-risk gate": "## Required Stage 1 residual-risk acceptance",
                "assessed correction rounds": (
                    f"Risk-assessed correction rounds: **{assessed}**."
                ),
                "executable correction rounds": (
                    f"Executable reviewed rounds in this SOP: **{executable}**."
                ),
                "additional unexecuted rounds": (
                    f"Additional rounds not executed: **{additional}**."
                ),
                "explicit residual-risk acceptance": (
                    "Explicit residual-risk acceptance required: **yes**."
                ),
                "residual-risk review question": review_question,
                "residual-risk stop gate": (
                    "Do not start Phase 4 unless the Stage 1 reviewer explicitly "
                    "accepts this residual construct-fidelity risk."
                ),
            }
            for name, literal in residual_literals.items():
                if literal not in sop_text:
                    errors.append(
                        "[Parameter manifest] The correction SOP is missing "
                        f"{name}: {literal}"
                    )
        elif "## Required Stage 1 residual-risk acceptance" in sop_text:
            errors.append(
                "[Parameter manifest] The SOP contains a residual-risk gate, but no additional correction round remains unexecuted."
            )
    else:
        errors.append("[Parameter manifest] error_correction.recommended must be a boolean.")

    if protocol_path:
        source_protocol_path = Path(protocol_path).resolve()
        compiler_path = (
            Path(__file__).resolve().parents[1]
            / "scripts"
            / "compile_protocol_to_manual_sop.py"
        )
        try:
            protocol_text = source_protocol_path.read_text(encoding="utf-8")
            spec = importlib.util.spec_from_file_location(
                "_m4_manual_sop_compiler", compiler_path
            )
            if spec is None or spec.loader is None:
                raise RuntimeError("cannot load deterministic Stage 1 renderer")
            compiler = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(compiler)
            expected_sop = compiler._render_sop(
                gene_name=str(identity.get("gene_id") or ""),
                gene_length=gene_length,
                oligo_count=primer_count,
                vector_name=str(vector.get("name") or ""),
                vector_length=vector_length,
                protocol_name=source_protocol_path.name,
                protocol_temps=compiler._extract_protocol_temps(protocol_text),
                protocol_cycles=compiler._extract_protocol_cycles(protocol_text),
                parameter_manifest=manifest,
            )
        except Exception as exc:
            errors.append(f"[Parameter manifest] Deterministic SOP rerender failed: {exc}")
        else:
            if sop_text.rstrip() != expected_sop.rstrip():
                errors.append(
                    "[Parameter manifest] SOP content differs from the deterministic manifest render; parameter or content tampering was detected."
                )


# ==========================================
# Main entry point.
# ==========================================


def main():
    if len(sys.argv) < 2:
        print(
            f"Usage: {sys.argv[0]} <manual-sop> [protocol] "
            "[parameter-manifest] [review-payload]"
        )
        print("  Providing the protocol enables content-completeness cross-checks.")
        sys.exit(1)

    filepath = sys.argv[1]
    protocol_path = sys.argv[2] if len(sys.argv) >= 3 else None
    parameter_manifest_path = sys.argv[3] if len(sys.argv) >= 4 else None
    review_payload_path = sys.argv[4] if len(sys.argv) >= 5 else None

    text = load_file(filepath)
    errors = []

    print("=== Stage 1 Manual SOP Validator ===")
    print(f"File: {filepath}")
    print(f"Length: {len(text)} characters, {text.count(chr(10))+1} lines")
    if protocol_path:
        print(f"Protocol: {protocol_path}")
    if review_payload_path:
        print(f"Review payload: {review_payload_path}")
    print()

    # Category 1: format checks.
    print("--- Format checks ---")
    check_forbidden_phrases(text, errors)
    check_phase_structure(text, errors)
    check_step_numbering(text, errors)
    check_container_ids(text, errors)
    check_reagent_list(text, errors)
    check_sample_info(text, errors)
    check_thawing_info(text, errors)
    check_stop_points(text, errors)
    check_mix_params(text, errors)
    check_pcr_program(text, errors)
    check_barcode(text, errors)
    check_equipment(text, errors)
    check_multi_sample_expansion(text, errors)
    check_appendix(text, errors)

    format_error_count = len(errors)
    print(f"  Format checks found {format_error_count} issue(s).")
    print()

    # Category 2: content-completeness checks that require the protocol.
    if protocol_path:
        print("--- Content-completeness checks against the protocol ---")
        protocol_text = load_file(protocol_path)
        content_errors_before = len(errors)
        check_phase_vs_protocol(text, protocol_text, errors)
        check_pcr_completeness(text, protocol_text, errors)
        check_pcr_cycle_count(text, protocol_text, errors)
        check_barcode_numbers(text, protocol_text, errors)
        check_volume_alignment(text, protocol_text, errors)
        content_error_count = len(errors) - content_errors_before
        print(f"  Content checks found {content_error_count} issue(s).")
        print()
    else:
        print(
            "--- Content-completeness checks skipped: no protocol provided ---"
        )
        print(
            "  Provide the protocol path to check Phase coverage, PCR programs, "
            "barcode numbers, and related content."
        )
        print()

    if parameter_manifest_path:
        print("--- Protocol parameter-manifest semantic checks ---")
        before = len(errors)
        check_parameter_manifest_alignment(
            text,
            parameter_manifest_path,
            errors,
            protocol_path=protocol_path,
            review_payload_path=review_payload_path,
        )
        print(f"  Parameter-manifest checks found {len(errors) - before} issue(s).")
        print()
    else:
        errors.append("[Parameter manifest] protocol_parameter_manifest.json was not provided.")

    # Report the result.
    if errors:
        print(f"FAIL: Found {len(errors)} issue(s):\n")
        for i, err in enumerate(errors, 1):
            print(f"  {i}. {err}")
        print()
        print("Correct the issues above, then run validation again.")
        sys.exit(1)
    else:
        print("PASS: All Stage 1 manual SOP checks passed.")
        sys.exit(0)


if __name__ == "__main__":
    main()
