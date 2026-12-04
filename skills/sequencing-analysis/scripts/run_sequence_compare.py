#!/usr/bin/env python3
"""Compare observed sequence reads/consensus to a reference sequence."""

from __future__ import annotations

import argparse
from difflib import SequenceMatcher
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any


def _detect_input_type(path: str) -> str:
    suffix = os.path.splitext(path)[1].lower()
    if suffix in {".ab1", ".abi"}:
        return "sanger_ab1"
    try:
        with open(path, "rb") as fh:
            first = fh.read(1)
        if first == b"@":
            return "fastq"
        if first == b">":
            return "fasta"
    except OSError:
        pass
    return "raw_sequence"


def _read_ab1(path: str) -> tuple[str, str]:
    try:
        from Bio import SeqIO  # type: ignore
    except Exception as exc:
        raise RuntimeError("Biopython is required to parse Sanger AB1 files") from exc
    record = SeqIO.read(path, "abi")
    return record.id or os.path.splitext(os.path.basename(path))[0], re.sub(
        r"[^ATCGN]",
        "",
        str(record.seq).upper(),
    )


def _read_first_sequence(path: str) -> tuple[str, str, str]:
    name = os.path.splitext(os.path.basename(path))[0]
    input_type = _detect_input_type(path)
    if input_type == "sanger_ab1":
        ab1_name, ab1_seq = _read_ab1(path)
        return ab1_name, ab1_seq, input_type

    seq: list[str] = []
    with open(path, encoding="utf-8", errors="ignore") as fh:
        first = fh.readline().strip()
        fh.seek(0)
        if first.startswith("@"):
            lines = [line.strip() for line in fh if line.strip()]
            if len(lines) >= 2:
                return name, re.sub(r"[^ATCGN]", "", lines[1].upper()), "fastq"
        header = ""
        for line in fh:
            line = line.strip()
            if not line:
                continue
            if line.startswith(">") and not header:
                header = line[1:].split()[0]
            elif not line.startswith(">"):
                seq.append(line)
    return header or name, re.sub(r"[^ATCGN]", "", "".join(seq).upper()), input_type


def _mutation_summary(mutations: list[dict[str, Any]]) -> dict[str, int]:
    snp = sum(1 for item in mutations if item["type"] == "substitution")
    insertions = sum(1 for item in mutations if item["type"] == "insertion")
    deletions = sum(1 for item in mutations if item["type"] == "deletion")
    return {
        "mutation_count": len(mutations),
        "snp_count": snp,
        "insertion_count": insertions,
        "deletion_count": deletions,
        "indel_count": insertions + deletions,
    }


