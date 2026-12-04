#!/usr/bin/env python3
"""Validate a real OMEGA Golden Gate design (produced by run_omega.py).

Consumes ``oligo_design.json`` (source="omega") and validates it against
OMEGA-appropriate criteria, using omega's own calibrated ``min_gene_fidelity``
(from NEB ligation-fidelity data) rather than an overlap heuristic.

Usage:
    python validate_assembly.py --input /path/to/oligo_design.json \
        [--original /path/to/sequences.fasta] [--min-fidelity 0.70]
"""

import argparse
import hashlib
import json
import sys
from pathlib import Path

_REVIEW_CONTRACT_PATH = Path(__file__).resolve().parent.parent / "contracts" / "review_interactions.v1.json"
_REVIEW_CONTRACT_RELATIVE_PATH = "skills/omega-assembly/contracts/review_interactions.v1.json"
_REVIEW_CONTRACT_ID = "omega-assembly.review-interactions.v1"


def _review_interaction():
    content = _REVIEW_CONTRACT_PATH.read_bytes()
    payload = json.loads(content.decode("utf-8"))
    interaction = (payload.get("interactions") or {}).get("design_complete")
    if (
        payload.get("schema_version") != "skill_interaction_contract.v1"
        or payload.get("contract_id") != _REVIEW_CONTRACT_ID
        or payload.get("owner_skill") != "omega-assembly"
        or not isinstance(interaction, dict)
        or interaction.get("kind") != "review"
        or interaction.get("review_type") != "assembly_review"
    ):
        raise ValueError("omega_review_contract_invalid")
    binding = {
        "schema_version": "skill_interaction_binding.v1",
        "contract_id": _REVIEW_CONTRACT_ID,
        "interaction_id": "design_complete",
        "owner_skill": "omega-assembly",
        "path": _REVIEW_CONTRACT_RELATIVE_PATH,
        "sha256": "sha256:" + hashlib.sha256(content).hexdigest(),
    }
    return interaction, binding

# Type-IIS recognition sites (5'->3') per enzyme; oligos must carry the site.
_ENZYME_SITE = {
    "BsaI": "GGTCTC", "BsmBI": "CGTCTC", "Esp3I": "CGTCTC",
    "BbsI": "GAAGAC", "SapI": "GCTCTTC",
}


def _revcomp(seq):
    comp = {"A": "T", "T": "A", "G": "C", "C": "G"}
    return "".join(comp.get(c, c) for c in reversed(seq.upper()))


