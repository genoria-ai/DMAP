#!/usr/bin/env python3
"""Conservative IGSC-like screen using local metadata and optional BLAST."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path


SENSITIVE_TERM_ALIASES = {
    "pathogen": "pathogen",
    "toxin": "toxin",
    "virulence": "virulence",
    "infection": "infection",
    "select agent": "select agent",
    "bsl-3": "bsl-3",
    "bsl-4": "bsl-4",
    # Input-only compatibility aliases; findings expose canonical English only.
    "\u75c5\u539f": "pathogen",
    "\u6bd2\u7d20": "toxin",
    "\u6bd2\u529b": "virulence",
    "\u611f\u67d3": "infection",
}


def _metadata_hits(path: str) -> list[str]:
    text = Path(path).read_text(encoding="utf-8", errors="ignore").lower()
    return list(
        dict.fromkeys(
            canonical
            for alias, canonical in SENSITIVE_TERM_ALIASES.items()
            if alias in text
        )
    )


def screen(args: argparse.Namespace) -> dict:
    if not os.path.isfile(args.input):
        return {
            "status": "error",
            "error": f"input not found: {args.input}",
            "risk_level": "unknown",
            "requires_expert_review": True,
        }
    term_hits = _metadata_hits(args.input)
    if not args.controlled_fasta or not os.path.isfile(args.controlled_fasta):
        # No controlled-sequence database → the screen CANNOT certify safety.
        # FAIL CLOSED: escalate to expert review, never report a clean pass.
        # A sensitive-term hit without a DB is treated as high risk.
        return {
            "status": "requires_review",
            "risk_level": "high" if term_hits else "unknown",
            "requires_expert_review": True,
            "reason": "No controlled-sequence FASTA/database was provided; cannot certify IGSC screen.",
            "metadata_hits": term_hits,
        }

    script = Path(__file__).resolve().parents[2] / "blast-safety" / "scripts" / "run_blast_safety.py"
    proc = subprocess.run(
        [
            sys.executable,
            str(script),
            "--query-fasta",
            args.input,
            "--db-fasta",
            args.controlled_fasta,
            "--identity-threshold",
            str(args.identity_threshold),
            "--coverage-threshold",
            str(args.coverage_threshold),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    try:
        blast_payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        blast_payload = {"status": "error", "error": proc.stderr or proc.stdout}

    if blast_payload.get("status") != "success":
        # The BLAST sub-screen did NOT complete (missing blastn/makeblastdb,
        # malformed/empty controlled DB, crash, non-JSON output). A screen that
        # could not run MUST NOT be reported as clean — FAIL CLOSED: non-low risk
        # + expert review so a "screen that couldn't run" can never look like a
        # clean pass to downstream consumers keying on risk_level.
        return {
            "status": "requires_review",
            "risk_level": "high" if term_hits else "unknown",
            "requires_expert_review": True,
            "reason": "IGSC BLAST sub-screen did not complete; cannot certify safety.",
            "metadata_hits": term_hits,
            "blast_screen": blast_payload,
        }

    flagged = bool(term_hits) or bool(blast_payload.get("flagged"))
    return {
        "status": "success",
        "risk_level": "high" if flagged else "low",
        "requires_expert_review": flagged,
        "metadata_hits": term_hits,
        "blast_screen": blast_payload,
        "note": "Local IGSC wrapper requires an approved controlled database for production use.",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True)
    parser.add_argument("--controlled-fasta", default="")
    parser.add_argument("--output", default="")
    parser.add_argument("--identity-threshold", type=float, default=0.85)
    parser.add_argument("--coverage-threshold", type=float, default=0.70)
    args = parser.parse_args()
    payload = screen(args)
    if args.output:
        Path(args.output).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    # Only a genuine execution error exits non-zero; "requires_review" (incl.
    # the fail-closed uncertified cases) exits 0 so the flow escalates to a
    # biosafety review interrupt rather than treating it as a tool crash.
    if payload.get("status") == "error":
        sys.exit(1)


if __name__ == "__main__":
    main()