def _single_window_compare(ref: str, query: str) -> dict[str, Any] | None:
    """Detect substitutions or one compact indel without repeat-induced drift."""

    if ref == query:
        summary = _mutation_summary([])
        return {
            "alignment_engine": "python_single_window",
            "identity": 1.0,
            "coverage": 1.0 if ref else 0.0,
            "matches": len(ref),
            "covered_reference_bases": len(ref),
            "indel_delta_bp": len(query) - len(ref),
            **summary,
            "mismatches_preview": [],
            "mutations": [],
        }

    prefix = 0
    max_prefix = min(len(ref), len(query))
    while prefix < max_prefix and ref[prefix] == query[prefix]:
        prefix += 1

    suffix = 0
    while (
        suffix < len(ref) - prefix
        and suffix < len(query) - prefix
        and ref[len(ref) - suffix - 1] == query[len(query) - suffix - 1]
    ):
        suffix += 1

    ref_mid = ref[prefix : len(ref) - suffix if suffix else len(ref)]
    query_mid = query[prefix : len(query) - suffix if suffix else len(query)]

    if len(ref_mid) > 50 and len(query_mid) > 50 and len(ref_mid) != len(query_mid):
        return None

    mutations: list[dict[str, Any]] = []
    matches = prefix + suffix
    covered_ref_bases = prefix + suffix

    if len(ref_mid) == len(query_mid):
        covered_ref_bases += len(ref_mid)
        for offset, (ref_base, query_base) in enumerate(zip(ref_mid, query_mid)):
            if ref_base == query_base:
                matches += 1
                continue
            mutations.append(
                {
                    "type": "substitution",
                    "position_1based": prefix + offset + 1,
                    "reference": ref_base,
                    "observed": query_base,
                }
            )
    elif ref_mid and not query_mid:
        terminal_gap = prefix == 0 or prefix + len(ref_mid) == len(ref)
        if not terminal_gap:
            covered_ref_bases += len(ref_mid)
            mutations.append(
                {
                    "type": "deletion",
                    "position_1based": prefix + 1,
                    "reference": ref_mid,
                    "observed": "",
                    "length": len(ref_mid),
                }
            )
    elif query_mid and not ref_mid:
        mutations.append(
            {
                "type": "insertion",
                "after_position_1based": prefix,
                "reference": "",
                "observed": query_mid,
                "length": len(query_mid),
            }
        )
    else:
        paired = min(len(ref_mid), len(query_mid))
        covered_ref_bases += len(ref_mid)
        for offset in range(paired):
            if ref_mid[offset] == query_mid[offset]:
                matches += 1
            else:
                mutations.append(
                    {
                        "type": "substitution",
                        "position_1based": prefix + offset + 1,
                        "reference": ref_mid[offset],
                        "observed": query_mid[offset],
                    }
                )
        if len(ref_mid) > paired:
            mutations.append(
                {
                    "type": "deletion",
                    "position_1based": prefix + paired + 1,
                    "reference": ref_mid[paired:],
                    "observed": "",
                    "length": len(ref_mid) - paired,
                }
            )
        if len(query_mid) > paired:
            mutations.append(
                {
                    "type": "insertion",
                    "after_position_1based": prefix + paired,
                    "reference": "",
                    "observed": query_mid[paired:],
                    "length": len(query_mid) - paired,
                }
            )

    summary = _mutation_summary(mutations)
    identity = matches / max(len(ref), len(query), 1)
    coverage = covered_ref_bases / len(ref) if ref else 0.0
    return {
        "alignment_engine": "python_single_window",
        "identity": round(identity, 5),
        "coverage": round(coverage, 5),
        "matches": matches,
        "covered_reference_bases": covered_ref_bases,
        "indel_delta_bp": len(query) - len(ref),
        **summary,
        "mismatches_preview": [
            item for item in mutations if item["type"] == "substitution"
        ][:50],
        "mutations": mutations[:200],
    }


def _variant_compare(ref: str, query: str) -> dict[str, Any]:
    compact = _single_window_compare(ref, query)
    if compact is not None:
        return compact

    matcher = SequenceMatcher(a=ref, b=query, autojunk=False)
    mutations: list[dict[str, Any]] = []
    matches = 0
    covered_ref_bases = 0

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            span = i2 - i1
            matches += span
            covered_ref_bases += span
            continue

        if tag == "replace":
            ref_part = ref[i1:i2]
            query_part = query[j1:j2]
            paired = min(len(ref_part), len(query_part))
            covered_ref_bases += len(ref_part)
            for offset in range(paired):
                mutations.append(
                    {
                        "type": "substitution",
                        "position_1based": i1 + offset + 1,
                        "reference": ref_part[offset],
                        "observed": query_part[offset],
                    }
                )
            if len(ref_part) > paired:
                deleted = ref_part[paired:]
                mutations.append(
                    {
                        "type": "deletion",
                        "position_1based": i1 + paired + 1,
                        "reference": deleted,
                        "observed": "",
                        "length": len(deleted),
                    }
                )
            if len(query_part) > paired:
                inserted = query_part[paired:]
                mutations.append(
                    {
                        "type": "insertion",
                        "after_position_1based": i1 + paired,
                        "reference": "",
                        "observed": inserted,
                        "length": len(inserted),
                    }
                )
            continue

        if tag == "delete":
            deleted = ref[i1:i2]
            terminal_gap = i1 == 0 or i2 == len(ref)
            if not terminal_gap:
                covered_ref_bases += len(deleted)
                mutations.append(
                    {
                        "type": "deletion",
                        "position_1based": i1 + 1,
                        "reference": deleted,
                        "observed": "",
                        "length": len(deleted),
                    }
                )
            continue

        if tag == "insert":
            inserted = query[j1:j2]
            mutations.append(
                {
                    "type": "insertion",
                    "after_position_1based": i1,
                    "reference": "",
                    "observed": inserted,
                    "length": len(inserted),
                }
            )

    summary = _mutation_summary(mutations)
    identity = matches / max(len(ref), len(query), 1)
    coverage = covered_ref_bases / len(ref) if ref else 0.0
    return {
        "alignment_engine": "python_sequence_matcher",
        "identity": round(identity, 5),
        "coverage": round(coverage, 5),
        "matches": matches,
        "covered_reference_bases": covered_ref_bases,
        "indel_delta_bp": len(query) - len(ref),
        **summary,
        "mismatches_preview": [
            item for item in mutations if item["type"] == "substitution"
        ][:50],
        "mutations": mutations[:200],
    }


