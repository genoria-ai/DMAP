#!/usr/bin/env python3
"""Convert Excel/CSV sequence order sheets to FASTA with validation JSON."""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
from typing import Any


DNA_ALPHABET = set("ATCGN")
AA_ALPHABET = set("ACDEFGHIKLMNPQRSTVWY*")
LEGACY_NAME_COLUMN = "\u57fa\u56e0\u540d"
LEGACY_SEQUENCE_COLUMN = "\u5e8f\u5217"
LEGACY_SEQUENCE_TYPE_COLUMN = "\u5e8f\u5217\u7c7b\u578b"


def _slug(value: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", value.strip())
    return safe.strip("_") or "sequence"


def _clean_sequence(value: Any, seq_type: str) -> str:
    raw = re.sub(r"\s+", "", str(value or "").upper())
    allowed = DNA_ALPHABET if seq_type == "DNA" else AA_ALPHABET
    return "".join(ch for ch in raw if ch in allowed)


def _infer_type(value: str, explicit: str = "") -> str:
    text = str(explicit or "").strip().upper()
    if text in {"DNA", "NUCLEOTIDE", "NT"}:
        return "DNA"
    if text in {"AA", "PROTEIN", "AMINO_ACID", "AMINO ACID"}:
        return "AA"
    cleaned = re.sub(r"\s+", "", value.upper())
    return "DNA" if set(cleaned) <= set("ATCGNatcgn") else "AA"


def _read_rows(path: str) -> list[dict[str, Any]]:
    ext = os.path.splitext(path)[1].lower()
    if ext in {".csv", ".tsv"}:
        dialect = "excel-tab" if ext == ".tsv" else "excel"
        with open(path, newline="", encoding="utf-8-sig") as fh:
            return [dict(row) for row in csv.DictReader(fh, dialect=dialect)]

    try:
        import pandas as pd  # type: ignore
    except Exception as exc:
        raise RuntimeError("pandas/openpyxl are required for Excel input") from exc
    frame = pd.read_excel(path)
    return frame.fillna("").to_dict(orient="records")


def _wrap(seq: str, width: int = 80) -> str:
    return "\n".join(seq[i : i + width] for i in range(0, len(seq), width))


def convert(args: argparse.Namespace) -> dict[str, Any]:
    rows = _read_rows(args.input)
    records: list[tuple[str, str, str]] = []
    skipped: list[dict[str, Any]] = []
    warnings: list[str] = []

    for idx, row in enumerate(rows, start=1):
        name = str(
            row.get(args.name_col)
            or row.get("gene")
            or row.get("name")
            or row.get(LEGACY_NAME_COLUMN)
            or f"row_{idx}"
        ).strip()
        seq_raw = str(
            row.get(args.seq_col)
            or row.get("sequence")
            or row.get("seq")
            or row.get(LEGACY_SEQUENCE_COLUMN)
            or ""
        )
        explicit_type = ""
        if args.type_col:
            explicit_type = str(
                row.get(args.type_col)
                or row.get(LEGACY_SEQUENCE_TYPE_COLUMN)
                or ""
            )
        seq_type = _infer_type(seq_raw, explicit_type)
        seq = _clean_sequence(seq_raw, seq_type)
        if not seq:
            skipped.append({"row": idx, "name": name, "reason": "empty_or_invalid_sequence"})
            continue
        if seq_type == "DNA":
            if len(seq) < args.min_dna_bp:
                warnings.append(f"{name}: DNA sequence shorter than {args.min_dna_bp} bp")
            if len(seq) % 3 != 0:
                warnings.append(f"{name}: DNA sequence length is not a multiple of 3")
        records.append((_slug(name), seq, seq_type))

    os.makedirs(os.path.dirname(os.path.abspath(args.output)) or ".", exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as out:
        for name, seq, seq_type in records:
            out.write(f">{name}|type:{seq_type}|source:{os.path.basename(args.input)}\n{_wrap(seq)}\n")

    return {
        "status": "success" if records else "empty",
        "input": args.input,
        "output_fasta": args.output,
        "record_count": len(records),
        "skipped_count": len(skipped),
        "skipped": skipped,
        "warnings": warnings,
        "records_brief": [
            {"id": name, "sequence_type": seq_type, "length": len(seq)}
            for name, seq, seq_type in records[:20]
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--name-col", default="gene name")
    parser.add_argument("--seq-col", default="sequence")
    parser.add_argument("--type-col", default="sequence type")
    parser.add_argument("--min-dna-bp", type=int, default=30)
    args = parser.parse_args()
    try:
        print(json.dumps(convert(args), ensure_ascii=False, indent=2))
    except Exception as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False, indent=2))
        sys.exit(1)


if __name__ == "__main__":
    main()
