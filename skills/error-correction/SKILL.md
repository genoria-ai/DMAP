---
name: error-correction
description: "Decide whether an oligo-pool assembly/PCA product needs T7 Endonuclease I mismatch-cleavage error correction, and emit the correction plan plus wet-lab protocol. Use when an assembled construct is at least 1000 bp or is built from at least 20 oligos, before sequencing or validation, especially for OMEGA/PCA long constructs."
---

# Error Correction Skill (T7 Endonuclease I)

Oligo-pool–synthesised DNA accumulates mismatch errors that grow with construct
length / oligo count. The expert rule: a ~1000 bp construct from ~25 oligos has a
high error fraction and needs a T7 Endonuclease I (T7E1) mismatch-cleavage round.
This skill turns that rule into a deterministic decision + a slow-anneal + T7E1
digest protocol you can insert between assembly design and sequencing validation.

## When to Use

- After assembly design (PCA `primerize-pca` or OMEGA `omega-assembly`) and before
  `sequencing-analysis`, for constructs that are long or oligo-heavy.
- Recommended when `length >= 1000 bp` **or** `oligo_count >= 20`. The risk rule
  records `assessed_rounds=2` when `length >= 3000 bp` or `oligo_count >= 40`.
- The controlled vector-cloning protocol implements exactly one reviewed round.
  For an automatic two-round risk assessment, the plan explicitly records one
  executable round, one additional round not executed, and a residual-fidelity-
  risk review requirement. Protocol review must accept that bounded route or
  stop for an expert-defined multi-round workflow; the additional round is
  never presented as executed.

## Script Usage

```bash
python /home/user/skills/error-correction/scripts/assess_error_correction.py \
  --primer-design <exact_primer_design_from_current_todo> \
  --output-dir <exact_output_dir_from_current_todo>
```

In the authoritative gene-assembly flow, both placeholders above are literal
bindings supplied in the current Todo. The output directory is scoped as
`/home/user/bucket/ec/<workflow_instance>/<target>`; use that exact value.
Do not shorten it to `/home/user/bucket/ec`, invent a target directory, or
reuse a path from another workflow instance. Invoke the Python command directly:
the script creates the output directory itself, so do not prepend `mkdir`, use a
shell wrapper, or chain another command with `&&`.

The runtime execution boundary is declared in
[`contracts/execution.v1.json`](contracts/execution.v1.json).

| Argument              | Required | Default  | Description                                  |
| --------------------- | -------- | -------- | -------------------------------------------- |
| `--primer-design`     | Required for gene assembly | - | Exact Primerize JSON; derives and binds facts |
| `--length`            | Conditional | 0     | Required only without a primer design        |
| `--oligo-count`       | No       | 0        | Oligo count; conflict-checked against design |
| `--sequence-sha256`   | No       | -        | Expected target hash                         |
| `--primer-set-sha256` | No       | -        | Expected ordered primer-set hash             |
| `--fragment-count`    | No       | 0        | Assembly fragments                           |
| `--output-dir`        | No       | ./ec_out | Output dir for `correction_plan.json`        |
| `--force-rounds`      | No       | 0 (auto) | Explicitly require N correction rounds         |

Gene-assembly workflows must use `--primer-design`: the script verifies its declared primer-set hash and
fails closed if CLI length/count/target hash disagrees or declared primer count
differs from the actual set. It also reconstructs the target from ordered F/R
oligos (using coordinates when present) and compares the target hash. Naked
length/count remains a legacy `inferred` path and must not overwrite a verified
design fact.

Primer sequence semantics are selected only from the declared Primerize schema:

- `primerize_pca.v1` preserves the legacy core-plus-terminal-tail route. Full
  orderable sequences, including 5' homology tails, remain bound by
  `primer_set_sha256`, while target reconstruction uses the explicitly recorded
  `annealing_sequence` cores. A tail that is not an exact prefix fails closed.
- `primerize_pca.v2` is the paper-aligned, target-encoded route. Every primer
  encodes the physical `left arm + core insert + right arm` PCA target directly;
  non-empty `five_prime_tail` fields are rejected. `gene_length` and
  `sequence_checksum` must alias the declared `assembly_target`, and the
  reconstructed core interval must match `core_insert` independently.

For v2, correction thresholds and `--sequence-sha256` apply to the full physical
assembly target, not only the optimized CDS. The plan records
`sequence_scope=physical_assembly_target` plus separate `assembly_target` and
`core_insert` bindings. Consequently, a 980 bp core with two 20 bp homology arms
is assessed as a 1020 bp product and enters the length-based correction branch.

`--force-rounds N` is an explicit operator override: a positive value changes
the decision to `recommended`, emits `decision_provenance.basis=forced_override`,
and requests N rounds even below the automatic threshold. Zero means automatic;
negative values are rejected. `N=1` is supported. An explicit `N>1` request
fails closed before writing a plan because the system must not silently cap an
operator's requested workflow.

### Output (stdout, <2KB)

```json
{
  "status": "success",
  "summary": "T7E1 error correction RECOMMENDED for 1200 bp / 28 oligos — 1 round(s)",
  "decision": "recommended",
  "recommended": true,
  "rounds": 1,
  "assessed_rounds": 1,
  "round_assessment": {
    "assessed_rounds": 1,
    "executable_rounds": 1,
    "productized_round_limit": 1,
    "execution_cap_applied": false,
    "additional_rounds_not_executed": 0,
    "residual_risk_review_required": false,
    "disposition": "none"
  },
  "reason": "construct 1200 bp ≥ 1000 bp ...; 28 oligos ≥ 20 ...",
  "output_files": {"correction_plan_json": "<exact_output_dir>/correction_plan.json"},
  "artifact": {
    "role": "error_correction_plan",
    "path": "<exact_output_dir>/correction_plan.json",
    "sha256": "sha256:<digest>",
    "schema_version": "error_correction_plan.v1"
  },
  "error": null
}
```

`correction_plan.json` carries `t7e1_correction_protocol.v1`: quantify the
purified PCA product, prepare a 45 μL slow-annealing reaction targeting 600 ng
of DNA (maximum 23 μL product), then prepare a 25 μL T7E1 digest with 1 μL T7
10x Reaction Buffer, 8 μL water, 15 μL slow-annealed product, and 1 μL T7
Endonuclease I at 10 U/μL added last. The digest runs at 37°C for 20 min, then
85°C for 15 min, followed by a 4°C hold. Feed the explicit decision to the
assembly workflow; never infer a correction branch from length alone after the
plan has been created.

The output also carries `input_binding` with target/primer-set hashes. The
decision is authoritative: `decision=not_required`, `recommended=false`, and
`rounds=0` means omit the T7E1 step. Do not insert a default one-round protocol
after a negative assessment.

`rounds` is the number of rounds executable by the hash-bound protocol.
`round_assessment.assessed_rounds` preserves the independent risk-rule result.
When the latter is 2, `round_assessment` must show the one-round product limit,
the unexecuted additional round, and
`residual_risk_review_required=true`. The reviewable protocol repeats this
disclosure verbatim.

## Notes

- Record assessed, executable, and unexecuted rounds plus stop points in every
  downstream review artifact. Do not convert a two-round assessment to
  `rounds=0`, hide the execution cap, or claim the unexecuted round occurred.
- In the implemented one-round PCA vector-cloning route, the T7E1 digest is the
  hash-bound template for the following outer-primer Post-PCR step.
