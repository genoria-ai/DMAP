---
name: dnachisel-optimizer
description: "Codon optimization using DNAChisel for heterologous expression. Use when a gene must be optimized for an explicitly confirmed expression host, including within a gene-assembly workflow, while controlling GC content and restriction sites. Accepts protein or DNA input and provides codon_optimize.py."
---

# DNAChisel Codon Optimizer Skill

Optimize DNA sequences for expression in a target organism using DNAChisel library.

## When to Use

- After obtaining protein sequences and reverse-translating to DNA
- When user wants to optimize codons for a specific organism
- Second step in the gene assembly workflow

## Input Identity Preconditions

Before optimizing, verify that the input sequence matches the requested target identity.

- In a new assembly workflow, use the worker-produced
  `{gene}_sequence_identity_approved.json` as `--input`; do not optimize the
  resolver's pending `{gene}_sequence_identity.json`.
- An `approved` V3 identity is accepted only with its same-stem, hash-valid
  `{gene}_sequence_identity_approval_receipt.json`. Editing `selection_status`
  by hand is not approval and fails closed. `not_required` remains valid only
  for a directly hash-bound user-provided sequence.
- Keep the resolver-produced `{gene}_reference.fasta` beside the approved
  identity JSON. The canonical optimizer reads that exact selected-sequence
  artifact before any raw database result, because a raw result may contain the
  longer parent record from which a CDS was extracted.
- A FASTA containing several records must resolve to exactly one complete
  accession/header token from the selected identity; never use its first row as
  an implicit default.
- In a gene-assembly workflow, never retry by changing `--input` from the
  approved identity JSON to that bare reference FASTA. Doing so removes the
  approval and identity binding from the optimization report. A true
  length/hash conflict must return to identity resolution instead.
- Prefer `sequence_identity.v3.selected_sequence.{kind,role,length,sha256}` and
  `source.record_role`. The optimizer verifies the actual selected FASTA/JSON
  sequence against these facts before solving.
- A v3 identity must have `selection_status=approved|not_required`. Pending
  identities are a hard stop. An approved protein identity may be
  reverse-translated, but its protein hash remains the lineage source; approved
  DNA must no longer require sequence confirmation.
- `role=whole_record` (or an unextracted whole source record) is a hard blocker;
  return to identity resolution and record an `extract_feature` derivation.
- A declared length/hash mismatch or a mutation whose expected old residue does
  not match is `sequence_identity_conflict`; do not retry with looser settings.
- If identity metadata says `resolved_sequence_type=raw_database_hit`, ensure the requested target is the same as the raw hit or has been explicitly accepted by the user.
- If the requested target is an engineered variant and the raw hit is only a parent/reference, do not optimize until the variant is derived with recorded mutations or confirmed by expert review.
- If the user provided a sequence directly, record `resolved_sequence_type=user_provided_sequence` and preserve the user-provided label/accession if available.
- Carry the adjacent sequence facts into optimization output:
  `source_sequence_sha256`, `input_sequence_sha256`, and
  `output_sequence_sha256`, plus `identity_binding.identity_artifact_sha256` and
  `identity_selected_sequence_sha256`. Primer design must verify the complete
  identity → source/reverse-translation → optimized-output lineage, not merely
  compare the final FASTA hash.

Missing optional provenance fields should be warnings, not hard blockers. A true blocker is when the sequence to optimize may be the wrong biological target.

## CRITICAL: Must Use Provided Script

**This skill prohibits `run_code` entirely.** Use `run_command` to invoke `codon_optimize.py` and `validate_optimization.py` at the canonical paths below. Do not inspect, rewrite, or reconstruct JSON/FASTA with ad hoc Python. Metrics must come from the canonical validator/report; use the dedicated metric-trend skill for cross-iteration comparisons.

Rationale: DNAChisel constraints such as `AvoidPattern` and `EnforceGCContent` can raise `NoneType` errors (`location.overlap_region` / `location.start`) when no `location` argument is supplied. The canonical scripts already handle these edge cases. Reimplementing this logic is error-prone and wastes context.

