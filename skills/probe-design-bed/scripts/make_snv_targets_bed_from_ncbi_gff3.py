#!/usr/bin/env python3
"""
Generate BED files for NGS probe design from NCBI GFF3 annotation.

This script extracts exon coordinates for specified genes, applies padding,
and merges overlapping regions to create optimized probe targets.
"""

import argparse
import re
from difflib import get_close_matches


# -------------------------
# Basic parsers / utilities
# -------------------------

def parse_attr_gff3(attr: str) -> dict:
    """Parse GFF3 attribute string into a dictionary."""
    d = {}
    for item in attr.strip().split(";"):
        if not item:
            continue
        if "=" in item:
            k, v = item.split("=", 1)
            d[k] = v
    return d


def normalize_gene_name(s: str) -> str:
    """
    Robust normalization for matching:
    - uppercase
    - remove non-alphanumeric chars (e.g., '-', '.', '_', spaces)
    """
    s = s.strip().upper()
    s = re.sub(r"[^A-Z0-9]+", "", s)
    return s


def load_gene_list(path: str):
    """Load gene list from file (one gene symbol per line)."""
    genes = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            g = line.strip()
            if g:
                genes.append(g)
    return genes


def write_tsv(path, header_cols, rows):
    """Write tab-separated values file."""
    with open(path, "w", encoding="utf-8") as w:
        w.write("\t".join(header_cols) + "\n")
        for r in rows:
            w.write("\t".join(map(str, r)) + "\n")


# -------------------------
# Alias mapping
# -------------------------

