---
name: omega-assembly
description: "OMEGA Golden Gate assembly design for multi-gene or library constructs. Use when the confirmed request and reviewed method evidence call for Golden Gate oligo-pool design. Provides the run_omega.py CLI."
---

# OMEGA Assembly Skill

Design oligos for multi-gene Golden Gate assembly using the OMEGA algorithm (Optimal Multi-Gene Assembly).

## When to Use

- Multiple genes to assemble (> 1 gene)
- Single gene > 1500 bp (combined with PCA)
- The confirmed sequence set, requested method, and reviewed capability evidence
  support the OMEGA/Golden Gate route.
- Third step in gene assembly workflow (assembly design)

## Background

Runs the real **OMEGA** algorithm (RomeroLab, Freschlin et al. 2025), vendored under
`skills/omega-assembly/vendor/omega` and invoked as a CLI tool in the sandbox.
OMEGA designs oligo pools for **BsaI Type-IIS Golden Gate** assembly: it splits each
gene into ~300 bp fragments joined by designed 4-base overhangs, and uses simulated
annealing over **NEB ligation-fidelity data** (Potapov 2018 / Pryor 2022) to pick
maximally-orthogonal Golden Gate sites. Reported fidelity is `min_gene_fidelity`
(the OMEGA-relevant metric). Default enzyme BsaI, ligation data `T4_18h_37C`.

## Script Usage

```bash
python /home/user/skills/omega-assembly/scripts/run_omega.py \
  --input /path/to/gene_variants.fasta \
  --output-dir /path/to/output/ \
  --nopt-steps 1000 \
  --nopt-runs 5 \
  --njunctions 50
```

### Arguments

| Argument            | Required | Default          | Description                                        |
| ------------------- | -------- | ---------------- | -------------------------------------------------- |
| `--input`           | Yes      | -                | Input FASTA (gene variants / library, multi-record) |
| `--output-dir`      | No       | `./omega_output` | Output directory for results                        |
| `--nopt-steps`      | No       | `1000`           | Simulated-annealing steps (higher = better fidelity)|
| `--nopt-runs`       | No       | `5`              | Independent optimizations per subpool               |
| `--njunctions`      | No       | `50`             | Max Golden Gate sites per subpool                   |
| `--njobs`           | No       | `1`              | CPUs for parallel subpool optimization              |
| `--enzyme`          | No       | `BsaI`           | Type-IIS enzyme (BsaI/BsmBI/Esp3I/BbsI/SapI)        |
| `--ligation-data`   | No       | `T4_18h_37C`     | NEB ligation-fidelity condition                     |

> Legacy args `--min-oligo-length` / `--max-oligo-length` / `--min-overlap` / `--config`
> are accepted but ignored (kept for backward compatibility; real OMEGA uses fixed-length
> Golden Gate fragments, not overlapping oligos).

### Homology re-clustering (subpool optimization)

`--recluster {auto,on,off}` (default `auto`, on when the library spans several subpools).
This is the paper's fidelity-optimization step: CD-HIT clusters the genes by homology, then
the input is reordered and `njunctions` reduced so each subpool holds ~`--genes-per-subpool`
(default 5) **diverse** genes (homologous genes are spread to *different* subpools). Small,
low-homology subpools give OMEGA more orthogonal Golden Gate overhangs → higher fidelity.
`--recluster-identity` (default 0.9) sets the CD-HIT threshold; `cd-hit-est` runs with all cores.

Effect (48-gene, 6×8 near-identical set): off = 2 pools of 24 (8/8 homologs together,
min_gene 0.972) → on = 8 pools of 6 (1/8 homologs together, min_gene 0.997).

### Output Format (JSON stdout — compact summary)

Stdout contains a compact summary (<2KB). Full oligo data is written to `--output-dir`:

```json
{
  "status": "success",
  "assembly_method": "OMEGA",
  "summary": "Designed 45 oligos for 3 gene(s) in 2 pool(s)",
  "output_files": {
    "oligo_order_csv": "/path/to/output/oligo_order.csv",
    "pool_stats_csv": "/path/to/output/pool_stats.csv",
    "oligo_design_json": "/path/to/output/oligo_design.json"
  },
  "metrics": {
    "gene_count": 3,
    "pool_count": 2,
    "total_oligos": 45,
    "min_gene_fidelity": 0.94,
    "mean_pool_fidelity": 0.67,
    "min_length": 300,
    "max_length": 300,
    "avg_length": 300.0
  },
  "error": null
}
```

