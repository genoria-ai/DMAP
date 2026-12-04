#!/usr/bin/env python3
"""Validate an oligo set from input_inventory.json.

The script is self-contained so it can run inside the sandbox skill mount.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any


DNA_ALPHABET = set("ACGTNRYSWKMBDHV")


def _clean_seq(seq: str) -> str:
    return re.sub(r"[^A-Za-z]", "", str(seq or "")).upper()


def _gc_percent(seq: str) -> float:
    clean = _clean_seq(seq)
    if not clean:
        return 0.0
    return round((clean.count("G") + clean.count("C")) / len(clean) * 100, 2)


def _tm(seq: str) -> float:
    clean = _clean_seq(seq)
    if not clean:
        return 0.0
    if len(clean) < 14:
        return float(2 * (clean.count("A") + clean.count("T")) + 4 * (clean.count("G") + clean.count("C")))
    return round(64.9 + 41 * (clean.count("G") + clean.count("C") - 16.4) / len(clean), 2)


def _revcomp(seq: str) -> str:
    comp = str.maketrans("ACGTNRYSWKMBDHV", "TGCANYRSWMKVHDB")
    return _clean_seq(seq).translate(comp)[::-1]


def _overlap(a: str, b: str, min_len: int) -> tuple[int, str]:
    a = _clean_seq(a)
    b = _clean_seq(b)
    candidates = [
        (a, b, "same_orientation"),
        (a, _revcomp(b), "target_reverse_complement"),
        (_revcomp(a), b, "source_reverse_complement"),
    ]
    best = (0, "none")
    for left, right, orientation in candidates:
        max_len = min(len(left), len(right))
        for length in range(max_len, min_len - 1, -1):
            if left[-length:] == right[:length]:
                if length > best[0]:
                    best = (length, orientation)
                break
    return best


def _finding(severity: str, code: str, message: str, **extra: Any) -> dict[str, Any]:
    payload = {
        "severity": severity,
        "code": code,
        "message": message,
        "evidence": extra.pop("evidence", []),
    }
    payload.update({key: value for key, value in extra.items() if value is not None})
    return payload


def _load_oligo_set(data: dict[str, Any], oligo_set_id: str | None) -> dict[str, Any]:
    if "records" in data and "oligo_sets" not in data:
        return data
    sets = data.get("oligo_sets") or []
    if not sets:
        raise ValueError("input does not contain oligo_sets")
    if oligo_set_id:
        for item in sets:
            if item.get("oligo_set_id") == oligo_set_id:
                return item
        raise ValueError(f"oligo_set_id not found: {oligo_set_id}")
    return sets[0]


def _norm_key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def _candidate_match_keys(candidate: dict[str, Any], target_set: dict[str, Any]) -> set[str]:
    keys = {
        candidate.get("target_id"),
        candidate.get("name"),
        candidate.get("source_record_id"),
        candidate.get("accession"),
        target_set.get("target_set_id"),
        target_set.get("name"),
    }
    metadata = candidate.get("metadata") or {}
    if isinstance(metadata, dict):
        keys.update({
            metadata.get("target_id"),
            metadata.get("target_name"),
            metadata.get("gene"),
            metadata.get("gene_name"),
        })
    return {normalized for item in keys if (normalized := _norm_key(item))}


def _target_sequence_lookup(data: dict[str, Any], target_id: str | None) -> tuple[str | None, dict[str, Any]]:
    wanted = _norm_key(target_id)
    sequence_candidates: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    for target_set in data.get("target_sets") or []:
        selected_target_id = target_set.get("selected_target_id")
        for candidate in target_set.get("candidates") or []:
            sequence = _clean_seq(candidate.get("sequence"))
            if not sequence:
                continue
            sequence_candidates.append((sequence, target_set, candidate))
            if not wanted:
                if selected_target_id and candidate.get("target_id") != selected_target_id:
                    continue
                return sequence, {
                    "target_match_strategy": "selected_target_id" if selected_target_id else "first_candidate",
                    "matched_target_id": candidate.get("target_id"),
                    "matched_target_name": candidate.get("name"),
                }
            if wanted in _candidate_match_keys(candidate, target_set):
                strategy = (
                    "target_id"
                    if wanted == _norm_key(candidate.get("target_id"))
                    else "target_label"
                )
                return sequence, {
                    "target_match_strategy": strategy,
                    "target_lookup_key": target_id,
                    "matched_target_id": candidate.get("target_id"),
                    "matched_target_name": candidate.get("name"),
                    "matched_target_accession": candidate.get("accession"),
                }
    if not wanted and len(sequence_candidates) == 1:
        sequence, _target_set, candidate = sequence_candidates[0]
        return sequence, {
            "target_match_strategy": "single_candidate",
            "matched_target_id": candidate.get("target_id"),
            "matched_target_name": candidate.get("name"),
        }
    return None, {"target_match_strategy": "not_found", "target_lookup_key": target_id}


def _target_sequence_from_inventory(data: dict[str, Any], target_id: str | None) -> str | None:
    sequence, _metadata = _target_sequence_lookup(data, target_id)
    return sequence


def _coverage_against_target(records: list[dict[str, Any]], target: str) -> tuple[float, list[str]]:
    target = _clean_seq(target)
    if not target:
        return 0.0, []
    covered = [False] * len(target)
    missing = []
    for record in records:
        seq = _clean_seq(record.get("sequence"))
        if not seq:
            continue
        starts = _all_starts(target, seq)
        rc = _revcomp(seq)
        starts.extend(_all_starts(target, rc))
        if not starts:
            missing.append(str(record.get("oligo_id") or "?"))
            continue
        for start in starts:
            for idx in range(start, min(start + len(seq), len(covered))):
                covered[idx] = True
    return round(sum(1 for item in covered if item) / len(covered) * 100, 2), missing


def _all_starts(haystack: str, needle: str) -> list[int]:
    starts: list[int] = []
    if not needle:
        return starts
    start = haystack.find(needle)
    while start >= 0:
        starts.append(start)
        start = haystack.find(needle, start + 1)
    return starts


def validate(
    data: dict[str, Any],
    *,
    oligo_set_id: str | None,
    target_sequence: str | None,
    assembly_method: str,
    min_length: int,
    max_length: int,
    min_overlap: int,
    max_overlap: int,
) -> dict[str, Any]:
    oligo_set = _load_oligo_set(data, oligo_set_id)
    records = oligo_set.get("records") or []
    findings: list[dict[str, Any]] = []
    metrics: dict[str, Any] = {
        "oligo_count": len(records),
        "assembly_method": assembly_method,
    }

    if not records:
        findings.append(_finding("blocker", "empty_oligo_set", "Oligo set has no records."))

    ids = [str(item.get("oligo_id") or "") for item in records]
    id_counts = Counter(ids)
    for oligo_id, count in id_counts.items():
        if oligo_id and count > 1:
            findings.append(
                _finding(
                    "blocker",
                    "duplicate_oligo_id",
                    f"Duplicate oligo_id `{oligo_id}` appears {count} times.",
                    oligo_id=oligo_id,
                )
            )

    sequences = [_clean_seq(item.get("sequence")) for item in records]
    seq_counts = Counter(sequences)
    for seq, count in seq_counts.items():
        if seq and count > 1:
            offenders = [
                str(item.get("oligo_id") or f"row_{idx}")
                for idx, item in enumerate(records, start=1)
                if _clean_seq(item.get("sequence")) == seq
            ]
            findings.append(
                _finding(
                    "blocker",
                    "duplicate_oligo_sequence",
                    f"Duplicate oligo sequence appears {count} times.",
                    evidence=offenders[:10],
                )
            )

    gc_values = []
    tm_values = []
    invalid_ids = []
    length_issues = []
    for idx, record in enumerate(records, start=1):
        oligo_id = str(record.get("oligo_id") or f"row_{idx}")
        seq = _clean_seq(record.get("sequence"))
        if not seq:
            findings.append(_finding("blocker", "empty_sequence", "Oligo has no sequence.", oligo_id=oligo_id))
            continue
        invalid = sorted(set(seq) - DNA_ALPHABET)
        if invalid:
            invalid_ids.append(oligo_id)
            findings.append(
                _finding(
                    "blocker",
                    "invalid_dna_alphabet",
                    f"Oligo contains non-DNA letters: {''.join(invalid)}.",
                    oligo_id=oligo_id,
                )
            )
        if len(seq) < min_length or len(seq) > max_length:
            length_issues.append(oligo_id)
            findings.append(
                _finding(
                    "error",
                    "oligo_length_out_of_range",
                    f"Oligo length {len(seq)} outside {min_length}-{max_length} nt.",
                    oligo_id=oligo_id,
                )
            )
        gc = _gc_percent(seq)
        tm = _tm(seq)
        gc_values.append(gc)
        tm_values.append(tm)
        if gc < 30 or gc > 70:
            findings.append(
                _finding(
                    "warn",
                    "gc_out_of_range",
                    f"GC {gc}% outside recommended 30-70%.",
                    oligo_id=oligo_id,
                )
            )
        if tm < 50 or tm > 75:
            findings.append(
                _finding(
                    "warn",
                    "tm_out_of_range",
                    f"Estimated Tm {tm}C outside recommended 50-75C.",
                    oligo_id=oligo_id,
                )
            )

    if gc_values:
        metrics["gc_min"] = min(gc_values)
        metrics["gc_max"] = max(gc_values)
        metrics["gc_mean"] = round(sum(gc_values) / len(gc_values), 2)
    if tm_values:
        metrics["tm_min"] = min(tm_values)
        metrics["tm_max"] = max(tm_values)
        metrics["tm_mean"] = round(sum(tm_values) / len(tm_values), 2)

    overlap_values = []
    if assembly_method.lower() == "pca" and len(records) > 1:
        for left, right in zip(records, records[1:]):
            length, orientation = _overlap(left.get("sequence"), right.get("sequence"), min_overlap)
            overlap_values.append(length)
            if length < min_overlap:
                findings.append(
                    _finding(
                        "error",
                        "adjacent_overlap_too_short",
                        f"No adjacent PCA overlap >= {min_overlap} nt.",
                        oligo_id=str(left.get("oligo_id") or ""),
                        evidence=[str(right.get("oligo_id") or "")],
                    )
                )
            elif length > max_overlap:
                findings.append(
                    _finding(
                        "warn",
                        "adjacent_overlap_too_long",
                        f"Adjacent PCA overlap {length} nt exceeds {max_overlap} nt.",
                        oligo_id=str(left.get("oligo_id") or ""),
                        evidence=[str(right.get("oligo_id") or ""), orientation],
                    )
                )
        metrics["adjacent_overlap_min"] = min(overlap_values) if overlap_values else 0
        metrics["adjacent_overlap_max"] = max(overlap_values) if overlap_values else 0

    explicit_target = _clean_seq(target_sequence or "")
    target_metadata: dict[str, Any] = {}
    if explicit_target:
        target = explicit_target
        target_metadata = {"target_match_strategy": "explicit_argument"}
    else:
        target, target_metadata = _target_sequence_lookup(data, oligo_set.get("target_id"))
    metrics.update({key: value for key, value in target_metadata.items() if value is not None})
    if target:
        coverage, missing = _coverage_against_target(records, target)
        metrics["target_coverage_percent"] = coverage
        if coverage < 95:
            findings.append(
                _finding(
                    "error",
                    "target_coverage_low",
                    f"Oligo set covers {coverage}% of target sequence.",
                    evidence=missing[:10],
                )
            )
    else:
        findings.append(
            _finding(
                "warn",
                "target_sequence_missing",
                "Target sequence is unavailable; coverage cannot be verified.",
            )
        )

    severity_rank = {"info": 0, "warn": 1, "error": 2, "blocker": 3}
    max_severity = max((severity_rank[item["severity"]] for item in findings), default=0)
    if max_severity >= 3:
        status = "fail"
        action = "redesign_split"
    elif max_severity == 2:
        status = "fail"
        action = "redesign_split"
    elif max_severity == 1:
        status = "warn"
        action = "request_user_input" if target is None else "repair_minor"
    else:
        status = "pass"
        action = "accept_as_is"

    summary = {
        "pass": "Oligo set passed static validation.",
        "warn": "Oligo set has warnings; review before downstream SOP/code design.",
        "fail": "Oligo set failed validation; do not continue without redesign or correction.",
    }[status]

    return {
        "oligo_set_id": oligo_set.get("oligo_set_id") or "unknown_oligo_set",
        "status": status,
        "summary": summary,
        "metrics": metrics,
        "findings": findings,
        "recommended_action": action,
    }


def _status_rank(status: str) -> int:
    return {"pass": 0, "warn": 1, "fail": 2, "error": 3}.get(status, 3)


def validate_all(
    data: dict[str, Any],
    *,
    target_sequence: str | None,
    assembly_method: str,
    min_length: int,
    max_length: int,
    min_overlap: int,
    max_overlap: int,
) -> dict[str, Any]:
    sets = data.get("oligo_sets") or []
    if not sets:
        return {
            "schema_version": "oligo_validation_batch.v1",
            "status": "error",
            "summary": "Input does not contain oligo_sets.",
            "reports": [],
            "report_count": 0,
            "recommended_action": "reject",
        }

    reports = [
        validate(
            data,
            oligo_set_id=item.get("oligo_set_id"),
            target_sequence=target_sequence,
            assembly_method=assembly_method,
            min_length=min_length,
            max_length=max_length,
            min_overlap=min_overlap,
            max_overlap=max_overlap,
        )
        for item in sets
    ]
    worst = max((report["status"] for report in reports), key=_status_rank)
    failing = [
        report["oligo_set_id"]
        for report in reports
        if report.get("status") in {"fail", "error"}
    ]
    warning = [report["oligo_set_id"] for report in reports if report.get("status") == "warn"]
    if failing:
        action = "redesign_split"
        summary = (
            f"{len(failing)} of {len(reports)} oligo sets failed validation; "
            "do not continue those sets without redesign or correction."
        )
    elif warning:
        action = "request_user_input"
        summary = (
            f"{len(warning)} of {len(reports)} oligo sets have warnings; "
            "review before downstream SOP/code design."
        )
    else:
        action = "accept_as_is"
        summary = f"All {len(reports)} oligo sets passed static validation."

    return {
        "schema_version": "oligo_validation_batch.v1",
        "status": worst,
        "summary": summary,
        "reports": reports,
        "report_count": len(reports),
        "failed_oligo_set_ids": failing,
        "warning_oligo_set_ids": warning,
        "recommended_action": action,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--oligo-set-id")
    parser.add_argument("--all", action="store_true", help="Validate every oligo set in the input inventory.")
    parser.add_argument("--target-sequence")
    parser.add_argument("--assembly-method", default="pca")
    parser.add_argument("--min-length", type=int, default=20)
    parser.add_argument("--max-length", type=int, default=120)
    parser.add_argument("--min-overlap", type=int, default=12)
    parser.add_argument("--max-overlap", type=int, default=40)
    args = parser.parse_args(argv)

    with open(args.input, "r", encoding="utf-8") as handle:
        data = json.load(handle)

    if args.all:
        report = validate_all(
            data,
            target_sequence=args.target_sequence,
            assembly_method=args.assembly_method,
            min_length=args.min_length,
            max_length=args.max_length,
            min_overlap=args.min_overlap,
            max_overlap=args.max_overlap,
        )
    else:
        report = validate(
            data,
            oligo_set_id=args.oligo_set_id,
            target_sequence=args.target_sequence,
            assembly_method=args.assembly_method,
            min_length=args.min_length,
            max_length=args.max_length,
            min_overlap=args.min_overlap,
            max_overlap=args.max_overlap,
        )

    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        json.dumps(
            {
                "status": report["status"],
                "recommended_action": report["recommended_action"],
                "output_file": str(output_path),
                "finding_count": sum(
                    len(item.get("findings") or [])
                    for item in report.get("reports", [report])
                ),
                "report_count": report.get("report_count", 1),
            },
            ensure_ascii=False,
        )
    )
    return 0 if report["status"] in {"pass", "warn"} else 1


if __name__ == "__main__":
    sys.exit(main())