**Correct:** `run_command("python /home/user/skills/dnachisel-optimizer/scripts/codon_optimize.py --input ... --organism ...")`
**Incorrect:** `run_code("import dnachisel; ...")` — prohibited
**Also prohibited:** `run_code("import json; data=json.load(open('/home/user/bucket/target_optimized.json')); print(data['metrics'])")`. Even though this appears read-only, it is not a verifiable canonical entry point for this skill.

## Script Usage

```bash
# Optimize a single sequence
python /home/user/skills/dnachisel-optimizer/scripts/codon_optimize.py \
  --input "ATGAAAGCATTAACGG..." \
  --organism e_coli \
  --gc-min 0.3 \
  --gc-max 0.7

# Optimize sequences from a FASTA file
python /home/user/skills/dnachisel-optimizer/scripts/codon_optimize.py \
  --input /path/to/sequences.fasta \
  --organism h_sapiens \
  --output /path/to/optimized.fasta

# Preferred workflow form: bind optimization to the approved identity artifact
python /home/user/skills/dnachisel-optimizer/scripts/codon_optimize.py \
  --input /path/to/{gene}_sequence_identity_approved.json \
  --organism e_coli \
  --output /path/to/{gene}_optimized.fasta
```

Optimization is deterministic by default. The CLI seeds the NumPy RNG used by
DNAChisel with `42`; use `--seed <integer>` only when an explicit alternative
run is required. Do not search across seeds to bypass downstream design or
validation failures. A downstream hard failure is not permission to retry a
different seed; keep the deterministic result fail-closed and enter the
explicit sequence/design repair or review route. The JSON output records the
seed, whether it was the default or explicitly supplied, the RNG backend, and
the DNAChisel/NumPy versions so every optimized sequence is reproducible and
auditable.

### Arguments

| Argument          | Required | Default                | Description                                           |
| ----------------- | -------- | ---------------------- | ----------------------------------------------------- |
| `--input`         | Yes      | -                      | DNA sequence string or path to FASTA file             |
| `--organism`      | Yes      | -                       | Explicitly confirmed target organism; no default      |
| `--gc-min`        | No       | `0.3`                  | Minimum GC content (0-1)                              |
| `--gc-max`        | No       | `0.7`                  | Maximum GC content (0-1)                              |
| `--gc-window`     | No       | `100`                  | Window size for GC content check (bp)                 |
| `--output`        | No       | -                      | Output FASTA path ending in `.fasta`, `.fa`, or `.fna` |
| `--report`        | No       | -                      | Optional distinct compact JSON summary path ending in `.json` |
| `--avoid-enzymes` | No       | `BsaI,BbsI,BpiI,BsmBI` | Comma-separated enzyme sites to avoid                 |
| `--homopolymer`   | No       | `6`                    | Max homopolymer length to avoid (0 to disable)        |
| `--seed`          | No       | `42`                   | Deterministic NumPy/DNAChisel random seed (0 to 2^32-1) |

Do not use obsolete flags such as `--avoid-patterns` or `--max-homopolymer`.
`--output` always names the FASTA artifact and must end in `.fasta`, `.fa`, or
`.fna`; never pass a `.json` path. The script writes the sibling
`{output_basename}.json` report automatically when `--output` is provided.
The input, output FASTA, automatic full JSON sidecar, and optional compact
`--report` must all resolve to distinct paths; path collisions fail before any
file is written.

### Installed Host Capabilities

Before proposing or validating an expression host, read
[`capabilities/codon_table_hosts.v1.json`](capabilities/codon_table_hosts.v1.json).
It is the machine-readable inventory of offline codon tables installed with
this skill, including canonical IDs and accepted organism aliases. Do not
recreate a familiar-host menu from examples or assume that a cell line name is
itself an installed codon table.

The agent may rank or narrow host choices using the user's biological context,
but every offered value must resolve to one canonical ID from that manifest.
When the context does not justify narrowing the choices, expose the installed
capabilities without preselecting one. A host not present in the manifest needs
a separately installed and validated codon table before optimization; it must
not be silently mapped to a familiar organism.

### Output Format (JSON stdout — compact summary)

When `--output` is specified, stdout contains a compact summary and full results
(with sequences) are written to files:

