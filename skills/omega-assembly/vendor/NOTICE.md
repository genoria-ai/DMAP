# Vendored: OMEGA (RomeroLab)

Source: https://github.com/RomeroLab/omega  (tag `v1.0.0`)
Paper: Freschlin et al., bioRxiv (2025) — OMEGA: oligo-based multiplexed efficient Golden Gate assembly.
License: GNU GPL-3.0 (see `LICENSE`). Vendored here for the AIO_DNA DNA-assembly agent (academic use).

## Why vendored
The `skills/omega-assembly` skill shells out to this program **as a separate CLI tool**
inside the sandbox (mounted read-only via `SANDBOX_SKILLS_HOST`). Our skill code does not
import omega as a library. Entry point:

    python vendor/omega/code/omega.py genes --config <cfg.yml> --input_seqs <genes.fasta> \
        --primers vendor/omega/data/test_primers.csv --nopt_steps 1000 --nopt_runs 5

Outputs: `oligo_order.csv`, `optimization_results.csv`, `pool_stats.csv`, `experiment_details.txt`.
Fidelity we report to expert review = `min_gene` (min_gene_fidelity), the OMEGA-relevant metric.

## Local modifications (only change vs upstream v1.0.0)
numpy-2 compatibility. Upstream was written for numpy 1.26 and uses the `X or DEFAULT`
"empty-is-falsy" idiom, which raises `ValueError: truth value of an empty array is ambiguous`
on numpy >= 2. Replaced 7 occurrences with the behavior-equivalent, numpy-2-safe form
`X if (X is not None and len(X)) else DEFAULT` (None/empty -> default, non-empty -> X;
numerically identical for all configs). Locations:
  - code/omega.py:88
  - code/junctions.py:72,73
  - code/library_classes.py:101,268,463,696

No algorithm, parameter, or numeric behavior was changed. Verified against the official
`test_install.yml` and `genes_test.yml` in the bio-agent sandbox: 100 seqs -> 7 pools,
`min_gene_fidelity` 0.936-0.961 (paper magnitude).
