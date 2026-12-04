#!/usr/bin/env python3
"""DSCE DNA synthesis complexity assessment."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from typing import Any


def _read_sequence(value: str) -> tuple[str, str]:
    if os.path.isfile(value):
        name = os.path.splitext(os.path.basename(value))[0]
        lines = [line.strip() for line in open(value, encoding="utf-8", errors="ignore") if line.strip()]
        headers = [line[1:] for line in lines if line.startswith(">")]
        seq = "".join(line for line in lines if not line.startswith(">"))
        return (headers[0].split()[0] if headers else name), seq.upper()
    return "sequence", value.upper()


def _gc(seq: str) -> float:
    return (seq.count("G") + seq.count("C")) / len(seq) if seq else 0.0


def _local_gc(seq: str, window: int) -> dict[str, float]:
    if len(seq) <= window:
        val = _gc(seq)
        return {"min": val, "max": val}
    vals = [_gc(seq[i : i + window]) for i in range(0, len(seq) - window + 1, max(1, window // 4))]
    return {"min": min(vals), "max": max(vals)}


def _gc_windows(seq: str, window: int) -> list[dict[str, Any]]:
    if not seq:
        return []
    span = min(window, len(seq))
    step = max(1, span // 4)
    windows: list[dict[str, Any]] = []
    for start in range(0, len(seq) - span + 1, step):
        fragment = seq[start : start + span]
        value = _gc(fragment)
        severity = ""
        if value < 0.20 or value > 0.80:
            severity = "L3"
        elif value < 0.30 or value > 0.70:
            severity = "L2"
        if severity:
            windows.append(
                {
                    "type": "gc_window",
                    "severity": severity,
                    "start_1based": start + 1,
                    "end_1based": start + span,
                    "length": span,
                    "gc": round(value, 4),
                    "message": "local GC outside synthesis comfort range",
                }
            )
    return windows[:50]


def _longest_homopolymer(seq: str) -> int:
    best = 0
    for base in "ATCG":
        for match in re.finditer(f"{base}+", seq):
            best = max(best, len(match.group(0)))
    return best


def _homopolymer_regions(seq: str, warn_at: int = 8) -> list[dict[str, Any]]:
    regions: list[dict[str, Any]] = []
    for base in "ATCG":
        for match in re.finditer(f"{base}+", seq):
            length = len(match.group(0))
            if length < warn_at:
                continue
            regions.append(
                {
                    "type": "homopolymer",
                    "severity": "L3" if length >= 12 else "L2",
                    "start_1based": match.start() + 1,
                    "end_1based": match.end(),
                    "length": length,
                    "motif": base,
                    "message": f"{base} homopolymer length {length}",
                }
            )
    return sorted(regions, key=lambda item: (item["start_1based"], -item["length"]))[:50]


def _longest_direct_repeat(seq: str, k_min: int = 6, k_max: int = 30) -> int:
    best = 0
    for k in range(k_min, min(k_max, len(seq) // 2) + 1):
        seen: set[str] = set()
        for i in range(0, len(seq) - k + 1):
            word = seq[i : i + k]
            if word in seen:
                best = k
                break
            seen.add(word)
    return best


def _direct_repeat_regions(seq: str, k_min: int = 16, k_max: int = 30) -> list[dict[str, Any]]:
    regions: list[dict[str, Any]] = []
    upper = min(k_max, len(seq) // 2)
    for k in range(upper, k_min - 1, -1):
        positions: dict[str, list[int]] = {}
        for idx in range(0, len(seq) - k + 1):
            word = seq[idx : idx + k]
            if "N" in word:
                continue
            positions.setdefault(word, []).append(idx)
        repeated = [(word, starts) for word, starts in positions.items() if len(starts) > 1]
        if not repeated:
            continue
        for word, starts in repeated[:20]:
            for start in starts[:8]:
                regions.append(
                    {
                        "type": "direct_repeat",
                        "severity": "L3" if k >= 24 else "L2",
                        "start_1based": start + 1,
                        "end_1based": start + k,
                        "length": k,
                        "motif": word,
                        "occurrence_count": len(starts),
                        "message": f"direct repeat {k} bp occurs {len(starts)} times",
                    }
                )
        break
    return sorted(regions, key=lambda item: (item["start_1based"], -item["length"]))[:80]


def _revcomp(seq: str) -> str:
    return seq.translate(str.maketrans("ATCG", "TAGC"))[::-1]


def _longest_palindrome(seq: str, k_min: int = 6, k_max: int = 30) -> int:
    best = 0
    for k in range(k_min, min(k_max, len(seq)) + 1):
        for i in range(0, len(seq) - k + 1):
            word = seq[i : i + k]
            if _revcomp(word) in seq[i + 1 :]:
                best = k
                break
    return best


def _palindrome_regions(seq: str, k_min: int = 14, k_max: int = 30) -> list[dict[str, Any]]:
    regions: list[dict[str, Any]] = []
    for k in range(min(k_max, len(seq)), k_min - 1, -1):
        for i in range(0, len(seq) - k + 1):
            word = seq[i : i + k]
            mate_index = seq.find(_revcomp(word), i + 1)
            if mate_index < 0:
                continue
            severity = "L3" if k >= 20 else "L2"
            regions.append(
                {
                    "type": "reverse_complement_repeat",
                    "severity": severity,
                    "start_1based": i + 1,
                    "end_1based": i + k,
                    "length": k,
                    "paired_start_1based": mate_index + 1,
                    "paired_end_1based": mate_index + k,
                    "message": f"reverse-complement repeat/hairpin candidate {k} bp",
                }
            )
            regions.append(
                {
                    "type": "reverse_complement_repeat",
                    "severity": severity,
                    "start_1based": mate_index + 1,
                    "end_1based": mate_index + k,
                    "length": k,
                    "paired_start_1based": i + 1,
                    "paired_end_1based": i + k,
                    "message": f"reverse-complement repeat/hairpin candidate {k} bp",
                }
            )
            return regions
    return regions


def _vienna_energy(seq: str) -> tuple[float | None, str | None]:
    try:
        import RNA  # type: ignore
    except Exception:
        return None, "ViennaRNA unavailable; used palindrome fallback"
    rna = seq.replace("T", "U")
    _structure, energy = RNA.fold(rna[:500])
    return float(energy), None


def _file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return "sha256:" + digest.hexdigest()


def _issue_regions(seq: str, window: int, energy: float | None) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    issues.extend(_gc_windows(seq, window))
    issues.extend(_homopolymer_regions(seq))
    issues.extend(_direct_repeat_regions(seq))
    issues.extend(_palindrome_regions(seq))
    if energy is not None and energy < -12:
        issues.append(
            {
                "type": "secondary_structure",
                # Global MFE scales strongly with folded sequence length. It is
                # useful as an advisory signal, but it is not a standalone DNA
                # synthesis blocker without a localized DNA-specific issue.
                "severity": "L2",
                "start_1based": 1,
                "end_1based": min(len(seq), 500),
                "length": min(len(seq), 500),
                "vienna_mfe_kcal_mol": round(energy, 2),
                "message": (
                    "advisory RNA-fold signal in the first 500 nt; global MFE "
                    "is length-dependent and is not a standalone synthesis block"
                ),
            }
        )
    severity_rank = {"L3": 0, "L2": 1, "L1": 2}
    return sorted(
        issues,
        key=lambda item: (
            severity_rank.get(str(item.get("severity")), 9),
            int(item.get("start_1based") or 0),
            str(item.get("type") or ""),
        ),
    )


def _repair_plan(grade: str, issues: list[dict[str, Any]]) -> dict[str, Any]:
    issue_types = {str(issue.get("type") or "") for issue in issues}
    actions: list[dict[str, Any]] = []
    if "gc_window" in issue_types:
        actions.append(
            {
                "action": "codon_reoptimize_gc_windows",
                "tool": "dnachisel-optimizer",
                "reason": "adjust global/local GC before primer design",
            }
        )
    if "homopolymer" in issue_types:
        actions.append(
            {
                "action": "break_homopolymers_with_synonymous_changes",
                "tool": "dnachisel-optimizer",
                "reason": "reduce polymerase slippage and synthesis dropout risk",
            }
        )
    if "direct_repeat" in issue_types:
        actions.append(
            {
                "action": "reduce_direct_repeats_or_split_blocks",
                "tool": "dnachisel-optimizer + hierarchical-split",
                "reason": "avoid repeated junctions and misassembly",
            }
        )
    if "reverse_complement_repeat" in issue_types or "secondary_structure" in issue_types:
        actions.append(
            {
                "action": "reduce_hairpin_or_choose_alternate_split_sites",
                "tool": "dnachisel-optimizer + primerize-pca",
                "reason": "lower secondary-structure risk before oligo ordering",
            }
        )

    if not actions:
        actions.append(
            {
                "action": "continue_to_downstream_design",
                "tool": "primerize-pca",
                "reason": "no blocking DSCE issue detected",
            }
        )

    return {
        "schema_version": "dsce_repair_plan.v1",
        "next_step": (
            "repair_before_primerize"
            if grade == "L3"
            else "review_before_ordering"
            if grade == "L2"
            else "continue"
        ),
        "blocks_downstream_execution": grade == "L3",
        "requires_coding_context_for_synonymous_repair": any(
            item["action"].startswith(("codon", "break_homopolymers"))
            for item in actions
        ),
        "recommended_actions": actions,
    }


def _metric_summary(seq: str, window: int) -> dict[str, Any]:
    local = _local_gc(seq, window)
    energy, _warn = _vienna_energy(seq)
    return {
        "sequence_length": len(seq),
        "gc": round(_gc(seq), 4),
        "local_gc_min": round(local["min"], 4),
        "local_gc_max": round(local["max"], 4),
        "longest_homopolymer": _longest_homopolymer(seq),
        "longest_direct_repeat": _longest_direct_repeat(seq),
        "longest_reverse_complement_repeat": _longest_palindrome(seq),
        "vienna_mfe_kcal_mol": energy,
    }


def assess(seq: str, window: int) -> dict[str, Any]:
    seq = re.sub(r"[^ATCGN]", "", seq.upper())
    warnings: list[str] = []
    local = _local_gc(seq, window)
    energy, warn = _vienna_energy(seq)
    if warn:
        warnings.append(warn)
    homopolymer = _longest_homopolymer(seq)
    direct_repeat = _longest_direct_repeat(seq)
    palindrome = _longest_palindrome(seq)

    grade = "L1"
    reasons: list[str] = []
    if _gc(seq) < 0.30 or _gc(seq) > 0.70 or local["min"] < 0.20 or local["max"] > 0.80:
        grade = "L2"
        reasons.append("GC content outside standard range")
    if homopolymer >= 8 or direct_repeat >= 16 or palindrome >= 14:
        grade = "L2"
        reasons.append("repeat/homopolymer/palindrome risk")
    if _gc(seq) < 0.20 or _gc(seq) > 0.80 or homopolymer >= 12 or direct_repeat >= 24 or palindrome >= 20:
        grade = "L3"
        reasons.append("high-complexity sequence; expert review recommended")
    if energy is not None and energy < -12:
        if grade == "L1":
            grade = "L2"
        reasons.append("advisory predicted RNA secondary-structure signal")
        warnings.append(
            "ViennaRNA global MFE is length-dependent and does not independently "
            "create an L3 DNA-synthesis block."
        )

    issues = _issue_regions(seq, window, energy)
    return {
        "schema_version": "dsce_report.v2",
        "sequence_length": len(seq),
        "difficulty_grade": grade,
        "requires_expert_review": grade == "L3",
        "reasons": reasons,
        "metrics": {
            "gc": round(_gc(seq), 4),
            "local_gc_min": round(local["min"], 4),
            "local_gc_max": round(local["max"], 4),
            "longest_homopolymer": homopolymer,
            "longest_direct_repeat": direct_repeat,
            "longest_reverse_complement_repeat": palindrome,
            "vienna_mfe_kcal_mol": energy,
        },
        "issue_regions": issues,
        "repair_plan": _repair_plan(grade, issues),
        "warnings": warnings,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", default="")
    parser.add_argument("--compare-to", default="", help="Optional repaired/optimized sequence to compare against the input")
    parser.add_argument("--window", type=int, default=100)
    args = parser.parse_args()
    try:
        name, seq = _read_sequence(args.input)
        payload = {"status": "success", "sequence_id": name, **assess(seq, args.window)}
        if args.compare_to:
            compare_name, compare_seq = _read_sequence(args.compare_to)
            payload["comparison"] = {
                "schema_version": "dsce_metric_comparison.v1",
                "before_sequence_id": name,
                "after_sequence_id": compare_name,
                "before": _metric_summary(re.sub(r"[^ATCGN]", "", seq.upper()), args.window),
                "after": _metric_summary(re.sub(r"[^ATCGN]", "", compare_seq.upper()), args.window),
            }
        if args.output:
            with open(args.output, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
            printed_payload = {
                **payload,
                "output_artifacts": [
                    {
                        "role": "dsce_report",
                        "path": os.path.abspath(args.output),
                        "sha256": _file_sha256(args.output),
                        "schema_version": "dsce_report.v2",
                    }
                ],
            }
        else:
            printed_payload = payload
        print(json.dumps(printed_payload, ensure_ascii=False, indent=2))
    except Exception as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False, indent=2))
        sys.exit(1)


if __name__ == "__main__":
    main()