```json
{
  "status": "success",
  "summary": "Optimized 4/5 sequences for e_coli",
  "output_files": {
    "fasta": "/path/to/optimized.fasta",
    "json": "/path/to/optimized.json"
  },
  "output_artifacts": [
    {
      "role": "optimized_sequence",
      "path": "/path/to/optimized.fasta",
      "sha256": "sha256:...",
      "sequence_sha256": "sha256:..."
    },
    {
      "role": "optimization_report",
      "path": "/path/to/optimized.json",
      "sha256": "sha256:...",
      "sequence_sha256": "sha256:..."
    }
  ],
  "metrics": { "total_sequences": 5, "optimized_count": 4, "failed_count": 1 },
  "results_brief": [
    {
      "id": "selected_sequence_1",
      "original_length": 903,
      "optimized_length": 903,
      "source_sequence_sha256": "sha256:...",
      "input_sequence_sha256": "sha256:...",
      "output_sequence_sha256": "sha256:...",
      "gc_content": 0.52,
      "constraints_passed": true,
      "error": null
    }
  ],
  "error": null
}
```

When `--output` is omitted, full results (including sequences) are included in stdout for backward compatibility.

For assembly workflows, keep the optimizer's unchanged `output_artifacts` on
the `optimization_review` card. The runtime records the approved
`optimized_sequence` path, file SHA-256, and normalized sequence SHA-256; frame
validation and vector design must consume that exact FASTA from the same
workflow instance and target. A workspace filename, an unreviewed rerun, or an
artifact approved for another target is not a substitute.

## Validation (Post-Execution)

Optimization and validation are two separate `run_command` invocations, run one
after the other. First call `codon_optimize.py` alone and let it finish; then,
as a distinct second `run_command`, call `validate_optimization.py` on the JSON
it produced. Never chain the two scripts in one command (no `&&`, `;`, pipes,
shell redirection, or a second `.py` in the same invocation) and never emit an
ad-hoc script to combine them: each `run_command` must invoke exactly one
canonical entrypoint. When a request asks for "the optimized FASTA and a
comparison report," that is still this same two-call sequence, not a single
combined command.

After running `codon_optimize.py`, execute the validation script:

```bash
python /home/user/skills/dnachisel-optimizer/scripts/validate_optimization.py \
  --input /path/to/optimized.json \
  --original /path/to/original.fasta
```

`validate_optimization.py` only accepts `--input` and optional `--original`.
Do not pass `--report`. The comparison/validation report is the tool's own
stdout, which `run_command` captures automatically; do not add a shell
redirection or a report-path argument to produce a separate file.

Use the optimizer JSON (not a bare FASTA) as `--input` whenever CAI is needed,
because the JSON binds `organism` and `organism_source=explicit_cli`. The current
validator has a verified CAI table only for `e_coli`; for other organisms it
reports `cai_score.evaluation_status=not_evaluated` as a warning instead of
calculating an E. coli CAI under the wrong host label.

**Validation checks** (8 items): translation_fidelity, gc_global, gc_window_100bp, bsai_eliminated, bbsi_bsmbi_eliminated, cai_score, homopolymer_limit, length_consistent.

**Flow:**

