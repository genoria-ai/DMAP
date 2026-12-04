#!/usr/bin/env python3
"""Generate a mutant / variant library — N variant DNA sequences from ONE template.

Core of the "assemble N variants of gene X → generate N sequences → assemble" path: when the user wants a
library of a single gene (e.g. 200 GFP variants), we can't search N natural
sequences — we DESIGN them from one template and hand a multi-record FASTA to
`omega-assembly` (which already accepts `--input gene_variants.fasta`, multi-record).

Strategies (v1):
  - random         : error-prone point mutagenesis — N unique variants, each with
                     `--num-mutations` random amino-acid substitutions.
  - codon_variants : synonymous codon diversification — N DNA sequences encoding
                     the SAME protein, different codons (expression/synthesis screen).
  - mutation_list  : apply user-provided mutation sets (A123G form), one variant per set.

Output: `<gene>_variant_library.fasta` (N records, synthesis-ready DNA) +
`<gene>_library_design.json` (strategy / counts / diversity metrics), both under the
workspace. stdout is a compact JSON summary (<2KB).
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import sys

# --- Standard genetic code: amino acid -> synonymous codons ------------------
CODONS: dict[str, list[str]] = {
    "A": ["GCT", "GCC", "GCA", "GCG"],
    "R": ["CGT", "CGC", "CGA", "CGG", "AGA", "AGG"],
    "N": ["AAT", "AAC"],
    "D": ["GAT", "GAC"],
    "C": ["TGT", "TGC"],
    "Q": ["CAA", "CAG"],
    "E": ["GAA", "GAG"],
    "G": ["GGT", "GGC", "GGA", "GGG"],
    "H": ["CAT", "CAC"],
    "I": ["ATT", "ATC", "ATA"],
    "L": ["TTA", "TTG", "CTT", "CTC", "CTA", "CTG"],
    "K": ["AAA", "AAG"],
    "M": ["ATG"],
    "F": ["TTT", "TTC"],
    "P": ["CCT", "CCC", "CCA", "CCG"],
    "S": ["TCT", "TCC", "TCA", "TCG", "AGT", "AGC"],
    "T": ["ACT", "ACC", "ACA", "ACG"],
    "W": ["TGG"],
    "Y": ["TAT", "TAC"],
    "V": ["GTT", "GTC", "GTA", "GTG"],
    "*": ["TAA", "TAG", "TGA"],
}
# E. coli high-frequency codon per amino acid.  It is selected only by an
# explicit ``--host e_coli``; there is no implicit host fallback.
ECOLI_PREF: dict[str, str] = {
    "A": "GCG", "R": "CGC", "N": "AAC", "D": "GAT", "C": "TGC", "Q": "CAG",
    "E": "GAA", "G": "GGC", "H": "CAT", "I": "ATT", "L": "CTG", "K": "AAA",
    "M": "ATG", "F": "TTT", "P": "CCG", "S": "AGC", "T": "ACC", "W": "TGG",
    "Y": "TAT", "V": "GTG", "*": "TAA",
}
HOST_CODON_PREFERENCES: dict[str, dict[str, str]] = {"e_coli": ECOLI_PREF}
HOST_ALIASES = {
    "e_coli": "e_coli",
    "ecoli": "e_coli",
    "e_coli_k12": "e_coli",
    "escherichia_coli": "e_coli",
}
# DNA codon -> amino acid (for translation).
CODON_TO_AA: dict[str, str] = {c: aa for aa, cs in CODONS.items() for c in cs}
AA_ALPHABET = "ACDEFGHIKLMNPQRSTVWY"


def _err(msg: str) -> None:
    print(json.dumps({"status": "error", "error": msg}, ensure_ascii=False))
    sys.exit(1)


def _slugify(value: str | None) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", str(value or "").lower()).strip("_")
    return slug or "gene"


def _clean(seq: str) -> str:
    return re.sub(r"\s+", "", str(seq)).upper()


def _is_protein(seq: str) -> bool:
    up = _clean(seq)
    if not up:
        return False
    non_dna = sum(1 for c in up if c not in "ATCGN")
    return non_dna > len(up) * 0.1


def _translate(dna: str) -> str:
    dna = _clean(dna)
    aa = []
    for i in range(0, len(dna) - 2, 3):
        aa.append(CODON_TO_AA.get(dna[i:i + 3], "X"))
    prot = "".join(aa)
    return prot[:-1] if prot.endswith("*") else prot


def _reverse_translate(
    protein: str,
    codon_preferences: dict[str, str],
    rng: random.Random | None = None,
) -> str:
    """Protein -> DNA using the explicitly selected host preference table."""
    out = []
    for aa in _clean(protein):
        if aa == "*":
            out.append("TAA")
            continue
        codons = CODONS.get(aa)
        if not codons:
            out.append("NNN")
        elif rng is None:
            out.append(codon_preferences.get(aa, codons[0]))
        else:
            out.append(rng.choice(codons))
    return "".join(out)


def _protein_to_dna(
    protein: str,
    codon_preferences: dict[str, str],
    rng: random.Random | None = None,
) -> str:
    """Reverse-translate to synthesis-ready DNA, ALWAYS terminated by a stop codon.

    _translate strips the template's terminal '*' so mutagenesis operates on the
    mature coding sequence; without re-adding a stop here every variant would be a
    stop-less ORF that reads through into downstream vector sequence. Append exactly
    one stop codon (skip if the protein already carries a trailing '*')."""
    dna = _reverse_translate(protein, codon_preferences, rng=rng)
    if not _clean(protein).endswith("*"):
        dna += codon_preferences["*"]
    return dna


def _apply_mutations(protein: str, mutations: list[str]) -> tuple[str, list[str], list[str]]:
    """Apply A123G-form mutations (1-based). Returns (mutated_protein, applied, warnings).

    The wild-type residue in the spec (the leading letter of A123G) is CHECKED against
    the template at that position: a mismatch (e.g. a UniProt-vs-mature-protein
    off-by-one, or a wrong residue) is SKIPPED and reported, never silently applied to
    the wrong position under a correct-looking annotation."""
    seq = list(_clean(protein))
    applied = []
    warnings = []
    for mut in mutations:
        m = re.fullmatch(r"([A-Z*])(\d+)([A-Z*])", str(mut).strip().upper())
        if not m:
            warnings.append(f"{mut}: unparseable (expected e.g. A123G)")
            continue
        old, pos_text, new = m.groups()
        idx = int(pos_text) - 1
        if not (0 <= idx < len(seq)):
            warnings.append(f"{old}{pos_text}{new}: position out of range (protein len {len(seq)})")
            continue
        if seq[idx] != old:
            warnings.append(
                f"{old}{pos_text}{new}: template residue at {pos_text} is {seq[idx]}, not {old}"
                " — skipped (check numbering)"
            )
            continue
        seq[idx] = new
        applied.append(f"{old}{idx + 1}{new}")
    return "".join(seq), applied, warnings


def _read_template(value: str) -> tuple[str, str]:
    """Return (gene_id, protein_sequence). Accepts FASTA path, JSON path, or raw seq."""
    gene_id, raw = "template", ""
    if os.path.isfile(value):
        if value.lower().endswith(".json"):
            try:
                payload = json.load(open(value, encoding="utf-8"))
            except Exception as exc:
                _err(f"cannot read JSON template {value}: {exc}")
            gene_id = _slugify(
                payload.get("requested_variant")
                or payload.get("requested_target")
                or payload.get("gene_slug")
                or payload.get("source_accession")
            )
            for k in ("protein_sequence", "sequence", "optimized_sequence",
                      "nucleotide_sequence", "dna_sequence"):
                cand = payload.get(k)
                if isinstance(cand, str) and len(_clean(cand)) >= 9:
                    raw = _clean(cand)
                    break
            if not raw:
                _err(f"no sequence field found in {value}")
        else:
            try:
                from Bio import SeqIO
                rec = next(SeqIO.parse(value, "fasta"))
                gene_id, raw = _slugify(rec.id), _clean(str(rec.seq))
            except Exception as exc:
                _err(f"cannot read FASTA template {value}: {exc}")
    else:
        raw = _clean(value)
        if len(raw) < 9:
            _err("template sequence too short / not found")
    protein = _translate(raw) if not _is_protein(raw) else raw
    if not protein:
        _err("template protein sequence is empty after translation")
    return gene_id, protein


def _hamming(a: str, b: str) -> int:
    return sum(1 for x, y in zip(a, b) if x != y) + abs(len(a) - len(b))


# --- Strategies --------------------------------------------------------------
def gen_random(protein: str, n: int, num_mut: int, rng: random.Random) -> list[dict]:
    """N unique protein variants, each with `num_mut` random AA substitutions."""
    L = len(protein)
    if num_mut < 1 or num_mut > L:
        raise ValueError(
            f"num_mutations must be between 1 and template length {L}, got {num_mut}"
        )
    variants: dict[str, dict] = {}
    attempts = 0
    max_attempts = n * 200
    while len(variants) < n and attempts < max_attempts:
        attempts += 1
        positions = rng.sample(range(L), num_mut)
        seq = list(protein)
        muts = []
        for pos in positions:
            old = seq[pos]
            choices = [a for a in AA_ALPHABET if a != old]
            new = rng.choice(choices)
            seq[pos] = new
            muts.append(f"{old}{pos + 1}{new}")
        variant = "".join(seq)
        if variant not in variants and variant != protein:
            variants[variant] = {"protein": variant, "mutations": sorted(muts)}
    return list(variants.values())


def gen_codon_variants(
    protein: str,
    n: int,
    rng: random.Random,
    codon_preferences: dict[str, str],
) -> list[dict]:
    """N unique DNA sequences encoding the SAME protein (synonymous diversity)."""
    seen: set[str] = set()
    out: list[dict] = []
    attempts = 0
    max_attempts = n * 200
    while len(out) < n and attempts < max_attempts:
        attempts += 1
        dna = _protein_to_dna(protein, codon_preferences, rng=rng)
        if dna not in seen:
            seen.add(dna)
            out.append({"protein": protein, "dna": dna, "mutations": []})
    return out


def gen_mutation_list(protein: str, mutation_sets: list[list[str]]) -> list[dict]:
    """One variant per user-provided mutation set (A123G form)."""
    out: list[dict] = []
    for mset in mutation_sets:
        variant, applied, warnings = _apply_mutations(protein, mset)
        out.append({"protein": variant, "mutations": applied, "warnings": warnings})
    return out


def _parse_mutation_sets(spec: str) -> list[list[str]]:
    """Parse --mutations: a file (one set per line) or inline 'F64L,S65T;A206K'."""
    text = ""
    if spec and os.path.isfile(spec):
        text = open(spec, encoding="utf-8").read()
    else:
        text = spec or ""
    sets: list[list[str]] = []
    for line in re.split(r"[;\n]+", text):
        toks = [t.strip() for t in re.split(r"[,\s]+", line) if t.strip()]
        if toks:
            sets.append(toks)
    return sets


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--template", required=True, help="Template FASTA/JSON path or raw sequence (protein or DNA)")
    p.add_argument("--strategy", required=True, choices=["random", "codon_variants", "mutation_list"])
    p.add_argument("--count", type=int, default=0, help="Number of variants N (random/codon_variants)")
    p.add_argument(
        "--num-mutations",
        type=int,
        default=None,
        help="Explicit AA substitutions per variant (required for random)",
    )
    p.add_argument("--mutations", default="", help="mutation_list: file (one set/line) or 'F64L,S65T;A206K'")
    p.add_argument(
        "--host",
        required=True,
        help="Explicitly confirmed expression host for reverse translation",
    )
    p.add_argument("--gene-name", default="", help="Override gene id/slug for output filenames")
    p.add_argument("--output-dir", required=True)
    p.add_argument("--seed", type=int, default=42)
    args = p.parse_args()

    rng = random.Random(args.seed)
    host = HOST_ALIASES.get(_slugify(args.host))
    if host not in HOST_CODON_PREFERENCES:
        _err(
            f"unsupported --host={args.host}; this release has no verified "
            "host-specific codon preference table for that host"
        )
    codon_preferences = HOST_CODON_PREFERENCES[host]
    gene_id, protein = _read_template(args.template)
    gene_slug = _slugify(args.gene_name or gene_id)

    if args.strategy == "mutation_list":
        sets = _parse_mutation_sets(args.mutations)
        if not sets:
            _err("mutation_list strategy requires --mutations (file or 'F64L,S65T;...')")
        variants = gen_mutation_list(protein, sets)
    else:
        n = args.count
        if n < 2:
            _err(f"{args.strategy} strategy requires --count >= 2 (got {n})")
        if args.strategy == "random":
            if args.num_mutations is None:
                _err(
                    "random strategy requires explicit --num-mutations; "
                    "no biological mutation-count default is applied"
                )
            if args.num_mutations < 1 or args.num_mutations > len(protein):
                _err(
                    "--num-mutations must be between 1 and the template protein "
                    f"length ({len(protein)}), got {args.num_mutations}"
                )
            variants = gen_random(protein, n, args.num_mutations, rng)
        else:
            variants = gen_codon_variants(protein, n, rng, codon_preferences)

    if not variants:
        _err("no variants generated")

    # Materialize synthesis-ready DNA for each variant (dedupe by DNA). Keep the
    # source variant alongside its record so annotations never drift after a dedup
    # skip, and number kept records SEQUENTIALLY (no gaps).
    records: list[tuple[str, str, dict]] = []
    seen_dna: set[str] = set()
    for v in variants:
        dna = v.get("dna") or _protein_to_dna(
            v["protein"], codon_preferences, rng=None
        )
        if dna in seen_dna:
            continue
        seen_dna.add(dna)
        name = f"{gene_slug}_var{len(records) + 1:04d}"
        records.append((name, dna, v))

    requested = args.count if args.strategy != "mutation_list" else len(variants)
    os.makedirs(args.output_dir, exist_ok=True)
    fasta_path = os.path.join(args.output_dir, f"{gene_slug}_variant_library.fasta")
    with open(fasta_path, "w", encoding="utf-8") as fh:
        for name, dna, _v in records:
            fh.write(f">{name}\n")
            for j in range(0, len(dna), 70):
                fh.write(dna[j:j + 70] + "\n")

    # Surface any per-variant warnings (e.g. mutation_list wild-type mismatches).
    lib_warnings: list[str] = []
    for name, _dna, v in records:
        for w in v.get("warnings") or []:
            lib_warnings.append(f"{name}: {w}")

    # Diversity metrics
    mut_counts = [len(v.get("mutations") or []) for v in variants if v.get("mutations") is not None]
    aa_len = len(protein)
    dna_len = len(records[0][1]) if records else 0
    diversity = {
        "unique_dna": len(records),
        "protein_length_aa": aa_len,
        "dna_length_bp": dna_len,
        "avg_mutations_per_variant": round(sum(mut_counts) / len(mut_counts), 2) if mut_counts else 0,
        "identical_protein": args.strategy == "codon_variants",
    }
    design = {
        "gene_slug": gene_slug,
        "strategy": args.strategy,
        "requested_count": requested,
        "generated_count": len(records),
        "host": host,
        "codon_optimization_host": host,
        "host_source": "explicit_cli",
        "template_length_aa": aa_len,
        "generation_parameters": {
            "count": requested,
            "num_mutations": (
                args.num_mutations if args.strategy == "random" else None
            ),
            "seed": args.seed,
        },
        "diversity_metrics": diversity,
        "warnings": lib_warnings,
        "variants": [{"name": name, "mutations": v.get("mutations", [])}
                     for (name, _dna, v) in records][:50],
    }
    design_path = os.path.join(args.output_dir, f"{gene_slug}_library_design.json")
    with open(design_path, "w", encoding="utf-8") as fh:
        json.dump(design, fh, ensure_ascii=False, indent=2)

    # Floor is capped at `requested` so an explicit single-variant request
    # (mutation_list with one set → requested=1) isn't forced to "requires_review",
    # while random/codon (requested>=2) still need >=2 and large N keeps a 90% floor.
    _floor = min(requested, max(2, int(0.9 * requested))) if requested else 2
    status = "success" if len(records) >= _floor else "requires_review"
    summary = (
        f"Generated {len(records)} {gene_slug} variants (strategy={args.strategy}, "
        f"target={requested}, protein={aa_len} aa, DNA={dna_len} bp)"
    )
    if len(records) < requested:
        summary += (
            f"; deduplication yielded fewer than the target {requested} because the "
            "sequence space is limited; increase num_mutations or choose another strategy"
        )
    if lib_warnings:
        summary += f"; {len(lib_warnings)} warning(s) (see design.json/warnings)"
    print(json.dumps({
        "status": status,
        "summary": summary,
        "output_files": {
            "variant_library_fasta": fasta_path,
            "library_design_json": design_path,
        },
        "metrics": {
            "variant_count": len(records),
            "requested_count": requested,
            "strategy": args.strategy,
            "dna_length_bp": dna_len,
            "avg_mutations_per_variant": diversity["avg_mutations_per_variant"],
        },
        "preview": [name for name, _dna, _v in records[:5]],
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
