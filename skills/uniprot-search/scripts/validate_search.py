#!/usr/bin/env python3
"""Validate UniProt search results for completeness and quality.

Usage:
    python validate_search.py --input /path/to/search_results.json --organism "Homo sapiens"
"""

import argparse
import json
import os
import sys

ORGANISM_ALIASES = {
    "e. coli": ["escherichia coli"],
    "e.coli": ["escherichia coli"],
    "human": ["homo sapiens"],
    "mouse": ["mus musculus"],
    "yeast": ["saccharomyces cerevisiae"],
    "fly": ["drosophila melanogaster"],
    "worm": ["caenorhabditis elegans"],
    "rat": ["rattus norvegicus"],
    "zebrafish": ["danio rerio"],
    "b. subtilis": ["bacillus subtilis"],
}


def make_check(name, passed, severity, message, value=None, threshold=None):
    c = {"name": name, "pass": passed, "severity": severity, "message": message}
    if value is not None:
        c["value"] = value
    if threshold is not None:
        c["threshold"] = threshold
    return c


def organism_matches(result_org, expected_org):
    if not expected_org:
        return True
    r = result_org.lower().strip()
    e = expected_org.lower().strip()
    if e in r or r in e:
        return True
    for alias, expansions in ORGANISM_ALIASES.items():
        if e == alias or e in expansions:
            return any(exp in r for exp in expansions) or alias in r
    return False


def validate(data, organism):
    checks = []
    results = data.get("results", [])

    # 1. non_empty_results
    # A bounded search that returns zero records is valid negative evidence,
    # not an execution/validator failure.  Keep it visible as a warning so the
    # standalone lookup can finish with its empty JSON/FASTA artifacts and a
    # multi-source workflow can continue to an independent nucleotide source.
    count = len(results)
    checks.append(make_check(
        "non_empty_results", count > 0, "warning",
        f"Found {count} results" if count > 0 else "No results found",
        value=count, threshold="> 0"))

    if not results:
        return checks

    # 2. sequence_length_range
    out_of_range = []
    for r in results:
        aa_len = r.get("length", 0)
        dna_len = aa_len * 3
        if dna_len < 150 or dna_len > 4000:
            out_of_range.append(f"{r.get('accession','?')}({dna_len}bp)")
    checks.append(make_check(
        "sequence_length_range", len(out_of_range) == 0, "warning",
        f"All sequences within 150-4000bp DNA range" if not out_of_range
        else f"{len(out_of_range)} out of range: {out_of_range[:3]}",
        value=len(out_of_range), threshold="150-4000bp (aa*3)"))

    # 3. gc_content_range (rough estimate from protein via standard codon table)
    gc_issues = []
    for r in results:
        seq = r.get("sequence", "")
        if not seq:
            continue
        # Rough GC estimate: count amino acids that tend to have GC-rich codons
        gc_rich = set("GARPLW")  # Ala, Arg, Pro, Gly, Leu(some), Trp
        at_rich = set("FYNKII")  # Phe, Tyr, Asn, Lys, Ile
        gc_count = sum(1 for aa in seq.upper() if aa in gc_rich)
        ratio = gc_count / len(seq) if seq else 0.5
        est_gc = 0.3 + ratio * 0.4  # rough mapping to 0.3-0.7 range
        if est_gc < 0.25 or est_gc > 0.75:
            gc_issues.append(r.get("accession", "?"))
    checks.append(make_check(
        "gc_content_range", len(gc_issues) == 0, "warning",
        f"GC content estimates within 25-75%" if not gc_issues
        else f"{len(gc_issues)} sequences with extreme estimated GC: {gc_issues[:3]}",
        value=len(gc_issues), threshold="25-75% estimated"))

    # 4. orf_completeness
    incomplete = []
    for r in results:
        seq = r.get("sequence", "")
        if not seq:
            incomplete.append(f"{r.get('accession','?')}(empty)")
            continue
        issues = []
        if not seq.startswith("M"):
            issues.append("no start M")
        if "*" in seq[:-1]:  # internal stop codon
            issues.append("internal stop *")
        if issues:
            incomplete.append(f"{r.get('accession','?')}({','.join(issues)})")
    checks.append(make_check(
        "orf_completeness", len(incomplete) == 0, "error",
        f"All ORFs complete (start M, no internal stops)" if not incomplete
        else f"{len(incomplete)} incomplete ORFs: {incomplete[:3]}",
        value=len(incomplete), threshold="0 incomplete"))

    # 5. organism_match
    if organism:
        mismatched = [r.get("accession", "?") for r in results
                      if not organism_matches(r.get("organism", ""), organism)]
        checks.append(make_check(
            "organism_match", len(mismatched) == 0, "warning",
            f"All results match organism '{organism}'" if not mismatched
            else f"{len(mismatched)} don't match '{organism}': {mismatched[:3]}",
            value=len(mismatched), threshold=f"match '{organism}'"))
    else:
        checks.append(make_check(
            "organism_match", True, "warning",
            "No --organism specified, skipping organism match check"))

    # 6. swissprot_preferred
    reviewed_count = sum(1 for r in results
                         if "_" in r.get("entry_name", r.get("accession", ""))
                         and not r.get("entry_name", "")[-1:].isdigit())
    checks.append(make_check(
        "swissprot_preferred", reviewed_count > 0, "warning",
        f"{reviewed_count}/{count} appear to be Swiss-Prot reviewed entries"
        if reviewed_count > 0 else "No Swiss-Prot reviewed entries detected",
        value=reviewed_count, threshold="> 0 preferred"))

    # 7. cds_available
    no_cds = [r.get("accession", "?") for r in results
              if not r.get("embl_ids") and not r.get("cross_references")]
    checks.append(make_check(
        "cds_available", len(no_cds) < count, "warning",
        f"CDS references available for {count - len(no_cds)}/{count} entries"
        if len(no_cds) < count else "No EMBL/CDS cross-references found in any entry",
        value=count - len(no_cds), threshold="> 0 with CDS"))

    return checks


def main():
    parser = argparse.ArgumentParser(description="Validate UniProt search results")
    parser.add_argument("--input", required=True, help="Search results JSON file (absolute path)")
    parser.add_argument("--organism", default="", help="Expected organism name for matching")
    parser.add_argument(
        "--output",
        default="",
        help="Optional path to write the validation JSON. Kept for executor compatibility.",
    )
    args = parser.parse_args()

    if not os.path.isfile(args.input):
        print(json.dumps({"status": "error", "error": f"File not found: {args.input}"}))
        sys.exit(1)

    try:
        with open(args.input) as f:
            data = json.load(f)
    except Exception as e:
        print(json.dumps({"status": "error", "error": f"Failed to parse JSON: {e}"}))
        sys.exit(1)

    checks = validate(data, args.organism)

    fail_count = sum(1 for c in checks if not c["pass"] and c["severity"] == "error")
    warn_count = sum(1 for c in checks if not c["pass"] and c["severity"] == "warning")
    pass_count = sum(1 for c in checks if c["pass"])

    status = "fail" if fail_count > 0 else "warn" if warn_count > 0 else "pass"
    result = {
        "status": status,
        "summary": f"{pass_count}/{len(checks)} checks passed" +
                   (f", {fail_count} failed, {warn_count} warnings" if fail_count or warn_count else ""),
        "checks": checks,
        "pass_count": pass_count, "fail_count": fail_count, "warn_count": warn_count,
        "error": None,
    }
    if args.output:
        os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
        with open(args.output, "w", encoding="utf-8") as handle:
            json.dump(result, handle, ensure_ascii=False, indent=2)

    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
