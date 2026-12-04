#!/usr/bin/env python3
"""Repeat-aware two-level assembly planning for 4-8kb inserts.

This script implements expert Tool 5b as a deterministic design planner. It
does not create final wet-lab execution instructions by itself; the output is a
review payload that must pass expert review before oligo ordering or AIO device
execution.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from dataclasses import dataclass
from typing import Any


DNA_ALPHABET = set("ACGTN")
RECOMMENDED_MIN_BP = 4000
RECOMMENDED_MAX_BP = 8000
BLOCK_MIN_SIZE = 1000
BLOCK_MAX_SIZE = 2500
GIBSON_EFFICIENCY_PROXY = {1: 0.95, 2: 0.85, 3: 0.70, 4: 0.55, 5: 0.40}
RC_TRANS = str.maketrans("ACGTN", "TGCAN")


@dataclass(frozen=True)
class Junction:
    id: str
    level: str
    cut_0based: int
    overlap_start_0based: int
    overlap_end_0based: int
    arm_sequence: str
    arm_length: int
    score: float
    gc_fraction: float
    tm_c: float
    repeat_fraction: float
    occurrence_count: int
    quality: str
    warnings: list[str]

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "level": self.level,
            "cut_0based": self.cut_0based,
            "cut_1based": self.cut_0based + 1,
            "overlap_start_1based": self.overlap_start_0based + 1,
            "overlap_end_1based": self.overlap_end_0based,
            "arm_sequence": self.arm_sequence,
            "arm_length": self.arm_length,
            "score": round(self.score, 1),
            "gc_fraction": round(self.gc_fraction, 4),
            "tm_c": round(self.tm_c, 1),
            "repeat_fraction": round(self.repeat_fraction, 4),
            "occurrence_count": self.occurrence_count,
            "quality": self.quality,
            "warnings": self.warnings,
        }


def _read_sequence(path_or_seq: str) -> tuple[str, str]:
    if os.path.isfile(path_or_seq):
        records: list[tuple[str, str]] = []
        header = ""
        seq_lines: list[str] = []
        with open(path_or_seq, encoding="utf-8", errors="ignore") as fh:
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                if line.startswith(">"):
                    if header and seq_lines:
                        records.append((header, "".join(seq_lines)))
                    header = line[1:].strip().split()[0] or ""
                    seq_lines = []
                    continue
                seq_lines.append(line)
        if header and seq_lines:
            records.append((header, "".join(seq_lines)))
        if not records:
            stem = os.path.splitext(os.path.basename(path_or_seq))[0]
            return stem, ""
        name, seq = records[0]
        return name, _normalize_sequence(seq)
    return "sequence", _normalize_sequence(path_or_seq)


def _normalize_sequence(value: str) -> str:
    return re.sub(r"\s+", "", value or "").upper()


def _gc(seq: str) -> float:
    return (seq.count("G") + seq.count("C")) / len(seq) if seq else 0.0


def _tm(seq: str) -> float:
    try:
        import primer3  # type: ignore

        return float(primer3.calc_tm(seq))
    except Exception:
        return float(2 * (seq.count("A") + seq.count("T")) + 4 * (seq.count("G") + seq.count("C")))


def _revcomp(seq: str) -> str:
    return seq.translate(RC_TRANS)[::-1]


def _max_homopolymer(seq: str) -> int:
    best = 0
    current = 0
    previous = ""
    for base in seq:
        current = current + 1 if base == previous else 1
        previous = base
        best = max(best, current)
    return best


def _merge_intervals(intervals: list[tuple[int, int]]) -> list[dict[str, int]]:
    if not intervals:
        return []
    intervals = sorted(intervals)
    merged: list[tuple[int, int]] = []
    start, end = intervals[0]
    for next_start, next_end in intervals[1:]:
        if next_start <= end:
            end = max(end, next_end)
            continue
        merged.append((start, end))
        start, end = next_start, next_end
    merged.append((start, end))
    return [
        {"start_1based": start + 1, "end_1based": end, "length": end - start}
        for start, end in merged
    ]


def _safe_zones(mask: list[bool], min_length: int) -> list[dict[str, int]]:
    zones: list[tuple[int, int]] = []
    start: int | None = None
    for idx, repeated in enumerate(mask + [True]):
        if not repeated and start is None:
            start = idx
        elif repeated and start is not None:
            if idx - start >= min_length:
                zones.append((start, idx))
            start = None
    return [
        {"start_1based": start + 1, "end_1based": end, "length": end - start}
        for start, end in zones
    ]


def detect_repeats_comprehensive(
    sequence: str,
    *,
    kmer_size: int = 15,
    safe_zone_min_length: int = 60,
) -> dict[str, Any]:
    sequence = _normalize_sequence(sequence)
    if len(sequence) < kmer_size or kmer_size < 4:
        return {
            "schema_version": "repeat_map.v1",
            "kmer_size": kmer_size,
            "repeat_fraction": 0.0,
            "repeat_regions": [],
            "safe_zones": [
                {"start_1based": 1, "end_1based": len(sequence), "length": len(sequence)}
            ],
            "repeat_mask": [False] * len(sequence),
            "repeated_kmer_count": 0,
        }

    positions: dict[str, list[int]] = {}
    for idx in range(0, len(sequence) - kmer_size + 1):
        kmer = sequence[idx : idx + kmer_size]
        if "N" in kmer:
            continue
        positions.setdefault(kmer, []).append(idx)

    mask = [False] * len(sequence)
    intervals: list[tuple[int, int]] = []
    repeated_kmers = 0
    for starts in positions.values():
        if len(starts) <= 1:
            continue
        repeated_kmers += 1
        for start in starts:
            end = min(len(sequence), start + kmer_size)
            intervals.append((start, end))
            for pos in range(start, end):
                mask[pos] = True

    repeated_bases = sum(1 for value in mask if value)
    return {
        "schema_version": "repeat_map.v1",
        "kmer_size": kmer_size,
        "repeat_fraction": round(repeated_bases / len(sequence), 4) if sequence else 0.0,
        "repeat_regions": _merge_intervals(intervals),
        "safe_zones": _safe_zones(mask, safe_zone_min_length),
        "repeat_mask": mask,
        "repeated_kmer_count": repeated_kmers,
    }


def _difficulty_grade(sequence: str, repeat_info: dict[str, Any]) -> str:
    gc = _gc(sequence)
    repeat_fraction = float(repeat_info.get("repeat_fraction") or 0.0)
    max_poly = _max_homopolymer(sequence)
    if repeat_fraction > 0.50 or max_poly >= 10 or gc < 0.25 or gc > 0.75:
        return "L3"
    if repeat_fraction > 0.20 or max_poly >= 7 or gc < 0.35 or gc > 0.65:
        return "L2"
    return "L1"


def select_block_count(
    seq_len: int,
    *,
    difficulty_grade: str,
    repeat_fraction: float,
    block_min_size: int = BLOCK_MIN_SIZE,
    block_max_size: int = BLOCK_MAX_SIZE,
    gibson_max_fragments: int = 4,
) -> dict[str, Any]:
    target_by_grade = {"L1": 2200, "L2": 1800, "L3": 1400}
    target = target_by_grade.get(difficulty_grade, 1800)
    preferred = max(2, min(gibson_max_fragments, math.ceil(seq_len / target)))

    candidates: list[dict[str, Any]] = []
    for count in range(2, gibson_max_fragments + 1):
        nominal_block_size = math.ceil(seq_len / count)
        size_penalty = 0
        if nominal_block_size < block_min_size:
            size_penalty = block_min_size - nominal_block_size
        elif nominal_block_size > block_max_size:
            size_penalty = nominal_block_size - block_max_size
        efficiency = GIBSON_EFFICIENCY_PROXY.get(count, 0.35)
        repeat_penalty = max(0.0, repeat_fraction - 0.50) * count * 0.05
        difficulty_bonus = 0.18 if difficulty_grade == "L3" and count >= preferred else 0.0
        preference_penalty = abs(count - preferred) * 0.04
        score = efficiency + difficulty_bonus - preference_penalty - repeat_penalty - (size_penalty / 10000)
        candidates.append(
            {
                "block_count": count,
                "nominal_block_size_bp": nominal_block_size,
                "estimated_outer_gibson_yield": round(max(0.0, min(1.0, efficiency - repeat_penalty)), 3),
                "size_penalty_bp": size_penalty,
                "selection_score": round(score, 4),
            }
        )

    viable = [item for item in candidates if item["size_penalty_bp"] == 0]
    pool = viable or candidates
    selected = max(pool, key=lambda item: (item["selection_score"], item["block_count"]))
    return {
        "schema_version": "block_count_selection.v1",
        "selected_block_count": int(selected["block_count"]),
        "difficulty_grade": difficulty_grade,
        "repeat_fraction": round(repeat_fraction, 4),
        "block_min_size_bp": block_min_size,
        "block_max_size_bp": block_max_size,
        "gibson_max_fragments": gibson_max_fragments,
        "candidates": candidates,
    }


def _repeat_fraction_for_interval(mask: list[bool], start: int, end: int) -> float:
    if end <= start or start < 0:
        return 0.0
    interval = mask[start:end]
    return sum(1 for value in interval if value) / len(interval) if interval else 0.0


def _occurrence_count(sequence: str, arm: str) -> int:
    if not arm:
        return 0
    count = 0
    for query in {arm, _revcomp(arm)}:
        start = 0
        while True:
            idx = sequence.find(query, start)
            if idx < 0:
                break
            count += 1
            start = idx + 1
    return count


def _score_arm(sequence: str, arm: str, repeat_fraction: float, occurrence_count: int) -> tuple[float, list[str]]:
    gc = _gc(arm)
    tm = _tm(arm)
    score = 100.0
    warnings: list[str] = []
    if gc < 0.35 or gc > 0.65:
        score -= min(30.0, abs(gc - 0.50) * 100)
        warnings.append("GC outside 35-65%")
    if tm < 55 or tm > 75:
        score -= min(25.0, abs(tm - 65) * 1.5)
        warnings.append("Tm outside preferred 55-75 C")
    if _max_homopolymer(arm) > 5:
        score -= 18
        warnings.append("homopolymer >5bp in junction arm")
    if "N" in arm:
        score -= 35
        warnings.append("ambiguous base in junction arm")
    if repeat_fraction > 0:
        score -= min(35.0, 25 + repeat_fraction * 20)
        warnings.append("junction arm overlaps repeat region")
    if occurrence_count > 2:
        score -= min(40.0, (occurrence_count - 2) * 15)
        warnings.append("junction arm has multiple genomic occurrences")
    return max(0.0, score), warnings


def find_best_junction_repeat_aware(
    sequence: str,
    *,
    raw_position: int,
    arm_length: int,
    search_window: int,
    min_position: int,
    max_position: int,
    repeat_info: dict[str, Any],
    level: str,
    junction_id: str,
) -> Junction:
    mask = list(repeat_info.get("repeat_mask") or [False] * len(sequence))
    if len(mask) != len(sequence):
        mask = [False] * len(sequence)
    half = arm_length // 2
    lo = max(half, min_position, raw_position - search_window)
    hi = min(len(sequence) - (arm_length - half), max_position, raw_position + search_window)
    if lo > hi:
        lo = max(half, min(raw_position, len(sequence) - (arm_length - half)))
        hi = lo

    best: Junction | None = None
    for cut in range(lo, hi + 1):
        start = cut - half
        end = start + arm_length
        if start < 0 or end > len(sequence):
            continue
        arm = sequence[start:end]
        repeat_fraction = _repeat_fraction_for_interval(mask, start, end)
        occurrence_count = _occurrence_count(sequence, arm)
        score, warnings = _score_arm(sequence, arm, repeat_fraction, occurrence_count)
        score -= abs(cut - raw_position) / max(1, search_window) * 8
        quality = "pass" if score >= 60 else "warn" if score >= 45 else "fail"
        candidate = Junction(
            id=junction_id,
            level=level,
            cut_0based=cut,
            overlap_start_0based=start,
            overlap_end_0based=end,
            arm_sequence=arm,
            arm_length=arm_length,
            score=score,
            gc_fraction=_gc(arm),
            tm_c=_tm(arm),
            repeat_fraction=repeat_fraction,
            occurrence_count=occurrence_count,
            quality=quality,
            warnings=warnings,
        )
        if best is None or candidate.score > best.score:
            best = candidate

    if best is None:
        raise ValueError(f"Unable to place {level} junction near {raw_position}")
    return best


def split_into_blocks(
    sequence: str,
    *,
    num_blocks: int,
    repeat_info: dict[str, Any],
    arm_length: int = 30,
    search_window: int = 120,
) -> dict[str, Any]:
    junctions: list[Junction] = []
    for idx in range(1, num_blocks):
        raw_position = round(len(sequence) * idx / num_blocks)
        junction = find_best_junction_repeat_aware(
            sequence,
            raw_position=raw_position,
            arm_length=arm_length,
            search_window=search_window,
            min_position=max(arm_length, raw_position - search_window),
            max_position=min(len(sequence) - arm_length, raw_position + search_window),
            repeat_info=repeat_info,
            level="L1",
            junction_id=f"L1_junction_{idx}_{idx + 1}",
        )
        junctions.append(junction)

    blocks: list[dict[str, Any]] = []
    for idx in range(num_blocks):
        start = 0 if idx == 0 else junctions[idx - 1].overlap_start_0based
        end = len(sequence) if idx == num_blocks - 1 else junctions[idx].overlap_end_0based
        block_seq = sequence[start:end]
        warnings = []
        if len(block_seq) < BLOCK_MIN_SIZE:
            warnings.append("block shorter than recommended minimum")
        if len(block_seq) > BLOCK_MAX_SIZE + arm_length:
            warnings.append("block longer than recommended maximum including overlap")
        blocks.append(
            {
                "id": f"block_{idx + 1}",
                "start_1based": start + 1,
                "end_1based": end,
                "length": len(block_seq),
                "gc_fraction": round(_gc(block_seq), 4),
                "sequence": block_seq,
                "left_l1_overlap": junctions[idx - 1].arm_sequence if idx > 0 else "",
                "right_l1_overlap": junctions[idx].arm_sequence if idx < num_blocks - 1 else "",
                "warnings": warnings,
            }
        )
    return {
        "blocks": blocks,
        "junctions": [junction.as_dict() for junction in junctions],
        "all_junctions_ok": all(junction.quality == "pass" for junction in junctions),
    }


def _split_block_into_segments(
    block: dict[str, Any],
    *,
    segment_target: int,
    arm_length: int,
    search_window: int,
) -> dict[str, Any]:
    sequence = str(block.get("sequence") or "")
    repeat_info = detect_repeats_comprehensive(
        sequence,
        kmer_size=min(12, max(6, arm_length)),
        safe_zone_min_length=max(40, arm_length * 2),
    )
    segment_count = max(1, math.ceil(len(sequence) / segment_target))
    if segment_count == 1:
        block["segments"] = [
            {
                "id": f"{block['id']}_segment_1",
                "start_1based_in_block": 1,
                "end_1based_in_block": len(sequence),
                "length": len(sequence),
                "gc_fraction": round(_gc(sequence), 4),
                "sequence": sequence,
                "left_l2_overlap": "",
                "right_l2_overlap": "",
                "warnings": [],
            }
        ]
        block["l2_junctions"] = []
        block["l2_all_junctions_ok"] = True
        return block

    junctions: list[Junction] = []
    for idx in range(1, segment_count):
        raw_position = round(len(sequence) * idx / segment_count)
        junctions.append(
            find_best_junction_repeat_aware(
                sequence,
                raw_position=raw_position,
                arm_length=arm_length,
                search_window=search_window,
                min_position=max(arm_length, raw_position - search_window),
                max_position=min(len(sequence) - arm_length, raw_position + search_window),
                repeat_info=repeat_info,
                level="L2",
                junction_id=f"{block['id']}_L2_junction_{idx}_{idx + 1}",
            )
        )

    segments: list[dict[str, Any]] = []
    for idx in range(segment_count):
        start = 0 if idx == 0 else junctions[idx - 1].overlap_start_0based
        end = len(sequence) if idx == segment_count - 1 else junctions[idx].overlap_end_0based
        segment_seq = sequence[start:end]
        warnings = []
        if len(segment_seq) < 350:
            warnings.append("segment shorter than typical PCA block")
        if len(segment_seq) > 900:
            warnings.append("segment longer than typical PCA block")
        segments.append(
            {
                "id": f"{block['id']}_segment_{idx + 1}",
                "start_1based_in_block": start + 1,
                "end_1based_in_block": end,
                "length": len(segment_seq),
                "gc_fraction": round(_gc(segment_seq), 4),
                "sequence": segment_seq,
                "left_l2_overlap": junctions[idx - 1].arm_sequence if idx > 0 else "",
                "right_l2_overlap": junctions[idx].arm_sequence if idx < segment_count - 1 else "",
                "warnings": warnings,
            }
        )
    block["segments"] = segments
    block["l2_junctions"] = [junction.as_dict() for junction in junctions]
    block["l2_repeat_info"] = {
        key: value
        for key, value in repeat_info.items()
        if key != "repeat_mask"
    }
    block["l2_all_junctions_ok"] = all(junction.quality == "pass" for junction in junctions)
    return block


def _best_similarity(shorter: str, longer: str) -> float:
    if not shorter or not longer:
        return 0.0
    if len(shorter) > len(longer):
        shorter, longer = longer, shorter
    best = 0.0
    for idx in range(0, len(longer) - len(shorter) + 1):
        window = longer[idx : idx + len(shorter)]
        matches = sum(1 for a, b in zip(shorter, window) if a == b)
        best = max(best, matches / len(shorter))
    return best


def _arm_similarity(a: str, b: str) -> float:
    return max(_best_similarity(a, b), _best_similarity(a, _revcomp(b)))


def validate_all_junctions(
    l1_junctions: list[dict[str, Any]],
    l2_junctions_per_block: list[list[dict[str, Any]]],
    *,
    similarity_threshold: float = 0.72,
) -> dict[str, Any]:
    arms: list[dict[str, str]] = []
    for junction in l1_junctions:
        arms.append(
            {
                "id": str(junction.get("id") or ""),
                "level": "L1",
                "sequence": str(junction.get("arm_sequence") or ""),
            }
        )
    for block_idx, junctions in enumerate(l2_junctions_per_block, start=1):
        for junction in junctions:
            arms.append(
                {
                    "id": str(junction.get("id") or f"block_{block_idx}_junction"),
                    "level": "L2",
                    "sequence": str(junction.get("arm_sequence") or ""),
                }
            )

    conflicts: list[dict[str, Any]] = []
    for left_idx, left in enumerate(arms):
        for right in arms[left_idx + 1 :]:
            if not left["sequence"] or not right["sequence"]:
                continue
            similarity = _arm_similarity(left["sequence"], right["sequence"])
            if similarity > similarity_threshold:
                conflicts.append(
                    {
                        "left_id": left["id"],
                        "left_level": left["level"],
                        "right_id": right["id"],
                        "right_level": right["level"],
                        "similarity": round(similarity, 4),
                        "threshold": similarity_threshold,
                    }
                )
    return {
        "schema_version": "junction_compatibility.v1",
        "all_unique": not conflicts,
        "conflicts": conflicts,
        "total_arms": len(arms),
        "similarity_threshold": similarity_threshold,
    }


def _range_note(seq_len: int) -> str:
    if RECOMMENDED_MIN_BP <= seq_len <= RECOMMENDED_MAX_BP:
        return "within_recommended_4_8kb_range"
    if seq_len < RECOMMENDED_MIN_BP:
        return "below_recommended_4_8kb_range_single_level_may_be_preferable"
    return "above_recommended_4_8kb_range_requires_custom_expert_strategy"


def _assembly_rounds() -> list[dict[str, Any]]:
    return [
        {
            "round": 1,
            "name": "PCA each Level-2 segment",
            "output": "linear PCA segments",
            "review_gate": "primer/oligo validation",
        },
        {
            "round": 2,
            "name": "Verify Level-2 segments",
            "output": "Sanger/NGS-confirmed segments",
            "review_gate": "sequencing-analysis",
        },
        {
            "round": 3,
            "name": "Inner Gibson assembly into Level-1 blocks",
            "kit": "Vazyme C113 MultiS or C115 Ultra",
            "output": "verified Level-1 blocks",
        },
        {
            "round": 4,
            "name": "Outer Gibson assembly into full insert",
            "kit": "Vazyme C113 MultiS or C115 Ultra",
            "output": "full-length linear insert",
        },
        {
            "round": 5,
            "name": "Clone full insert into vector",
            "kit": "C112 is acceptable only for one vector + one full insert",
            "output": "candidate plasmid clone",
        },
    ]


def plan_two_level_assembly(
    sequence: str,
    *,
    block_target: int,
    segment_target: int,
    l1_arm_length: int,
    l1_search_window: int,
    l2_arm_length: int,
    l2_search_window: int,
    repeat_kmer_size: int,
    safe_zone_min_length: int,
    difficulty_override: str,
) -> dict[str, Any]:
    repeat_info = detect_repeats_comprehensive(
        sequence,
        kmer_size=repeat_kmer_size,
        safe_zone_min_length=safe_zone_min_length,
    )
    difficulty = difficulty_override or _difficulty_grade(sequence, repeat_info)
    selection = select_block_count(
        len(sequence),
        difficulty_grade=difficulty,
        repeat_fraction=float(repeat_info.get("repeat_fraction") or 0.0),
    )
    block_count = int(selection["selected_block_count"])
    if block_target > 0:
        block_count = max(2, min(4, math.ceil(len(sequence) / block_target)))

    l1 = split_into_blocks(
        sequence,
        num_blocks=block_count,
        repeat_info=repeat_info,
        arm_length=l1_arm_length,
        search_window=l1_search_window,
    )
    blocks = [
        _split_block_into_segments(
            block,
            segment_target=segment_target,
            arm_length=l2_arm_length,
            search_window=l2_search_window,
        )
        for block in l1["blocks"]
    ]
    compatibility = validate_all_junctions(
        l1["junctions"],
        [list(block.get("l2_junctions") or []) for block in blocks],
    )
    junction_warnings = [
        warning
        for junction in l1["junctions"]
        for warning in list(junction.get("warnings") or [])
    ]
    for block in blocks:
        for junction in block.get("l2_junctions") or []:
            junction_warnings.extend(list(junction.get("warnings") or []))
    range_note = _range_note(len(sequence))
    requires_review = (
        range_note != "within_recommended_4_8kb_range"
        or not l1["all_junctions_ok"]
        or any(not block.get("l2_all_junctions_ok") for block in blocks)
        or not compatibility["all_unique"]
        or bool(junction_warnings)
    )
    return {
        "schema_version": "two_level_assembly.v2",
        "range_note": range_note,
        "difficulty_grade": difficulty,
        "repeat_info": {
            key: value
            for key, value in repeat_info.items()
            if key != "repeat_mask"
        },
        "block_selection": selection,
        "block_count": len(blocks),
        "blocks": blocks,
        "l1_junctions": l1["junctions"],
        "junction_compatibility": compatibility,
        "assembly_rounds": _assembly_rounds(),
        "reagent_boundary": {
            "single_insert_vector_clone": "C112 can be used for one vector + one full insert",
            "multi_fragment_inner_outer_gibson": "Use C113 MultiS or C115 Ultra; do not use C112 for 3-4 fragment pooling",
            "aio_note": "AIO should execute the selected protocol after expert approval and material readiness",
        },
        "warnings": sorted(set(junction_warnings)),
        "requires_expert_review": True,
        "ready_for_ordering": not requires_review,
        "ready_for_device_execution": False,
        "review_type": "two_level_assembly_review",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, help="DNA sequence or FASTA path")
    parser.add_argument("--output", default="", help="Optional JSON output path")
    parser.add_argument("--block-target", type=int, default=0, help="Override Level-1 target block size")
    parser.add_argument("--segment-target", type=int, default=650)
    parser.add_argument("--l1-arm-length", type=int, default=30)
    parser.add_argument("--l1-search-window", type=int, default=120)
    parser.add_argument("--l2-arm-length", type=int, default=18)
    parser.add_argument("--l2-search-window", type=int, default=60)
    parser.add_argument("--repeat-kmer-size", type=int, default=15)
    parser.add_argument("--safe-zone-min-length", type=int, default=60)
    parser.add_argument(
        "--difficulty",
        choices=["", "L1", "L2", "L3"],
        default="",
        help="Optional expert-provided difficulty grade",
    )
    args = parser.parse_args()
    try:
        name, seq = _read_sequence(args.input)
        invalid = sorted(set(seq) - DNA_ALPHABET)
        if invalid:
            raise ValueError(f"Invalid DNA characters: {''.join(invalid)}")
        if len(seq) < 100:
            raise ValueError("Sequence is too short for two-level assembly planning")
        plan = plan_two_level_assembly(
            seq,
            block_target=args.block_target,
            segment_target=args.segment_target,
            l1_arm_length=args.l1_arm_length,
            l1_search_window=args.l1_search_window,
            l2_arm_length=args.l2_arm_length,
            l2_search_window=args.l2_search_window,
            repeat_kmer_size=args.repeat_kmer_size,
            safe_zone_min_length=args.safe_zone_min_length,
            difficulty_override=args.difficulty,
        )
        payload = {
            "status": "success",
            "sequence_id": name,
            "sequence_length": len(seq),
            "assembly_strategy": "two_level_pca_gibson",
            "summary": (
                f"Designed {plan['block_count']} Level-1 blocks for a "
                f"{len(seq)} bp insert using repeat-aware two-level PCA/Gibson planning."
            ),
            **plan,
        }
        if args.output:
            os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
            with open(args.output, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    except Exception as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False, indent=2))
        sys.exit(1)


if __name__ == "__main__":
    main()
