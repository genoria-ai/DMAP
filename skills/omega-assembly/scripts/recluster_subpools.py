#!/usr/bin/env python3
"""Homology-based subpool re-clustering for OMEGA.

OMEGA assigns genes to subpools by INPUT ORDER (chunked_even). Homologous genes
sharing a subpool produce near-identical Golden Gate junctions -> overhang
crosstalk -> lower assembly fidelity. This script CD-HIT-clusters the genes by
homology and reorders the FASTA (round-robin across clusters) so members of the
same homology cluster are spread across DIFFERENT subpools, which raises fidelity
(the paper's <70% -> >93% mechanism).

Does NOT deduplicate — every input gene is kept, only reordered.

Usage:
    python recluster_subpools.py --input genes.fasta --output reordered.fasta \
        [--identity 0.8] [--threads 0] [--stats stats.json]
"""

import argparse
import io
import json
import os
import subprocess
import sys

# cd-hit-est valid word size (-n) per identity (-c) band; cd-hit-est errors on a bad pair.
def _word_size(c: float) -> int:
    if c >= 0.95:
        return 10
    if c >= 0.90:
        return 8
    if c >= 0.88:
        return 7
    if c >= 0.85:
        return 6
    if c >= 0.80:
        return 5
    return 4


def _preprocess_fasta(path: str) -> str:
    with open(path) as fh:
        raw = fh.read()
    lines = raw.strip().split("\n")
    if len(lines) == 1 and "\\n" in lines[0]:
        raw = lines[0].replace("\\n", "\n")
    return raw


def _parse_clstr(clstr_path: str) -> list:
    """Parse a cd-hit .clstr file into a list of clusters (each a list of seq ids)."""
    clusters, cur = [], None
    with open(clstr_path) as f:
        for line in f:
            if line.startswith(">Cluster"):
                cur = []
                clusters.append(cur)
            elif ">" in line:
                # e.g. "0\t540nt, >seq_A... *"
                try:
                    sid = line.split(">", 1)[1].split("...", 1)[0].strip()
                    if cur is not None:
                        cur.append(sid)
                except IndexError:
                    pass
    return [c for c in clusters if c]


def _round_robin(clusters: list) -> list:
    """Interleave clusters (largest first) so same-cluster members are spread apart."""
    pools = [list(c) for c in sorted(clusters, key=len, reverse=True)]
    order = []
    while any(pools):
        for p in pools:
            if p:
                order.append(p.pop(0))
    return order


def main():
    p = argparse.ArgumentParser(description="Homology-based subpool re-clustering (CD-HIT)")
    p.add_argument("--input", required=True)
    p.add_argument("--output", required=True, help="Reordered FASTA path")
    p.add_argument("--identity", type=float, default=0.8, help="CD-HIT identity threshold (default 0.8)")
    p.add_argument("--threads", type=int, default=0, help="cd-hit-est threads; 0 = all cores")
    p.add_argument("--stats", default="", help="optional path to write cluster stats JSON")
    args = p.parse_args()

    try:
        from Bio import SeqIO
    except ImportError:
        print(json.dumps({"status": "error", "error": "biopython not installed"}))
        sys.exit(1)

    records = list(SeqIO.parse(io.StringIO(_preprocess_fasta(args.input)), "fasta"))
    if not records:
        print(json.dumps({"status": "error", "error": "no sequences in input"}))
        sys.exit(1)
    by_id = {r.id: r for r in records}

    outdir = os.path.dirname(os.path.abspath(args.output)) or "."
    os.makedirs(outdir, exist_ok=True)
    norm_in = os.path.join(outdir, "_recluster_in.fasta")
    SeqIO.write(records, norm_in, "fasta")

    prefix = os.path.join(outdir, "_cdhit")
    cmd = ["cd-hit-est", "-i", norm_in, "-o", prefix,
           "-c", str(args.identity), "-n", str(_word_size(args.identity)),
           "-T", str(args.threads), "-M", "0", "-d", "0"]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-4:]
        print(json.dumps({"status": "error", "error": "cd-hit-est failed: " + " | ".join(tail)}))
        sys.exit(1)

    clusters = _parse_clstr(prefix + ".clstr")
    # keep only ids we actually have; append any missing (safety) at the end
    ordered_ids = [i for i in _round_robin(clusters) if i in by_id]
    for r in records:
        if r.id not in ordered_ids:
            ordered_ids.append(r.id)

    SeqIO.write([by_id[i] for i in ordered_ids], args.output, "fasta")

    sizes = sorted((len(c) for c in clusters), reverse=True)
    stats = {
        "status": "success",
        "n_genes": len(records),
        "n_clusters": len(clusters),
        "largest_cluster": sizes[0] if sizes else 0,
        "singletons": sum(1 for s in sizes if s == 1),
        "homologous_genes": sum(s for s in sizes if s > 1),
        "identity": args.identity,
        "output": args.output,
        "error": None,
    }
    if args.stats:
        with open(args.stats, "w") as f:
            json.dump(stats, f, ensure_ascii=False, indent=2)
    print(json.dumps(stats, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
