#!/usr/bin/env python3
"""Validate a generated variant library before assembly.

Checks (severity-tagged): count == requested, DNA uniqueness (no duplicates),
translation validity (every record is a clean in-frame ORF), length consistency,
and basic synthesizability (GC content, homopolymer runs). Run AFTER
generate_library.py, BEFORE handing the FASTA to omega-assembly.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

CODONS = {
    "A": ["GCT", "GCC", "GCA", "GCG"], "R": ["CGT", "CGC", "CGA", "CGG", "AGA", "AGG"],
    "N": ["AAT", "AAC"], "D": ["GAT", "GAC"], "C": ["TGT", "TGC"], "Q": ["CAA", "CAG"],
    "E": ["GAA", "GAG"], "G": ["GGT", "GGC", "GGA", "GGG"], "H": ["CAT", "CAC"],
    "I": ["ATT", "ATC", "ATA"], "L": ["TTA", "TTG", "CTT", "CTC", "CTA", "CTG"],
    "K": ["AAA", "AAG"], "M": ["ATG"], "F": ["TTT", "TTC"],
    "P": ["CCT", "CCC", "CCA", "CCG"], "S": ["TCT", "TCC", "TCA", "TCG", "AGT", "AGC"],
    "T": ["ACT", "ACC", "ACA", "ACG"], "W": ["TGG"], "Y": ["TAT", "TAC"],
    "V": ["GTT", "GTC", "GTA", "GTG"], "*": ["TAA", "TAG", "TGA"],
}
CODON_TO_AA = {c: aa for aa, cs in CODONS.items() for c in cs}


def _read_fasta(path: str) -> dict[str, str]:
    recs: dict[str, str] = {}
    cur = None
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if line.startswith(">"):
            cur = line[1:].split()[0]
            recs[cur] = ""
        elif cur:
            recs[cur] += line.upper()
    return recs


def _translate(dna: str) -> str:
    return "".join(CODON_TO_AA.get(dna[i:i + 3], "X") for i in range(0, len(dna) - 2, 3))


def _gc(dna: str) -> float:
    return (dna.count("G") + dna.count("C")) / len(dna) if dna else 0.0


def _max_run(dna: str) -> int:
    best = run = 1 if dna else 0
    for i in range(1, len(dna)):
        run = run + 1 if dna[i] == dna[i - 1] else 1
        best = max(best, run)
    return best


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--input", required=True, help="variant_library.fasta")
    p.add_argument(
        "--design",
        required=True,
        help="library_design.json with explicit host/codon-table binding",
    )
    p.add_argument("--min-gc", type=float, default=0.30)
    p.add_argument("--max-gc", type=float, default=0.70)
    p.add_argument("--max-homopolymer", type=int, default=8)
    args = p.parse_args()

    if not os.path.isfile(args.input):
        print(json.dumps({"status": "error", "error": f"library FASTA not found: {args.input}"}, ensure_ascii=False))
        sys.exit(1)

    recs = _read_fasta(args.input)
    if not os.path.isfile(args.design):
        print(json.dumps({"status": "error", "error": f"library design not found: {args.design}"}, ensure_ascii=False))
        sys.exit(1)
    try:
        design = json.load(open(args.design, encoding="utf-8"))
    except Exception as exc:
        print(json.dumps({"status": "error", "error": f"invalid library design: {exc}"}, ensure_ascii=False))
        sys.exit(1)
    requested = int(design.get("requested_count") or len(recs))
    strategy = design.get("strategy", "unknown")

    checks: list[dict] = []

    def add(name: str, ok: bool, detail: str, severity: str = "hard") -> None:
        checks.append({"name": name, "passed": bool(ok), "detail": detail, "severity": severity})

    host = str(design.get("host") or "").strip()
    codon_host = str(design.get("codon_optimization_host") or "").strip()
    host_source = str(design.get("host_source") or "").strip()
    add(
        "explicit_host_binding",
        host == "e_coli" and codon_host == host and host_source == "explicit_cli",
        f"host={host or 'missing'}, codon_host={codon_host or 'missing'}, source={host_source or 'missing'}",
    )

    n = len(recs)
    # Count is a HARD check: a library far below the requested count (e.g. 2/200
    # from a small mutation space) must not pass as 'success'. The floor is capped at
    # `requested` so an explicit single-variant request (mutation_list, requested=1)
    # isn't hard-failed; large N keeps the 90% tolerance.
    _floor = min(requested, max(2, int(0.9 * requested))) if requested else 2
    add("count", n >= _floor,
        f"{n} variants (requested {requested})", "hard")

    dnas = list(recs.values())
    uniq = len(set(dnas))
    add("uniqueness", uniq == n, f"{uniq}/{n} unique DNA sequences")

    # translation validity: multiple of 3, no internal stop (except optional terminal)
    bad_frame = [k for k, v in recs.items() if len(v) % 3 != 0]
    add("in_frame", not bad_frame, f"{len(bad_frame)} records not a multiple of 3"
        + (f" (e.g. {bad_frame[0]})" if bad_frame else ""))
    bad_orf = []
    for k, v in recs.items():
        prot = _translate(v)
        core = prot[:-1] if prot.endswith("*") else prot
        if "*" in core or "X" in core:
            bad_orf.append(k)
    add("clean_orf", not bad_orf, f"{len(bad_orf)} records with internal stop / invalid codon"
        + (f" (e.g. {bad_orf[0]})" if bad_orf else ""))

    lengths = {len(v) for v in dnas}
    add("length_consistency", len(lengths) <= 3,
        f"{len(lengths)} distinct lengths " + (f"{sorted(lengths)}" if len(lengths) <= 5 else ""),
        "warning")

    gc_bad = [k for k, v in recs.items() if not (args.min_gc <= _gc(v) <= args.max_gc)]
    add("gc_content", len(gc_bad) <= 0.05 * n,
        f"{len(gc_bad)} records outside GC {args.min_gc}-{args.max_gc}", "warning")

    hp_bad = [k for k, v in recs.items() if _max_run(v) > args.max_homopolymer]
    add("homopolymer", len(hp_bad) <= 0.05 * n,
        f"{len(hp_bad)} records with homopolymer run > {args.max_homopolymer}", "warning")

    hard_failed = [c for c in checks if not c["passed"] and c["severity"] == "hard"]
    warns = [c for c in checks if not c["passed"] and c["severity"] == "warning"]
    status = "success" if not hard_failed else "requires_review"
    print(json.dumps({
        "status": status,
        "summary": f"Variant-library validation: {n} sequences (strategy={strategy}); "
                   f"{len(checks) - len(hard_failed) - len(warns)}/{len(checks)} checks passed"
                   + (f"; {len(hard_failed)} hard failure(s)" if hard_failed else "")
                   + (f"; {len(warns)} warning(s)" if warns else ""),
        "metrics": {"variant_count": n, "unique_count": uniq, "requested_count": requested, "strategy": strategy},
        "checks": checks,
    }, ensure_ascii=False))
    # Non-zero exit on ANY hard failure so a pipeline step gating on the shell exit
    # code does not proceed with a broken (duplicate/miscounted) library. (status is
    # only ever 'success'/'requires_review' on this path, so keying on 'error' never
    # fired.)
    if hard_failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
