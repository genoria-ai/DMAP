#!/usr/bin/env python3
"""OMEGA Golden Gate oligo-pool design (thin wrapper over vendored RomeroLab omega).

Runs the real OMEGA algorithm (BsaI Type-IIS Golden Gate, simulated-annealing
overhang optimization, NEB ligation-fidelity data) shipped under
``skills/omega-assembly/vendor/omega`` and normalizes its outputs for the agent.

Usage:
    python run_omega.py --input sequences.fasta --output-dir ./omega_output \
        [--nopt-steps 1000] [--nopt-runs 5] [--njunctions 50] [--njobs 1]

Output: compact JSON summary (<2KB) to stdout; full files written to --output-dir:
    oligo_order.csv, optimization_results.csv, pool_stats.csv,
    experiment_details.txt, oligo_design.json
Reported fidelity is omega's ``min_gene`` (min_gene_fidelity) — the OMEGA-relevant
metric (README: accounts for the complex assembly background).
"""

import argparse
import csv
import io
import json
import os
import subprocess
import sys

# Provenance of the vendored engine, recorded in every design output (vendor/NOTICE.md).
TOOL_PROVENANCE = {
    "name": "OMEGA",
    "version": "1.0.0",
    "source": "RomeroLab/omega v1.0.0 publication release (Zenodo DOI 10.5281/zenodo.17637683)",
    "local_modifications": "numpy-2 compatibility only; no algorithm, parameter or numeric change (vendor/NOTICE.md)",
}
PREDICTION_SCOPE = "in_silico_only"
PREDICTION_NOTE = ("Fidelity values are OMEGA-computed ligation-fidelity predictions (in silico only); "
                   "they are not experimental measurements.")

# vendored omega lives at ../vendor/omega relative to this script
_SKILL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VENDOR = os.path.join(_SKILL_DIR, "vendor", "omega")
OMEGA_PY = os.path.join(VENDOR, "code", "omega.py")
BASE_CONFIG = os.path.join(VENDOR, "configs", "genes_test.yml")
DEFAULT_PRIMERS = os.path.join(VENDOR, "data", "test_primers.csv")


def _err(msg, **extra):
    out = {"status": "error", "error": msg, "gene_count": 0, "pool_count": 0,
           "total_oligos": 0}
    out.update(extra)
    print(json.dumps(out, ensure_ascii=False))
    sys.exit(1)


def preprocess_fasta(filepath: str) -> str:
    """Fix FASTA files where '\\n' is a literal two-char sequence (single-line upload)."""
    with open(filepath, "r") as fh:
        raw = fh.read()
    lines = raw.strip().split("\n")
    if len(lines) == 1 and "\\n" in lines[0]:
        raw = lines[0].replace("\\n", "\n")
    return raw


def _read_csv(path):
    if not os.path.isfile(path):
        return []
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def _f(row, key, default=0.0):
    try:
        return float(row.get(key, default))
    except (TypeError, ValueError):
        return default


