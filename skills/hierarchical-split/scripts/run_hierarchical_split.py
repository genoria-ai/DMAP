#!/usr/bin/env python3
"""Split a DNA sequence into PCA-sized fragments with junction metrics."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys


def _read_sequence(value: str) -> tuple[str, str]:
    if os.path.isfile(value):
        name = os.path.splitext(os.path.basename(value))[0]
        seq = []
        header = ""
        for line in open(value, encoding="utf-8", errors="ignore"):
            line = line.strip()
            if not line:
                continue
            if line.startswith(">") and not header:
                header = line[1:].split()[0]
            elif not line.startswith(">"):
                seq.append(line)
        return header or name, re.sub(r"[^ATCGN]", "", "".join(seq).upper())
    return "sequence", re.sub(r"[^ATCGN]", "", value.upper())


def _gc(seq: str) -> float:
    return (seq.count("G") + seq.count("C")) / len(seq) if seq else 0.0


def _tm(seq: str) -> float:
    try:
        import primer3  # type: ignore

        return round(float(primer3.calc_tm(seq)), 1)
    except Exception:
        return round(2 * (seq.count("A") + seq.count("T")) + 4 * (seq.count("G") + seq.count("C")), 1)


def split(seq: str, target_size: int, min_size: int, max_size: int, overlap: int) -> dict:
    if len(seq) <= max_size:
        count = 1
    else:
        count = max(2, math.ceil(len(seq) / target_size))
    body = math.ceil(len(seq) / count)
    fragments = []
    for idx in range(count):
        start = max(0, idx * body - (overlap if idx else 0))
        end = min(len(seq), (idx + 1) * body + (overlap if idx < count - 1 else 0))
        frag = seq[start:end]
        fragments.append(
            {
                "id": f"fragment_{idx + 1}",
                "start_1based": start + 1,
                "end_1based": end,
                "length": len(frag),
                "gc": round(_gc(frag), 4),
                "sequence": frag,
            }
        )
    junctions = []
    for idx in range(len(fragments) - 1):
        left = fragments[idx]["sequence"][-overlap:]
        right = fragments[idx + 1]["sequence"][:overlap]
        junctions.append(
            {
                "id": f"junction_{idx + 1}_{idx + 2}",
                "overlap_length": overlap,
                "left_overlap": left,
                "right_overlap": right,
                "tm": _tm(left),
                "gc": round(_gc(left), 4),
                "quality": "pass" if 0.35 <= _gc(left) <= 0.65 else "warn",
            }
        )
    warnings = [
        f["id"] + " length outside requested range"
        for f in fragments
        if len(f["sequence"]) < min_size or len(f["sequence"]) > max_size + 2 * overlap
    ]
    return {
        "fragment_count": len(fragments),
        "fragments": fragments,
        "junctions": junctions,
        "warnings": warnings,
        "requires_expert_review": bool(warnings) or any(j["quality"] != "pass" for j in junctions),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", default="")
    parser.add_argument("--target-size", type=int, default=600)
    parser.add_argument("--min-size", type=int, default=400)
    parser.add_argument("--max-size", type=int, default=900)
    parser.add_argument("--overlap", type=int, default=30)
    args = parser.parse_args()
    try:
        name, seq = _read_sequence(args.input)
        payload = {
            "status": "success",
            "sequence_id": name,
            "sequence_length": len(seq),
            "assembly_strategy": "PCA fragments + Gibson",
            **split(seq, args.target_size, args.min_size, args.max_size, args.overlap),
        }
        if args.output:
            open(args.output, "w", encoding="utf-8").write(json.dumps(payload, ensure_ascii=False, indent=2))
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    except Exception as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False, indent=2))
        sys.exit(1)


if __name__ == "__main__":
    main()