def _write_fasta(path: str, name: str, seq: str) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(f">{name}\n")
        for idx in range(0, len(seq), 80):
            fh.write(seq[idx : idx + 80] + "\n")


def _parse_cs_tag(cs: str, ref_start_0based: int) -> list[dict[str, Any]]:
    mutations: list[dict[str, Any]] = []
    ref_pos = ref_start_0based + 1
    for token in re.finditer(r":\d+|\*[a-z][a-z]|\+[a-z]+|-[a-z]+|~[a-z]{2}\d+[a-z]{2}", cs):
        value = token.group(0)
        if value.startswith(":"):
            ref_pos += int(value[1:])
        elif value.startswith("*"):
            mutations.append(
                {
                    "type": "substitution",
                    "position_1based": ref_pos,
                    "reference": value[1].upper(),
                    "observed": value[2].upper(),
                }
            )
            ref_pos += 1
        elif value.startswith("+"):
            inserted = value[1:].upper()
            mutations.append(
                {
                    "type": "insertion",
                    "after_position_1based": ref_pos - 1,
                    "reference": "",
                    "observed": inserted,
                    "length": len(inserted),
                }
            )
        elif value.startswith("-"):
            deleted = value[1:].upper()
            mutations.append(
                {
                    "type": "deletion",
                    "position_1based": ref_pos,
                    "reference": deleted,
                    "observed": "",
                    "length": len(deleted),
                }
            )
            ref_pos += len(deleted)
    return mutations


def _minimap2_compare(ref: str, query: str) -> dict[str, Any] | None:
    if not shutil.which("minimap2"):
        return None
    if not ref or not query:
        return None
    with tempfile.TemporaryDirectory(prefix="sequencing_compare_") as tmp:
        ref_path = os.path.join(tmp, "reference.fasta")
        query_path = os.path.join(tmp, "query.fasta")
        _write_fasta(ref_path, "reference", ref)
        _write_fasta(query_path, "query", query)
        proc = subprocess.run(
            ["minimap2", "-x", "asm5", "--cs=long", ref_path, query_path],
            check=False,
            capture_output=True,
            text=True,
        )
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    best = max(
        (line.split("\t") for line in proc.stdout.splitlines() if line.strip()),
        key=lambda fields: int(fields[9]) if len(fields) > 10 and fields[9].isdigit() else -1,
        default=None,
    )
    if not best or len(best) < 12:
        return None

    target_start = int(best[7])
    target_end = int(best[8])
    matches = int(best[9])
    aligned_bases = max(1, int(best[10]))
    cs = next((field[5:] for field in best[12:] if field.startswith("cs:Z:")), "")
    mutations = _parse_cs_tag(cs, target_start) if cs else []
    summary = _mutation_summary(mutations)
    return {
        "alignment_engine": "minimap2_paf_cs",
        "identity": round(matches / aligned_bases, 5),
        "coverage": round((target_end - target_start) / len(ref), 5) if ref else 0.0,
        "matches": matches,
        "covered_reference_bases": target_end - target_start,
        "indel_delta_bp": len(query) - len(ref),
        **summary,
        "mismatches_preview": [
            item for item in mutations if item["type"] == "substitution"
        ][:50],
        "mutations": mutations[:200],
        "mapq": int(best[11]),
    }