def main():
    p = argparse.ArgumentParser(description="OMEGA Golden Gate oligo-pool design")
    p.add_argument("--input", required=True, help="Input FASTA (gene variants / library)")
    p.add_argument("--output-dir", default="./omega_output")
    p.add_argument("--nopt-steps", type=int, default=1000, help="SA optimization steps (default 1000)")
    p.add_argument("--nopt-runs", type=int, default=5, help="Independent optimizations per subpool")
    p.add_argument("--njunctions", type=int, default=50, help="GG sites per subpool")
    p.add_argument("--njobs", type=int, default=0,
                   help="CPUs for parallel subpool optimization; 0 = auto (cores-2, capped 16)")
    p.add_argument("--enzyme", default="BsaI")
    p.add_argument("--ligation-data", default="T4_18h_37C")
    p.add_argument("--oligo-len", type=int, default=300)
    p.add_argument("--upstream-bbsite", default="AATG")
    p.add_argument("--downstream-bbsite", default="TTAG")
    p.add_argument("--recluster", choices=["auto", "on", "off"], default="auto",
                   help="homology re-cluster subpools: spread homologs + shrink to small diverse "
                        "subpools (paper mechanism); auto = on when the library spans several subpools")
    p.add_argument("--recluster-identity", type=float, default=0.9,
                   help="CD-HIT identity for re-clustering (default 0.9)")
    p.add_argument("--genes-per-subpool", type=int, default=5,
                   help="target genes per subpool when re-clustering (paper: ~5, ~25%% homology)")
    # legacy args (accepted for backward-compat, ignored by real omega)
    p.add_argument("--min-oligo-length", type=int, default=None)
    p.add_argument("--max-oligo-length", type=int, default=None)
    p.add_argument("--min-overlap", type=int, default=None)
    p.add_argument("--config", default=None)
    args = p.parse_args()

    if not os.path.isfile(OMEGA_PY):
        _err(f"vendored omega not found at {OMEGA_PY}")
    if not os.path.isfile(args.input):
        _err(f"Input file not found: {args.input}")

    # OMEGA parallelizes subpool optimization (pool x nopt_runs tasks via joblib);
    # use the box's cores by default (leave 2 for the system).
    njobs = args.njobs if args.njobs and args.njobs > 0 else max(1, (os.cpu_count() or 1) - 2)

    # Normalize the FASTA (handles single-line literal-\n uploads) into output-dir
    os.makedirs(args.output_dir, exist_ok=True)
    raw_fasta = preprocess_fasta(args.input)

    # P1.3: Scale pre-check. An extremely large library can exhaust the
    # sandbox time limit during optimization (evidence: a 200-sequence library
    # timed out after 900 s with exit 124). Count FASTA records before loading
    # heavy dependencies so the wrapper can fail fast with batching guidance.
    seq_count = sum(1 for line in raw_fasta.splitlines() if line.startswith(">"))
    try:
        max_library = int(os.getenv("OMEGA_MAX_LIBRARY_SIZE", "150") or 0)
    except ValueError:
        max_library = 150
    if max_library and seq_count > max_library:
        _err(
            f"Library too large for a single OMEGA run: {seq_count} sequences "
            f"> limit {max_library} (OMEGA_MAX_LIBRARY_SIZE). Split the library "
            "into smaller batches (e.g. by homology groups / subpools) and run "
            "OMEGA per batch, or reduce --nopt-steps/--nopt-runs and retry.",
            gene_count=seq_count,
            error_type="library_too_large",
            retryable=False,
        )

    try:
        from Bio import SeqIO
    except ImportError:
        _err("biopython not installed in sandbox")
    records = list(SeqIO.parse(io.StringIO(raw_fasta), "fasta"))
    if not records:
        _err("No sequences found in input FASTA")
    norm_fasta = os.path.join(args.output_dir, "omega_input.fasta")
    SeqIO.write(records, norm_fasta, "fasta")

    # Homology re-clustering (paper mechanism): spread homologous genes across subpools
    # AND shrink subpools to ~genes_per_subpool diverse genes (~25% mutual homology), which
    # is what raised OMEGA fidelity. Done in ONE omega run (reorder + reduced njunctions) so
    # omega still assigns a distinct primer pair per subpool.
    omega_input = norm_fasta
    recluster_stats = None
    do_recluster = args.recluster == "on" or (
        args.recluster == "auto" and len(records) > 2 * args.genes_per_subpool)
    if do_recluster:
        reordered = os.path.join(args.output_dir, "omega_input_reordered.fasta")
        stats_path = os.path.join(args.output_dir, "recluster_stats.json")
        rc_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "recluster_subpools.py")
        rc = subprocess.run(
            [sys.executable, rc_script, "--input", norm_fasta, "--output", reordered,
             "--identity", str(args.recluster_identity), "--threads", "0", "--stats", stats_path],
            capture_output=True, text=True)
        if rc.returncode == 0 and os.path.isfile(reordered):
            omega_input = reordered
            try:
                with open(stats_path) as f:
                    recluster_stats = json.load(f)
            except Exception:
                recluster_stats = {"status": "success"}
            # Shrink subpools to ~genes_per_subpool: derive njunctions from estimated nfrags
            # (mirrors omega estimate_nfrags: longest_gene / usable-coding-space-per-oligo).
            longest = max(len(str(r.seq)) for r in records)
            coding_space = max(60, args.oligo_len - 90)  # oligo_len - primers - enzyme overhead
            nfrags = max(2, -(-longest // coding_space))  # ceil division
            args.njunctions = max(8, args.genes_per_subpool * (nfrags - 1) + 4)  # +4 backbone margin
        # non-fatal: if reclustering fails, fall back to original order + njunctions

    # Invoke real omega (CLI, separate program) — config + explicit overrides
    cmd = [
        sys.executable, OMEGA_PY, "genes",
        "--config", BASE_CONFIG,
        "--input_seqs", omega_input,
        "--primers", DEFAULT_PRIMERS,
        "--output_dir", args.output_dir,
        "--enzyme", args.enzyme,
        "--ligation_data", args.ligation_data,
        "--njunctions", str(args.njunctions),
        "--nopt_steps", str(args.nopt_steps),
        "--nopt_runs", str(args.nopt_runs),
        "--njobs", str(njobs),
        "--oligo_len", str(args.oligo_len),
        "--upstream_bbsite", args.upstream_bbsite,
        "--downstream_bbsite", args.downstream_bbsite,
    ]
    # P1.3: Subprocess timeout protection. Return a clear structured error
    # before the sandbox's command limit kills the entire job with exit 124.
    # The 840 s default remains below SANDBOX_COMMAND_TIMEOUT_SECONDS (900 s).
    try:
        omega_timeout = int(os.getenv("OMEGA_SUBPROCESS_TIMEOUT_SECONDS", "840") or 0)
    except ValueError:
        omega_timeout = 840
    # start_new_session=True lets killpg reclaim the entire process group on
    # timeout, including joblib loky descendants (review MINOR-7).
    popen = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = popen.communicate(timeout=omega_timeout or None)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(popen.pid), 9)
        except (ProcessLookupError, PermissionError, OSError):
            popen.kill()
        popen.wait()
        _err(
            f"omega optimization timed out after {omega_timeout}s "
            f"(input: {len(records)} sequences). Reduce library size, "
            "--nopt-steps/--nopt-runs, or split into batches and retry.",
            gene_count=len(records),
            error_type="optimization_timeout",
            retryable=False,
        )
    proc = subprocess.CompletedProcess(cmd, popen.returncode, stdout, stderr)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-6:]
        _err("omega failed: " + " | ".join(tail), n_input_seqs=len(records))

    # Parse omega outputs
    pool_rows = _read_csv(os.path.join(args.output_dir, "pool_stats.csv"))
    opt_rows = _read_csv(os.path.join(args.output_dir, "optimization_results.csv"))
    oligo_rows = _read_csv(os.path.join(args.output_dir, "oligo_order.csv"))

    pools = [{
        "pool": r.get("pool"), "fidelity": _f(r, "fidelity"),
        "min_gene": _f(r, "min_gene"), "min_site": _f(r, "min_site"),
        "n_genes": int(_f(r, "n_genes")), "n_sites": int(_f(r, "n_sites")),
        "enzyme": r.get("enzyme"),
    } for r in pool_rows]

    genes = [{
        "gene_id": r.get("gene_id"), "pool_id": r.get("pool_id"),
        "min_gene_fidelity": _f(r, "min_gene_fidelity"),
        "gene_fidelity": _f(r, "gene_fidelity"),
        "fwd_primer": r.get("fwd_primer"), "rev_primer": r.get("rev_primer"),
    } for r in opt_rows]

    oligos = [{
        "name": r.get("name"), "sequence": r.get("sequence"),
        "length": len(r.get("sequence", "")),
        # oligo name format is "<gene>_<A/B/...>"
        "gene": (r.get("name") or "").rsplit("_", 1)[0],
    } for r in oligo_rows]

    # Library-level fidelity = worst gene across all pools (OMEGA-relevant)
    lib_min_gene = min([p["min_gene"] for p in pools], default=0.0)
    mean_pool_fid = round(sum(p["fidelity"] for p in pools) / len(pools), 4) if pools else 0.0
    lengths = [o["length"] for o in oligos]

    design = {
        "source": "omega",
        "assembly_method": "OMEGA",
        "tool": TOOL_PROVENANCE,
        "prediction_scope": PREDICTION_SCOPE,
        "prediction_note": PREDICTION_NOTE,
        "gene_count": len(genes) or len(records),
        "pool_count": len(pools),
        "total_oligos": len(oligos),
        "min_gene_fidelity": round(lib_min_gene, 4),
        "mean_pool_fidelity": mean_pool_fid,
        "omega_params": {
            "enzyme": args.enzyme, "ligation_data": args.ligation_data,
            "njunctions": args.njunctions, "nopt_steps": args.nopt_steps,
            "nopt_runs": args.nopt_runs, "oligo_len": args.oligo_len,
            "njobs": njobs,
            "recluster": args.recluster, "genes_per_subpool": args.genes_per_subpool if do_recluster else None,
            "upstream_bbsite": args.upstream_bbsite,
            "downstream_bbsite": args.downstream_bbsite,
        },
        "pools": pools,
        "genes": genes,
        "oligos": oligos,
        "recluster": recluster_stats,
        "files": {
            "oligo_order": "oligo_order.csv",
            "optimization_results": "optimization_results.csv",
            "pool_stats": "pool_stats.csv",
            "experiment_details": "experiment_details.txt",
        },
    }
    design_path = os.path.join(args.output_dir, "oligo_design.json")
    with open(design_path, "w") as f:
        json.dump(design, f, ensure_ascii=False, indent=2)

    summary = {
        "status": "success",
        "assembly_method": "OMEGA",
        "tool": TOOL_PROVENANCE,
        "prediction_scope": PREDICTION_SCOPE,
        "prediction_note": PREDICTION_NOTE,
        "summary": (f"OMEGA designed {len(oligos)} oligos for {design['gene_count']} gene(s) "
                    f"in {len(pools)} subpool(s); min_gene_fidelity={design['min_gene_fidelity']}"),
        "output_files": {
            "oligo_order_csv": os.path.join(args.output_dir, "oligo_order.csv"),
            "optimization_results_csv": os.path.join(args.output_dir, "optimization_results.csv"),
            "pool_stats_csv": os.path.join(args.output_dir, "pool_stats.csv"),
            "experiment_details_txt": os.path.join(args.output_dir, "experiment_details.txt"),
            "oligo_design_json": design_path,
        },
        "metrics": {
            "gene_count": design["gene_count"],
            "pool_count": len(pools),
            "total_oligos": len(oligos),
            "min_gene_fidelity": design["min_gene_fidelity"],
            "mean_pool_fidelity": mean_pool_fid,
            "min_length": min(lengths) if lengths else 0,
            "max_length": max(lengths) if lengths else 0,
            "avg_length": round(sum(lengths) / len(lengths), 1) if lengths else 0,
            "reclustered": bool(recluster_stats),
            "n_clusters": (recluster_stats or {}).get("n_clusters"),
        },
        "error": None,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