1. Confirm input identity/provenance → optimize → validate → all pass → proceed to `request_expert_review` with results + validation report
2. Optimize → validate → adjust parameters/input and retry only when a **HARD constraint fails**, while `dbtl_iteration_policy.remaining_iterations > 0`. A CAI below target is **not a HARD failure**; follow [CAI Is a Soft Metric—Do Not Spin](#cai-is-a-soft-metricdo-not-spin-important) below instead of repeatedly rerunning solely to raise CAI.
   - **Hard-constraint-unsatisfiable exit:** when `codon_optimize.py` returns
     `status=error` with "No sequence could satisfy the hard constraints
     (translation + enzyme-site removal)", the protein sequence itself forces
     one of the default avoided sites, so no seed or GC setting can fix it.
     Retry the *same canonical command* with a reduced `--avoid-enzymes` list
     (drop the conflicting enzyme, keep the ones needed by the assembly
     method; for OMEGA/Golden Gate keep only the method's own sites such as
     `BsaI`), or omit `--avoid-enzymes` entirely and report which sites remain
     in the output as a warning. Never respond to this failure by changing the
     script path, chaining commands, or invoking an undeclared script — the
     entrypoint stays `scripts/codon_optimize.py` with the same `--input` /
     `--organism` / `--output` options.
3. If two or more optimization/validation iterations were attempted, optionally call `metric-trend-plotter` to generate SVG/PNG/CSV trend artifacts before expert review
4. Request expert review after pass, iteration budget exhaustion, or a multi-round plateau/tradeoff where accepting the current result is a user decision. Do not silently continue to primer design when CAI or other soft metrics remain below target.

### CAI Is a Soft Metric—Do Not Spin (Important)

`validate_optimization.py` classifies `cai_score` as `severity: "warning"`, a soft metric that does not count as a hard failure. **HARD constraints** are `translation_fidelity`, `gc_global`, `gc_window_100bp`, `bsai_eliminated`, `bbsi_bsmbi_eliminated`, `homopolymer_limit`, and `length_consistent`. Once these pass, the sequence **meets OMEGA assembly and synthesis requirements**.

- **Bind CAI to a host-specific table:** only the E. coli CAI table is currently validated. Other hosts explicitly return `not_evaluated`; never present an E. coli value under another host label. In that case, proceed to review or add a validated host table instead of rerunning for CAI.
- **Stop early at a plateau:** when every HARD constraint passes and only CAI is below target:
  - Try at most **one** additional parameter set. If CAI improves by `< ~0.02` (a plateau), **or** the source organism is non-bacterial, escalate immediately to review and do not rerun again.
  - Never exhaust `remaining_iterations` solely for CAI.
- **Present one clean decision at escalation:** do not guess and retry in the
  background or show a collection of opaque options. Use the validator-selected
  `cai_plateau` interaction from `contracts/review_interactions.v1.json`
  unchanged. That versioned interaction owns the exact scientific explanation,
  actions, effects, and typed host-revision fields.


## Expert Review

After optimization + validation passes, call `request_expert_review` to let the expert confirm results. If validation is warn/fail and iteration budget remains, iterate first instead of asking for review:

For multi-round runs, include metric trend evidence. The runtime will attach lightweight `iteration_metrics` for the frontend chart automatically. If a formal figure artifact is useful, run:

```bash
python /home/user/skills/metric-trend-plotter/scripts/plot_metric_trends.py \
  --workspace /home/user/bucket \
  --output-dir /home/user/bucket \
  --basename codon_optimization_trends \
  --title "Codon optimization metric trends"
```

`validate_optimization.py` emits a complete `next_review` object only when no
hard validation check failed. Pass that object to `request_expert_review`
unchanged, including `review_contract_required`, `review_contract_id`, and the
path/SHA-256 `review_contract` binding. The visible copy and exact actions come
from `contracts/review_interactions.v1.json`; do not reconstruct them from this
document, the review type, metric values, or prior cards. The validator chooses
the contract's `cai_plateau` interaction only from its structured CAI check.

When the selected contract action has `effect=revise`, consume only the typed
parameters declared by that exact action, rerun `codon_optimize.py`, and
validate again.

For a CAI plateau, preserve the validator-selected interaction. Do not replace
its actions with a generic approval or infer a different host from prose.

## Dependencies

- `dnachisel` (pip install dnachisel)
- `biopython` (pip install biopython)

If dnachisel is not installed, the script will report a clear error with install instructions.

## Contextual Safety Boundary

- Only `state.biosafety` with `assessment_method=contextual_llm` may gate this
  skill. A risk label without that method is not authoritative.
- Continue on `allow`. Pause only for an authoritative pending `clarify` or
  `require_review`, and stop execution-type work only for an authoritative
  `block` decision.
- Never derive or escalate risk from biological terms, identifiers, sequence
  fragments, source categories, files, Todo descriptions, commands, or tool
  arguments. Do not perform a secondary tool-input safety scan.
- GFP/EGFP, university teaching, academic-paper reproduction, and routine codon
  optimization normally proceed unless the complete context establishes a
  concrete target-operation-purpose chain that materially increases practical
  capability to cause biological harm to humans.
- `contextual_model_unavailable` is nonblocking operational telemetry; it must
  not create a safety verdict or confirmation request.
- Continue enforcing ordinary non-safety controls. For the full contract, read
  `read_skill_file("biosafety", "SKILL.md")` or
  `agent_worker/biosafety_policy.md`.