def main():
    p = argparse.ArgumentParser(description="Validate OMEGA Golden Gate design")
    p.add_argument("--input", required=True, help="oligo_design.json (absolute path)")
    p.add_argument("--original", default="", help="(optional) original FASTA")
    p.add_argument("--min-fidelity", type=float, default=0.70,
                   help="min acceptable min_gene_fidelity (default 0.70; >0.90 recommended)")
    args = p.parse_args()

    try:
        with open(args.input) as f:
            data = json.load(f)
    except Exception as e:
        print(json.dumps({"status": "error", "error": str(e)}))
        sys.exit(1)

    if data.get("source") != "omega":
        print(json.dumps({"status": "error",
                          "error": "oligo_design.json is not OMEGA output (source!='omega')"}))
        sys.exit(1)

    oligos = data.get("oligos", [])
    genes = data.get("genes", [])
    pools = data.get("pools", [])
    if not oligos:
        print(json.dumps({"status": "error", "error": "No oligos in design"}))
        sys.exit(1)

    min_gene_fid = float(data.get("min_gene_fidelity", 0.0))
    enzyme = (data.get("omega_params", {}) or {}).get("enzyme", "BsaI")
    site = _ENZYME_SITE.get(enzyme, "GGTCTC")

    checks = []

    # 1. assembly_fidelity (error) — omega's calibrated min_gene_fidelity (NEB data)
    good = min_gene_fid >= 0.90
    checks.append({
        "name": "assembly_fidelity", "pass": min_gene_fid >= args.min_fidelity,
        "severity": "error",
        "message": f"min_gene_fidelity = {min_gene_fid:.1%}"
            + (" (good)" if good else " (acceptable)" if min_gene_fid >= args.min_fidelity else " (too low — re-cluster subpools)"),
        "value": round(min_gene_fid, 4), "threshold": f">={args.min_fidelity} (>=0.90 recommended)",
    })

    # 2. per_gene_fidelity_floor (error) — worst individual gene
    gene_fids = [float(g.get("min_gene_fidelity", 0.0)) for g in genes if g.get("min_gene_fidelity") is not None]
    worst_gene = min(gene_fids) if gene_fids else min_gene_fid
    checks.append({
        "name": "per_gene_fidelity_floor", "pass": worst_gene >= args.min_fidelity,
        "severity": "error",
        "message": f"worst gene fidelity = {worst_gene:.1%} over {len(gene_fids)} genes",
        "value": round(worst_gene, 4), "threshold": f">={args.min_fidelity}",
    })

    # 3. golden_gate_sites_present (error) — oligos must carry the Type-IIS site
    with_site = sum(1 for o in oligos
                    if site in (o.get("sequence", "").upper())
                    or _revcomp(site) in (o.get("sequence", "").upper()))
    frac = with_site / len(oligos) if oligos else 0.0
    checks.append({
        "name": "golden_gate_sites_present", "pass": frac >= 0.90, "severity": "error",
        "message": f"{with_site}/{len(oligos)} oligos carry {enzyme} site ({site})",
        "value": round(frac, 3), "threshold": ">=0.90",
    })

    # 4. all_genes_assigned (error) — every gene got oligos
    genes_with_oligos = {o.get("gene") for o in oligos}
    declared = {g.get("gene_id") for g in genes} or genes_with_oligos
    missing = [g for g in declared if g and g not in genes_with_oligos]
    checks.append({
        "name": "all_genes_assigned", "pass": not missing, "severity": "error",
        "message": "All genes have oligos" if not missing else f"{len(missing)} gene(s) without oligos",
        "value": len(genes_with_oligos), "threshold": "every gene assigned",
    })

    # 5. subpool_sizes (warning) — pools not overloaded vs GG-site budget
    big_pools = [p for p in pools if int(p.get("n_genes", 0)) > 25]
    checks.append({
        "name": "subpool_sizes", "pass": not big_pools, "severity": "warning",
        "message": f"{len(pools)} subpool(s), max {max([int(p.get('n_genes', 0)) for p in pools], default=0)} genes/pool",
        "value": [int(p.get("n_genes", 0)) for p in pools], "threshold": "<=25 genes/subpool",
    })

    # 6. oligo_count_reasonable (warning)
    gc = data.get("gene_count", len(declared)) or 1
    per_gene = len(oligos) / gc
    checks.append({
        "name": "oligo_count_reasonable", "pass": 1.0 <= per_gene <= 12.0, "severity": "warning",
        "message": f"{len(oligos)} oligos / {gc} genes = {per_gene:.1f} per gene",
        "value": round(per_gene, 1), "threshold": "~2-8 oligos/gene",
    })

    errs = sum(1 for c in checks if not c["pass"] and c["severity"] == "error")
    warns = sum(1 for c in checks if not c["pass"] and c["severity"] == "warning")
    pc = sum(1 for c in checks if c["pass"])
    status = "fail" if errs else "warn" if warns else "pass"

    result = {
        "status": status,
        "summary": f"{pc}/{len(checks)} checks passed; min_gene_fidelity={min_gene_fid:.1%}",
        "checks": checks,
        "pass_count": pc, "fail_count": errs, "warn_count": warns,
        "fidelity": round(min_gene_fid, 4),
        "error": None,
    }
    if errs == 0:
        interaction, binding = _review_interaction()
        result["next_review"] = {
            "tool": "request_expert_review",
            "review_type": interaction["review_type"],
            "summary": interaction["summary"],
            "reasoning": interaction["reasoning"],
            "data": {
                "decision": "requires_review",
                "validation": {key: value for key, value in result.items() if key != "next_review"},
                "design_file": str(Path(args.input).resolve()),
                "review_contract_required": True,
                "review_contract_id": binding["contract_id"],
                "review_contract": binding,
                "interaction_contract": binding,
            },
            "options": interaction["actions"],
            "review_contract_required": True,
            "review_contract_id": binding["contract_id"],
            "review_contract": binding,
        }
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
