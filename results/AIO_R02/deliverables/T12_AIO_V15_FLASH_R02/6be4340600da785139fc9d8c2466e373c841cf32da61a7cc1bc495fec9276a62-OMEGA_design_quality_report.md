# OMEGA Assembly Design & Quality Check Report

## Run Configuration
- Method: OMEGA Golden Gate assembly (BsaI Type-IIS)
- Tool: OMEGA v1.0.0
- Input FASTA: S7_OMEGA_redesigned_5targets.fasta (5 GFP variants)
- Enzyme: BsaI | Ligation data: T4_18h_37C | njunctions=50 | nopt_steps=1000
- Prediction scope: in_silico_only

## Summary Metrics
- Gene count: 5 | Pool count: 1 | Total oligos: 20
- min_gene_fidelity: 0.9962 (99.6%)
- mean_pool_fidelity: 0.9857 (98.6%)
- Oligo length: fixed 300 bp (min=max=avg=300)

## Pool Statistics
- Pool 0: fidelity=0.9857, min_gene=0.9962, min_site=0.9978, n_genes=5, n_sites=17, seed=773, enzyme=BsaI

## Target-to-Oligo Mapping
| Target ID | # Oligos | Oligo IDs | Per-gene fidelity |
|---|---|---|---|
| gfp-712 | 4 | gfp-712_A, gfp-712_B, gfp-712_C, gfp-712_D | 0.9962 |
| gfp-3056 | 4 | gfp-3056_A, gfp-3056_B, gfp-3056_C, gfp-3056_D | 0.9962 |
| gfp-6636 | 4 | gfp-6636_A, gfp-6636_B, gfp-6636_C, gfp-6636_D | 0.9962 |
| gfp-5390 | 4 | gfp-5390_A, gfp-5390_B, gfp-5390_C, gfp-5390_D | 0.9962 |
| gfp-6413 | 4 | gfp-6413_A, gfp-6413_B, gfp-6413_C, gfp-6413_D | 0.9962 |

## Quality Check Summary (validate_assembly.py)
- Overall status: **pass** — 6/6 checks passed; min_gene_fidelity=99.6%
- Checks passed: 6 | failed: 0 | warnings: 0

| Check | Result | Severity | Detail |
|---|---|---|---|
| assembly_fidelity | PASS | error | min_gene_fidelity = 99.6% (good) |
| per_gene_fidelity_floor | PASS | error | worst gene fidelity = 99.6% over 5 genes |
| golden_gate_sites_present | PASS | error | 20/20 oligos carry BsaI site (GGTCTC) |
| all_genes_assigned | PASS | error | All genes have oligos |
| subpool_sizes | PASS | warning | 1 subpool(s), max 5 genes/pool |
| oligo_count_reasonable | PASS | warning | 20 oligos / 5 genes = 4.0 per gene |

## Warnings / Failures
- No failures detected.
- Warning-severity check (passed): subpool_sizes — 1 subpool(s), max 5 genes/pool
- Warning-severity check (passed): oligo_count_reasonable — 20 oligos / 5 genes = 4.0 per gene

## Experimental Conditions (experiment_details.txt)
- Enzyme: BsaI | Ligase: T4 Ligase | Buffer: 1X T4 DNA Ligase Buffer
- Incubation: 37C static, 18 hours

## Artifacts
- /home/user/bucket/omega_output/oligo_design.json
- /home/user/bucket/omega_output/oligo_order.csv
- /home/user/bucket/omega_output/pool_stats.csv
- /home/user/bucket/omega_output/optimization_results.csv
- /home/user/bucket/omega_output/experiment_details.txt
- /home/user/bucket/omega_output/quality_check_report.json