Full oligo list (with sequences) is in `oligo_design.json` and `oligo_order.csv` in the output directory. `oligo_design.json` explicitly records `assembly_method=OMEGA`; downstream ordering must consume that declaration and must never relabel a missing method as PCA. `optimization_results.csv` (per-gene oligos+primers+fidelity), `pool_stats.csv` (per-subpool fidelity), and `experiment_details.txt` (assembly conditions) are also written.

## Validation (Post-Execution)

After running `run_omega.py`, execute the validation script:

```bash
python /home/user/skills/omega-assembly/scripts/validate_assembly.py \
  --input /path/to/output/oligo_design.json \
  --min-fidelity 0.70
```

**Validation checks** (6 items): assembly_fidelity (omega's calibrated `min_gene_fidelity`),
per_gene_fidelity_floor, golden_gate_sites_present, all_genes_assigned, subpool_sizes,
oligo_count_reasonable. A `too low` fidelity (<0.70) signals subpools should be
re-clustered (separate homologous genes) — see `dbtl_iteration_policy`.

**Flow:**

1. Design → validate → all pass → proceed to `request_expert_review` with design + validation
2. Design → validate → warn/fail/error → adjust real OMEGA controls such as `--nopt-steps`, `--nopt-runs`, `--njunctions`, `--recluster`, or `--genes-per-subpool`, then retry while `dbtl_iteration_policy.remaining_iterations > 0`. Do not tune legacy oligo-length/overlap flags; they are accepted only for compatibility and are ignored.
3. Request expert review after pass, iteration budget exhaustion, or a multi-round plateau/tradeoff where accepting the current assembly design is a user decision. Do not silently continue to order generation when junction/Tm/fidelity tradeoffs remain.

## Expert Review

After OMEGA design + validation passes, call `request_expert_review` to let the expert confirm. If validation is warn/fail and iteration budget remains, iterate first instead of asking for review:

`validate_assembly.py` emits a complete `next_review` object when no hard
validation check failed. Pass it to `request_expert_review` unchanged. The
visible copy, exact actions, revision input, and contract binding are owned by
`contracts/review_interactions.v1.json`; never infer them from the shared
`assembly_review` type.

## Dependencies

- Real OMEGA is vendored at `skills/omega-assembly/vendor/omega` and run as a CLI tool
  in the sandbox (not imported). Sandbox provides its deps: `biopython`, `numpy`,
  `pandas`, `jsonargparse`, `more-itertools`, `joblib`, `regex`, `tqdm`.
- NEB ligation-fidelity matrices ship under `vendor/omega/data/ligation_data/`.

## Notes

- For single short genes (< 1500 bp), consider using `primerize-pca` skill instead
- Output files are written to `--output-dir`, JSON summary goes to stdout
- Reported `fidelity` in expert review is omega's `min_gene_fidelity` (calibrated on NEB data)
- Higher `--nopt-steps` (e.g. 3000) improves fidelity at the cost of runtime

## Contextual Safety Boundary

- Only `state.biosafety` with `assessment_method=contextual_llm` may gate this
  skill. A risk label without that method is not authoritative.
- Continue on `allow`. Pause only for an authoritative pending `clarify` or
  `require_review`, and stop execution-type work only for an authoritative
  `block` decision.
- Never derive or escalate risk from biological terms, identifiers, sequence
  fragments, source categories, files, Todo descriptions, commands, or tool
  arguments. Do not perform a secondary tool-input safety scan.
- GFP/EGFP, university teaching, academic-paper reproduction, and routine OMEGA
  assembly design normally proceed unless the complete context establishes a
  concrete target-operation-purpose chain that materially increases practical
  capability to cause biological harm to humans.
- `contextual_model_unavailable` is nonblocking operational telemetry; it must
  not create a safety verdict or confirmation request.
- Continue enforcing ordinary non-safety controls. For the full contract, read
  `read_skill_file("biosafety", "SKILL.md")` or
  `agent_worker/biosafety_policy.md`.