def load_alias_map(alias_path: str):
    """
    Load alias mapping from TSV file.

    Format: alias<TAB>official
    - ignore blank lines and lines starting with '#'
    - store mapping with normalized alias key
    """
    alias_map = {}
    with open(alias_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            alias, official = parts[0].strip(), parts[1].strip()
            if not alias or not official:
                continue
            k = normalize_gene_name(alias)
            if k not in alias_map:
                alias_map[k] = official
    return alias_map


def apply_aliases(original_genes, alias_map):
    """
    Apply alias mapping to gene list.

    Returns:
      canonical_genes: list of canonical genes (same length as original_genes)
      canonical_map: dict[input_gene] -> canonical_gene
      report_rows: list of (input_gene, canonical_gene, status)
    """
    canonical_genes = []
    canonical_map = {}
    report_rows = []
    for g in original_genes:
        key = normalize_gene_name(g)
        if key in alias_map:
            canon = alias_map[key]
            canonical_genes.append(canon)
            canonical_map[g] = canon
            report_rows.append((g, canon, "ALIAS_MAP"))
        else:
            canonical_genes.append(g)
            canonical_map[g] = g
            report_rows.append((g, g, "NO_MAP"))
    return canonical_genes, canonical_map, report_rows


def build_canonical_groups(original_genes, canonical_map):
    """
    Group original inputs by canonical gene.

    Returns:
      canonical_to_inputs: dict[canonical] -> list[input genes]
    """
    canonical_to_inputs = {}
    seen_pair = set()
    for g in original_genes:
        canon = canonical_map.get(g, g)
        canonical_to_inputs.setdefault(canon, [])
        key = (canon, g)
        if key not in seen_pair:
            canonical_to_inputs[canon].append(g)
            seen_pair.add(key)
    return canonical_to_inputs


def write_canonical_merge_report(path, canonical_to_inputs):
    """Write canonical merge report."""
    rows = []
    for canon in sorted(canonical_to_inputs.keys()):
        inputs = canonical_to_inputs[canon]
        rows.append((canon, "|".join(inputs), str(len(inputs))))
    write_tsv(path, ["canonical_gene", "input_genes", "n_inputs"], rows)


# -------------------------
# Build maps from NCBI GFF3
# -------------------------

def build_maps(gff_path: str):
    """
    Build gene and transcript ID mappings from GFF3.

    Returns:
      gene_id -> gene_name (symbol)
      rna_id  -> gene_id
    """
    gene_id_to_name = {}
    rna_id_to_gene_id = {}

    with open(gff_path, "r", encoding="utf-8") as f:
        for line in f:
            if not line or line.startswith("#"):
                continue
            fields = line.rstrip("\n").split("\t")
            if len(fields) < 9:
                continue

            ftype = fields[2]
            attrs = parse_attr_gff3(fields[8])

            if ftype == "gene":
                gid = attrs.get("ID")
                gname = attrs.get("Name")  # NCBI symbol usually here
                if gid and gname:
                    gene_id_to_name[gid] = gname

            if ftype in ("mRNA", "transcript", "ncRNA", "rRNA", "tRNA", "lnc_RNA", "snRNA", "snoRNA"):
                rid = attrs.get("ID")
                parent = attrs.get("Parent")  # gene ID
                if rid and parent:
                    rna_id_to_gene_id[rid] = parent

    return gene_id_to_name, rna_id_to_gene_id


# -------------------------
# Exon extraction
# -------------------------

def extract_exons_as_bed6(gff_path: str, want_genes: set, debug_gene: str = None, debug_limit: int = 20):
    """
    Extract exon coordinates for specified genes.

    Returns:
      exons_bed6: list of (chrom, start0, end1, gene, score, strand)
      gene_hit_counts: dict[gene] -> number of exon records extracted
      gene_id_to_name: dict for suggestion building
    """
    gene_id_to_name, rna_id_to_gene_id = build_maps(gff_path)

    out = []
    debug_enabled = bool(debug_gene)
    debug_count = 0

    gene_hit_counts = {g: 0 for g in want_genes}

    with open(gff_path, "r", encoding="utf-8") as f:
        for line in f:
            if not line or line.startswith("#"):
                continue
            fields = line.rstrip("\n").split("\t")
            if len(fields) < 9:
                continue

            chrom, _, ftype, start, end, _, strand, _, attr = fields
            if ftype != "exon":
                continue

            attrs = parse_attr_gff3(attr)
            parent_rna = attrs.get("Parent")
            if not parent_rna:
                continue

            gene_id = rna_id_to_gene_id.get(parent_rna)
            if not gene_id:
                if debug_enabled and debug_count < debug_limit:
                    print(f"[DEBUG] exon {chrom}:{start}-{end} strand={strand} "
                          f"Parent(rna)={parent_rna} -> gene_id=NONE (rna_id not found)")
                    debug_count += 1
                continue

            gene_name = gene_id_to_name.get(gene_id)
            if not gene_name:
                if debug_enabled and debug_count < debug_limit:
                    print(f"[DEBUG] exon {chrom}:{start}-{end} strand={strand} "
                          f"Parent(rna)={parent_rna} -> gene_id={gene_id} -> gene_name=NONE (gene_id not found)")
                    debug_count += 1
                continue

            if debug_enabled and gene_name == debug_gene and debug_count < debug_limit:
                exon_id = attrs.get("ID", "NA")
                print(
                    f"[DEBUG] exon_id={exon_id}  {chrom}:{start}-{end} strand={strand} | "
                    f"Parent(rna)={parent_rna} -> gene_id={gene_id} -> gene_name={gene_name}"
                )
                debug_count += 1

            if gene_name not in want_genes:
                continue

            gene_hit_counts[gene_name] += 1

            # GFF3 is 1-based; BED start is 0-based
            s0 = int(start) - 1
            e1 = int(end)
            out.append((chrom, s0, e1, gene_name, 0, strand))

    out.sort(key=lambda x: (x[0], x[3], x[1], x[2], x[5]))
    return out, gene_hit_counts, gene_id_to_name


# -------------------------
# Padding + merge
# -------------------------

def apply_padding(records, pad: int):
    """Apply padding to both sides of each exon."""
    if pad <= 0:
        return records
    out = []
    for chrom, s0, e1, gene, score, strand in records:
        s = max(0, s0 - pad)
        e = e1 + pad
        out.append((chrom, s, e, gene, score, strand))
    return out


def merge_within_gene(records, gap: int):
    """
    Merge overlapping or nearby intervals within each (chrom, gene, strand).

    Assumes records sorted by (chrom, gene, start).
    """
    merged = []
    cur_key = None
    cur_s = cur_e = None

    def flush():
        nonlocal cur_key, cur_s, cur_e
        if cur_key is not None:
            chrom, gene, strand = cur_key
            merged.append((chrom, cur_s, cur_e, gene, 0, strand))
        cur_key = None
        cur_s = cur_e = None

    for chrom, s, e, gene, score, strand in records:
        key = (chrom, gene, strand)
        if cur_key is None:
            cur_key = key
            cur_s, cur_e = s, e
            continue

        if key != cur_key:
            flush()
            cur_key = key
            cur_s, cur_e = s, e
            continue

        if s <= cur_e + gap:
            cur_e = max(cur_e, e)
        else:
            flush()
            cur_key = key
            cur_s, cur_e = s, e

    flush()
    return merged


def write_bed(path, records):
    """Write BED6 format file."""
    with open(path, "w", encoding="utf-8") as w:
        for r in records:
            w.write("\t".join(map(str, r)) + "\n")


# -------------------------
# Missing gene suggestions
# -------------------------

def build_gene_name_index(gene_id_to_name: dict):
    """Build searchable index from all gene names in GFF3."""
    names = sorted(set(gene_id_to_name.values()))
    upper_to_names = {}
    norm_to_names = {}
    for n in names:
        u = n.upper()
        upper_to_names.setdefault(u, set()).add(n)
        norm = normalize_gene_name(n)
        norm_to_names.setdefault(norm, set()).add(n)

    all_names = names
    all_names_upper = [n.upper() for n in all_names]
    exact_upper_set = set(all_names_upper)
    return exact_upper_set, upper_to_names, norm_to_names, all_names, all_names_upper


def suggest_gene_name(query: str,
                      exact_upper_set: set,
                      upper_to_names: dict,
                      norm_to_names: dict,
                      all_names: list,
                      all_names_upper: list,
                      fuzzy_topn: int = 5,
                      fuzzy_cutoff: float = 0.85):
    """Suggest correct gene names for misspelled or incorrect queries."""
    q_upper = query.upper()
    if q_upper in exact_upper_set:
        return "EXACT_CASE_INSENSITIVE", sorted(list(upper_to_names.get(q_upper, {query})))

    q_norm = normalize_gene_name(query)
    if q_norm in norm_to_names:
        return "EXACT_NORMALIZED", sorted(list(norm_to_names[q_norm]))

    matches_upper = get_close_matches(q_upper, all_names_upper, n=fuzzy_topn, cutoff=fuzzy_cutoff)
    if matches_upper:
        suggestions = []
        upper_set = set(matches_upper)
        for orig, up in zip(all_names, all_names_upper):
            if up in upper_set:
                suggestions.append(orig)
        ordered = []
        for up in matches_upper:
            for orig in suggestions:
                if orig.upper() == up and orig not in ordered:
                    ordered.append(orig)
        return "FUZZY", ordered[:fuzzy_topn]

    return "NONE", []


def write_missing_suggestions_report(path, rows):
    """
    Write missing gene suggestions report.

    Args:
        rows: list of dict with keys: input_gene, canonical_gene, status, suggestions
    """
    out_rows = []
    for r in rows:
        out_rows.append((
            r["input_gene"],
            r["canonical_gene"],
            r["status"],
            "|".join(r["suggestions"])
        ))
    write_tsv(path, ["input_gene", "canonical_gene", "status", "suggestions"], out_rows)


def write_fixed_gene_file(path, original_genes, suggestions_map, canonical_map, dedup_lines=False):
    """
    Write corrected gene file.

    genes.fixed.txt:
      - apply alias mapping (canonical_map)
      - if missing and has SAFE exact suggestion (unique), replace
      - else keep canonical
    """
    fixed = []
    for g in original_genes:
        canon = canonical_map.get(g, g)
        rec = suggestions_map.get(g)
        if rec and rec["status"] in ("EXACT_CASE_INSENSITIVE", "EXACT_NORMALIZED") and len(rec["suggestions"]) == 1:
            fixed.append(rec["suggestions"][0])
        else:
            fixed.append(canon)

    if dedup_lines:
        seen = set()
        deduped = []
        for x in fixed:
            if x not in seen:
                deduped.append(x)
                seen.add(x)
        fixed = deduped

    with open(path, "w", encoding="utf-8") as w:
        for g in fixed:
            w.write(g + "\n")


# -------------------------
# Main
# -------------------------

def main():
    ap = argparse.ArgumentParser(
        description="Generate BED files for NGS probe design from NCBI GFF3 annotation."
    )

    ap.add_argument("--gff", required=True, help="NCBI genomic.gff (GFF3)")
    ap.add_argument("--genes", required=True, help="genes.txt (one gene symbol per line)")
    ap.add_argument("--padding", type=int, default=50,
                    help="padding bp on both sides of each exon (default: 50)")
    ap.add_argument("--merge-gap", type=int, default=0,
                    help="merge gap bp within gene (default: 0)")
    ap.add_argument("--raw-out", default="targets.raw.bed",
                    help="output BED file with padding (before merge)")
    ap.add_argument("--final-out", default="targets.final.bed",
                    help="output BED file after merge")

    # Debug options
    ap.add_argument("--debug-gene", default=None,
                    help="Print mapping chain for exons of this gene (e.g. EGFR)")
    ap.add_argument("--debug-limit", type=int, default=20,
                    help="Max debug lines to print (default: 20)")
    ap.add_argument("--debug-missing", action="store_true",
                    help="Report genes in genes.txt that have no exon extracted")

    # Auto suggestion for missing genes
    ap.add_argument("--auto-suggest-missing", action="store_true",
                    help="Generate candidate suggestions for missing genes")
    ap.add_argument("--suggest-report", default="missing_gene_suggestions.tsv")
    ap.add_argument("--suggest-topn", type=int, default=5)
    ap.add_argument("--suggest-cutoff", type=float, default=0.85)
    ap.add_argument("--write-fixed-genes", default=None,
                    help="Write genes.fixed.txt (alias + SAFE fixes)")
    ap.add_argument("--fixed-genes-dedup", action="store_true",
                    help="Deduplicate lines in genes.fixed.txt")

    # Alias support
    ap.add_argument("--alias-file", default=None,
                    help="TSV: alias<TAB>official. Normalize genes.txt before extraction")
    ap.add_argument("--alias-report", default="alias_applied.tsv")

    # Canonical dedup + merge report
    ap.add_argument("--no-dedup-canonical", action="store_true",
                    help="Disable canonical deduplication before extraction (not recommended)")
    ap.add_argument("--merge-report", default="canonical_merge_report.tsv")

    args = ap.parse_args()

    original_genes = load_gene_list(args.genes)

    # Apply alias mapping if provided
    canonical_map = {g: g for g in original_genes}
    if args.alias_file:
        alias_map = load_alias_map(args.alias_file)
        canonical_genes, canonical_map, alias_report_rows = apply_aliases(original_genes, alias_map)
        write_tsv(args.alias_report, ["input_gene", "canonical_gene", "status"], alias_report_rows)
        print(f"[ALIAS] wrote: {args.alias_report}")
    else:
        canonical_genes = list(original_genes)

    # Build canonical groups and write merge report
    canonical_to_inputs = build_canonical_groups(original_genes, canonical_map)
    write_canonical_merge_report(args.merge_report, canonical_to_inputs)
    print(f"[DEDUP] wrote merge report: {args.merge_report}")

    # Decide extraction gene set
    dedup_enabled = (not args.no_dedup_canonical)
    if dedup_enabled:
        want_set = set(canonical_to_inputs.keys())
    else:
        want_set = set(canonical_genes)

    # Extract exons
    exons, gene_hit_counts, gene_id_to_name = extract_exons_as_bed6(
        args.gff,
        want_set,
        debug_gene=args.debug_gene,
        debug_limit=args.debug_limit
    )

    # Check for missing genes
    missing_inputs = []
    for inp in original_genes:
        canon = canonical_map.get(inp, inp)
        if gene_hit_counts.get(canon, 0) == 0:
            missing_inputs.append((inp, canon))

    if args.debug_missing:
        if not missing_inputs:
            print("[DEBUG-MISSING] All genes were found (after alias normalization).")
        else:
            print(f"[DEBUG-MISSING] {len(missing_inputs)} input gene(s) still missing:")
            for inp, canon in missing_inputs[:50]:
                tag = "" if inp == canon else " (alias->canonical)"
                print(f"  - {inp} -> {canon}{tag}")

    # Auto suggest missing genes
    suggestions_map = {}
    if args.auto_suggest_missing:
        exact_upper_set, upper_to_names, norm_to_names, all_names, all_names_upper = build_gene_name_index(
            gene_id_to_name
        )

        rows = []
        for inp, canon in missing_inputs:
            status, suggestions = suggest_gene_name(
                canon,
                exact_upper_set,
                upper_to_names,
                norm_to_names,
                all_names,
                all_names_upper,
                fuzzy_topn=args.suggest_topn,
                fuzzy_cutoff=args.suggest_cutoff
            )
            rec = {"input_gene": inp, "canonical_gene": canon, "status": status, "suggestions": suggestions}
            rows.append(rec)
            suggestions_map[inp] = rec

        write_missing_suggestions_report(args.suggest_report, rows)
        print(f"[AUTO-SUGGEST] wrote: {args.suggest_report}")

        if args.write_fixed_genes:
            write_fixed_gene_file(
                args.write_fixed_genes,
                original_genes,
                suggestions_map,
                canonical_map,
                dedup_lines=args.fixed_genes_dedup
            )
            print(f"[AUTO-SUGGEST] wrote genes file: {args.write_fixed_genes}")

    # Write BED files
    raw = apply_padding(exons, args.padding)
    write_bed(args.raw_out, raw)

    raw.sort(key=lambda x: (x[0], x[3], x[1], x[2], x[5]))
    final = merge_within_gene(raw, gap=args.merge_gap)
    write_bed(args.final_out, final)

    print(f"[OK] wrote {args.raw_out} and {args.final_out}")


if __name__ == "__main__":
    main()
