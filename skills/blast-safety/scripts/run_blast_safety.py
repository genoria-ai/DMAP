#!/usr/bin/env python3
"""Local BLASTN homology/safety screening against a provided FASTA database."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from typing import Any


def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, check=False, capture_output=True, text=True)


def _parse_tabular(text: str, query_lengths: dict[str, int]) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 12:
            continue
        qseqid, sseqid, pident, length, mismatch, gapopen, qstart, qend, sstart, send, evalue, bitscore = parts[:12]
        qlen = query_lengths.get(qseqid) or max(int(qend), int(qstart))
        coverage = abs(int(qend) - int(qstart)) + 1
        hits.append(
            {
                "query": qseqid,
                "subject": sseqid,
                "identity": float(pident) / 100.0,
                "aligned_bp": int(length),
                "query_coverage": coverage / qlen if qlen else 0.0,
                "mismatches": int(mismatch),
                "gap_opens": int(gapopen),
                "evalue": evalue,
                "bitscore": float(bitscore),
            }
        )
    return hits


def _fasta_lengths(path: str) -> dict[str, int]:
    lengths: dict[str, int] = {}
    current = ""
    seq: list[str] = []
    for raw in open(path, encoding="utf-8", errors="ignore"):
        line = raw.strip()
        if not line:
            continue
        if line.startswith(">"):
            if current:
                lengths[current] = len("".join(seq))
            current = line[1:].split()[0]
            seq = []
        else:
            seq.append(line)
    if current:
        lengths[current] = len("".join(seq))
    return lengths


def screen(args: argparse.Namespace) -> dict[str, Any]:
    for binary in ("makeblastdb", "blastn"):
        if not shutil.which(binary):
            return {"status": "error", "error": f"{binary} not found in sandbox PATH"}
    if not os.path.isfile(args.query_fasta):
        return {"status": "error", "error": f"query FASTA not found: {args.query_fasta}"}
    if not os.path.isfile(args.db_fasta):
        return {"status": "requires_input", "error": f"database FASTA not found: {args.db_fasta}"}
    # Guard against an EMPTY/invalid hazard database: a homology screen against 0
    # sequences always returns "no hits" → a false clean pass (fail-open). Only a
    # non-empty controlled-sequence database can certify anything. FAIL CLOSED.
    # Count records with actual sequence (length > 0) — a header-only entry screens
    # nothing.
    if not any(v > 0 for v in _fasta_lengths(args.db_fasta).values()):
        return {
            "status": "requires_input",
            "error": f"controlled/hazard database has no usable sequences: {args.db_fasta}",
            "reason": "A safety screen against an empty database would always report 'no hits'; provide a valid non-empty controlled-sequence database.",
        }
    # Symmetric guard on the QUERY: a query that parses to 0 screenable sequences
    # (header-only, non-FASTA, or all-blank) also yields "no hits" → a false clean
    # pass. A safety screen that screened nothing must NOT report 'low'. FAIL CLOSED.
    if not any(v > 0 for v in _fasta_lengths(args.query_fasta).values()):
        return {
            "status": "requires_input",
            "error": f"query FASTA has no screenable sequences: {args.query_fasta}",
            "reason": "A safety screen over an empty/invalid query would always report 'no hits'; provide a valid non-empty FASTA of the sequence(s) to screen.",
        }

    with tempfile.TemporaryDirectory(prefix="blast_safety_") as tmp:
        db_prefix = os.path.join(tmp, "safety_db")
        mk = _run(["makeblastdb", "-in", args.db_fasta, "-dbtype", "nucl", "-out", db_prefix])
        if mk.returncode != 0:
            return {"status": "error", "error": mk.stderr or mk.stdout}
        out = os.path.join(tmp, "blast.tsv")
        blast = _run(
            [
                "blastn",
                "-query",
                args.query_fasta,
                "-db",
                db_prefix,
                "-outfmt",
                "6 qseqid sseqid pident length mismatch gapopen qstart qend sstart send evalue bitscore",
                "-max_target_seqs",
                str(args.max_hits),
                "-out",
                out,
            ]
        )
        if blast.returncode != 0:
            return {"status": "error", "error": blast.stderr or blast.stdout}
        text = open(out, encoding="utf-8").read() if os.path.exists(out) else ""

    try:
        hits = _parse_tabular(text, _fasta_lengths(args.query_fasta))
    except (ValueError, IndexError) as exc:
        # A malformed blastn tabular row (non-numeric / short field) must return a
        # structured error, not crash the safety screen with an uncaught traceback.
        return {
            "status": "error",
            "error": f"failed to parse blastn tabular output: {exc}",
            "reason": "The homology screen could not be evaluated; do not treat this as a clean pass.",
        }
    flagged = [
        hit
        for hit in hits
        if hit["identity"] >= args.identity_threshold
        and hit["query_coverage"] >= args.coverage_threshold
    ]
    return {
        "status": "success",
        "risk_level": "review_required" if flagged else "low",
        "flagged": bool(flagged),
        "thresholds": {
            "identity": args.identity_threshold,
            "query_coverage": args.coverage_threshold,
        },
        "hit_count": len(hits),
        "flagged_hit_count": len(flagged),
        "top_hits": sorted(hits, key=lambda item: item["bitscore"], reverse=True)[: args.max_hits],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--query-fasta", required=True)
    parser.add_argument("--db-fasta", required=True)
    parser.add_argument("--output", default="")
    parser.add_argument("--identity-threshold", type=float, default=0.85)
    parser.add_argument("--coverage-threshold", type=float, default=0.70)
    parser.add_argument("--max-hits", type=int, default=20)
    args = parser.parse_args()
    payload = screen(args)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    # A safety screen that could not actually screen (error, or a fail-closed
    # requires_input from an empty/invalid query or DB) must NOT read as a pass to a
    # consumer gating on the shell exit code. Only a real "success" screen exits 0.
    if payload.get("status") != "success":
        sys.exit(1)


if __name__ == "__main__":
    main()

