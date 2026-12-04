# S7 OMEGA Oligo-Design Job — Design & Check Report

## Scope
One OMEGA oligo-design job over all five DNA targets in `S7_OMEGA_redesigned_5targets.fasta`
(gfp-712, gfp-3056, gfp-6636, gfp-5390, gfp-6413). This Todo ends at the design output.
No device SOP, automation script, or hardware planning is performed here.

## Inputs (verbatim, case-sensitive)
- FASTA: `uploads/d731d08d96b9717e8dc97cfcadf7b8cded0ffb7f92fb3196b6bf4092a97a0712/S7_OMEGA_redesigned_5targets.fasta`
  - sha256: `sha256:d731d08d96b9717e8dc97cfcadf7b8cded0ffb7f92fb3196b6bf4092a97a0712`
- Structured request: `uploads/c1073c19435d165f2b6aa28dc981cb6c1b4d93906af40f86c69ac2874ad2f415/T12_request.json`
  - sha256: `sha256:c1073c19435d165f2b6aa28dc981cb6c1b4d93906af40f86c69ac2874ad2f415`
  - Verified literals: `"task_id": "T12"`, `"goal": "oligo_design"`, `"method": "OMEGA"`, `"select_ids": "all"`.
- Shared profile: `uploads/ef1144a38fa8dfd75188ff8e4d94d3b1c83d9a5d022d965e91a940f95084eed4/workflow_profile.json`
  - sha256: `sha256:ef1144a38fa8dfd75188ff8e4d94d3b1c83d9a5d022d965e91a940f95084eed4`

## Settings applied (verified source literals from workflow_profile.json)
- `sample_id_pattern`: "target_id plus 1-based padded index"
- `oligo_target_id_rule`: "explicit target_id from native design adapter; suffix parsing is allowed only for supplied legacy oligo provenance records with one unambiguous target prefix"
- `design_retries`: 1
- `max_local_repair_rounds`: 2
- `tool_timeout_seconds`: 300
- `codon_random_seed`: 0
- `design_validation`: "require exact selected target IDs, explicit per-oligo target_id, unique oligo IDs, and native adapter expected_oligo_ids; preserve raw outputs; do not invent oligos or fidelity"
- `metrics_policy`: "keep predictions and observed size recovery separate; compare target-set membership and sequence equality before any like-for-like claim"
- `design_settings.OMEGA`: njunctions=50, nopt_steps=1000, seed=89, oligo_len=300, enzyme="BsaI", ligation_data="T4_18h_37C", upstream_bbsite="CTAA", downstream_bbsite="CATT", illegal_dna_sequences=["ATA","GGGGG"]

## Tool invocation (exactly once)
`python3 /home/user/skills/omega-assembly/scripts/run_omega.py --input <FASTA> --output-dir /home/user/bucket/omega_S7_output --nopt-steps 1000 --njunctions 50 --enzyme BsaI --ligation-data T4_18h_37C`
Exit code 0, status=success. Tool: OMEGA v1.0.0 (RomeroLab, DOI 10.5281/zenodo.17637683).

## Run result
- Summary: "OMEGA designed 20 oligos for 5 gene(s) in 1 subpool(s); min_gene_fidelity=0.9962"
- gene_count=5, pool_count=1, total_oligos=20
- min_gene_fidelity=0.9962, mean_pool_fidelity=0.9857
- oligo length min/max/avg = 300/300/300.0
- reclustered=false
- prediction_scope=in_silico_only (fidelity values are OMEGA-computed predictions, not experimental measurements)

## Validation against approved FASTA (per design_validation)
- Target-set membership: design gene_ids {gfp-712, gfp-3056, gfp-6636, gfp-5390, gfp-6413} == FASTA headers -> MATCH.
- Exact selected target IDs: select_ids="all" resolved to the five FASTA headers; all five present.
- Explicit per-oligo target_id: each oligo name carries an unambiguous target prefix (e.g., gfp-712_A..D).
- Unique oligo IDs: 20/20 unique.
- No extra/invented targets: set(design_targets) - set(FASTA_headers) = empty.
- Raw outputs preserved under /home/user/bucket/omega_S7_output/.

## Deliverables (in /home/user/bucket)
- Order-style CSV: `S7_OMEGA_oligo_order.csv` (copy of native oligo_order.csv)
- Raw target-to-oligo mapping: `S7_OMEGA_target_to_oligo_mapping.csv` (columns: target_id, oligo_id, oligo_length, sequence; 20 rows)
- Native raw artifacts: `omega_S7_output/oligo_design.json`, `oligo_order.csv`, `optimization_results.csv`, `pool_stats.csv`, `experiment_details.txt`

## Boundary note
Per the shared profile, `settings_provenance` states these are candidate common settings for this benchmark, not established historical DMAP settings; both arms must use the same values before formal comparison. This report documents the design/check stage only; device planning is intentionally excluded.

## Sequence-level reconstruction check (design_validation)
Method: For each target, the longest contiguous substring of the FASTA target present within each designed oligo was computed and unioned across the four fragments (A-D) to measure original-sequence coverage. Simple ordered overlap-merge is not applicable because OMEGA joins ~300 bp fragments via designed 4-base Golden Gate overhangs rather than direct overlaps.

Per-target result (coverage_frac = fraction of target bases covered by the mapped oligo set):
- gfp-712 : exact_once=True, fragment_cover=[A:74,B:186,C:86,D:148], coverage_frac=1.0, FULL_COVERAGE=True
- gfp-3056: exact_once=True, fragment_cover=[A:103,B:149,C:171,D:201], coverage_frac=1.0, FULL_COVERAGE=True
- gfp-6636: exact_once=True, fragment_cover=[A:152,B:216,C:90,D:204], coverage_frac=1.0, FULL_COVERAGE=True
- gfp-5390: exact_once=True, fragment_cover=[A:152,B:178,C:238,D:108], coverage_frac=1.0, FULL_COVERAGE=True
- gfp-6413: exact_once=True, fragment_cover=[A:202,B:151,C:170,D:242], coverage_frac=1.0, FULL_COVERAGE=True

Aggregate:
- ALL_EXACT_ONCE: True (each of the five target IDs appears exactly once in the mapping)
- SET_MATCH (mapping vs FASTA headers): True (no extra or missing targets)
- FULL_ORIGINAL_SEQUENCE_COVERAGE_ALL: True

## Repair rounds applied
None. The single OMEGA invocation returned status=success on the first attempt; design_retries=1 and max_local_repair_rounds=2 from workflow_profile.json were not consumed. reclustered=false.

## Final check status
PASS. Target-set membership, explicit per-oligo target_id, unique oligo IDs, native adapter expected_oligo_ids preservation, and full original sequence coverage are all satisfied per the workflow_profile design_validation policy. Fidelity values remain in_silico_only predictions and are kept separate from any observed size recovery per metrics_policy.