def _compare(ref: str, query: str, mode: str) -> dict[str, Any]:
    if mode in {"auto", "minimap2"}:
        metrics = _minimap2_compare(ref, query)
        if metrics is not None:
            return metrics
        if mode == "minimap2":
            return _variant_compare(ref, query) | {
                "alignment_warning": "minimap2 unavailable or produced no alignment; used Python fallback"
            }
    return _variant_compare(ref, query)


def _verdict(metrics: dict[str, Any], identity_threshold: float, coverage_threshold: float) -> tuple[str, str]:
    if metrics["coverage"] < coverage_threshold:
        return "fail", "resequence_or_rework_low_coverage"
    if metrics["mutation_count"] > 0:
        return "fail", "repair_or_pick_new_clone"
    if metrics["identity"] < identity_threshold:
        return "fail", "repair_or_pick_new_clone"
    return "pass", "clone_verified"


def _repair_recommendation(verdict: str, reason: str, metrics: dict[str, Any]) -> dict[str, Any]:
    if verdict == "pass":
        return {
            "next_step": "release_clone",
            "requires_design_repair": False,
            "message": "Observed sequence matches expected design within thresholds.",
        }
    if reason == "resequence_or_rework_low_coverage":
        return {
            "next_step": "repeat_sequencing_or_quality_check",
            "requires_design_repair": False,
            "message": "Coverage is below threshold; repeat sequencing before changing design.",
        }
    return {
        "next_step": "repair_design_or_select_new_clone",
        "requires_design_repair": True,
        "message": f"{metrics['mutation_count']} sequence differences detected; feed mutations into build/review/repair.",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", required=True)
    parser.add_argument("--query", required=True)
    parser.add_argument("--output", default="")
    parser.add_argument("--identity-threshold", type=float, default=0.995)
    parser.add_argument("--coverage-threshold", type=float, default=0.98)
    parser.add_argument("--alignment-mode", choices=["auto", "python", "minimap2"], default="auto")
    args = parser.parse_args()
    try:
        ref_name, ref, reference_input_type = _read_first_sequence(args.reference)
        query_name, query, query_input_type = _read_first_sequence(args.query)
        metrics = _compare(ref, query, args.alignment_mode)
        status, reason = _verdict(metrics, args.identity_threshold, args.coverage_threshold)
        payload = {
            "schema_version": "sequencing_compare.v2",
            "status": status,
            "verdict": status,
            "verdict_reason": reason,
            "reference_id": ref_name,
            "query_id": query_name,
            "input_types": {
                "reference": reference_input_type,
                "query": query_input_type,
            },
            "reference_length_bp": len(ref),
            "query_length_bp": len(query),
            "thresholds": {
                "identity": args.identity_threshold,
                "coverage": args.coverage_threshold,
            },
            "metrics": metrics,
            "mutations": metrics.get("mutations", []),
            "repair_recommendation": _repair_recommendation(status, reason, metrics),
            "aio_result_hook": {
                "artifact_type": "sequencing_report",
                "can_attach_to_aio_run": True,
                "recommended_event": "sequencing_review",
            },
            "dependencies": {
                "minimap2": bool(shutil.which("minimap2")),
                "samtools": bool(shutil.which("samtools")),
                "pysam": _module_available("pysam"),
            },
            "requires_expert_review": status != "pass",
        }
        if args.output:
            open(args.output, "w", encoding="utf-8").write(json.dumps(payload, ensure_ascii=False, indent=2))
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    except Exception as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False, indent=2))
        sys.exit(1)


def _module_available(name: str) -> bool:
    try:
        __import__(name)
        return True
    except Exception:
        return False


if __name__ == "__main__":
    main()
