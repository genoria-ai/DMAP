---
name: primerize-pca
description: "PCA (Polymerase Cycling Assembly) primer design for single-gene synthesis. Use for overlapping primer design when the confirmed target and reviewed evidence fit this capability. Provides the run_primerize.py CLI and versioned method-boundary evidence."
---

# Primerize PCA Skill

Design overlapping primers for Polymerase Cycling Assembly (PCA) of a single gene.

## When to Use

- Single gene <= 1500 bp
- The confirmed sequence length, complexity evidence, and requested method fit
  the PCA capability boundary documented by this skill's evidence artifacts.
- Third step in gene assembly workflow (assembly design) for short genes

## Input Identity Preconditions

Primer design should use the optimized DNA sequence from the previous Todo and carry forward the upstream identity/provenance metadata.

- Require the worker-produced `{gene}_sequence_identity_approved.json` for new
  assembly workflows. A pending identity is a hard stop; never treat a prior
  review card's existence as approval.
- For `selection_status=approved`, require and verify the same-stem approval
  receipt, including its approved/source artifact hashes, selected sequence
  hash, accession, and requested target. A self-declared approved JSON is not
  sufficient.
- Prefer `{gene}_optimized.fasta` plus its adjacent DNAChisel JSON report.
- The script verifies the actual primer input against the optimization
  `output_sequence_sha256` and verifies that the same lineage's source hash,
  source kind, selected-identity hash, and exact identity-artifact hash bind to
  the approved v3 identity. A final-output-only match is insufficient.
- One PCA design consumes exactly one successful DNAChisel result/lineage. A
  multi-output optimization report cannot be narrowed silently downstream.
- Without optimization, only an approved DNA-compatible v3 identity whose
  sequence no longer requires confirmation may bind directly.
- Preserve the approved identity and verified optimization-lineage metadata in
  the primer design output/report.
- Do not redesign directly from a raw database/reference sequence if the requested engineered variant was not resolved or accepted.
- Missing optional accession/source fields should be warnings, not user-facing blockers; a blocker is when the DNA sequence itself may represent the wrong target or is an unextracted whole record.
- For vector cloning, keep `--input` bound to the approved optimized **core
  insert** for identity validation and pass the exact
  `vector_assembly_design.v4` artifact via `--vector-design`. The runner obtains
  the separately hash-bound `left arm + core insert + right arm` physical target
  from that artifact and gives the complete composite to Primerize. It never
  injects those arms again after design.
- `paper_aligned_composite.v2` names these two scopes explicitly:
  `cli_input_scope=core_insert` and
  `engine_input_scope=expected_post_pcr_insert`. Legacy v1 vector artifacts are
  read only through the compatibility adapter; never copy their ambiguous
  `input_is_core_insert` field into a new command.

## Background

PCA (Polymerase Cycling Assembly) assembles a gene from overlapping oligonucleotides using thermocycling. Primerize optimizes primer design to achieve target Tm and minimize primer count.

## Script Usage

```bash
python /home/user/skills/primerize-pca/scripts/run_primerize.py \
  --input "ATGAAAGCATTAACG..." \
  --min-tm 60.0 \
  --min-length 15 \
  --max-length 60

# Or from a FASTA file (uses first sequence)
python /home/user/skills/primerize-pca/scripts/run_primerize.py \
  --input /path/to/sequence.fasta \
  --output-dir /path/to/output/

# Vector-cloning design: the verified composite is the Primerize target
python /home/user/skills/primerize-pca/scripts/run_primerize.py \
  --input /path/to/target_optimized.fasta \
  --assembly-mode vector_cloning \
  --vector-design /path/to/target_vector_assembly.json \
  --output-dir /path/to/output/
```

### Arguments

| Argument       | Required | Default | Description                            |
| -------------- | -------- | ------- | -------------------------------------- |
| `--input`      | Yes      | -       | DNA sequence string or FASTA file path |
| `--min-tm`     | No       | `60.0`  | Minimum melting temperature (C)        |
| `--min-length` | No       | `15`    | Minimum primer length (bp)             |
| `--max-length` | No       | `60`    | Maximum primer length (bp)             |
| `--output-dir` | No       | -       | Directory to write primer files        |
| `--assembly-mode` | New workflows | `unknown` | Reviewed final product: `gene_only_pca` or `vector_cloning` |
| `--vector-design` | No    | -       | Exact `vector_assembly_design.v4`; requires `--output-dir` |
| `--disable-quality-recovery` | No | off | Diagnostic-only opt-out from the single bounded native-to-splitter quality retry |

### Command Contract

Every `run_primerize.py` invocation, including parameter iteration/retry runs, must include:

- `--input` pointing to the accepted optimized FASTA or explicit DNA sequence for the current target.
- `--output-dir` pointing to the current session workspace, normally `/home/user/bucket`.
- `--assembly-mode` carrying the reviewed construct intent. `gene_only_pca`
  explicitly records that vector homology is not required. `vector_cloning`
  requires `--vector-design` and fails closed before any primer is written when
  that artifact is missing. Never infer gene-only from the absence of a vector.
- For a vector-cloning Todo, `--vector-design` points to the exact reviewed
  design JSON. The script verifies vector/file hashes, cut positions,
  linearized-backbone hash, arms, core-insert hash, physical-target FASTA/hash,
  and expected construct before it designs a primer. Selection-media facts are
  deferred to protocol compilation because they do not change the PCA target.

Do not run parameter-only commands such as `run_primerize.py --min-tm 62`; the script cannot infer the sequence input. When adjusting `--min-tm`, `--min-length`, or `--max-length`, preserve the same `--input` and `--output-dir` arguments from the previous successful run unless the user/expert explicitly selected a different sequence or strategy.

### Output Format (JSON stdout — compact summary)

When `--output-dir` is specified, stdout contains a compact summary (<2KB) and full results are written to files:

```json
{
  "status": "success",
  "summary": "Designed 24 primers for selected_gene (720bp)",
  "output_files": {
    "primer_design_json": "/path/to/output/selected_gene_primer_design.json",
    "primer_design_alias_json": "/path/to/output/primer_design.json",
    "primers_csv": "/path/to/output/selected_gene_primers.csv",
    "primers_alias_csv": "/path/to/output/primers.csv"
  },
  "metrics": {
    "gene_id": "selected_gene",
    "gene_slug": "selected_gene",
    "strategy": "PCA",
    "gene_length": 760,
    "sequence_checksum": "sha256:...",
    "input_sequence_sha256": "sha256:...",
    "core_insert_length_bp": 720,
    "core_insert_sequence_sha256": "sha256:...",
    "assembly_target_length_bp": 760,
    "assembly_target_sequence_sha256": "sha256:...",
    "primer_set_sha256": "sha256:...",
    "input_binding_status": "verified",
    "sequence_reconstruction_status": "verified",
    "primer_count": 24,
    "min_length": 38,
    "max_length": 52,
    "min_tm": 60.1,
    "max_tm": 64.8,
    "assembly_steps": "24 primers -> 12 -> 6 -> 3 -> 2 -> 1 full-length gene"
  },
  "error": null
}
```

When `--output-dir` is omitted, full primer list (with sequences) is included in stdout for backward compatibility.

**Required artifact convention:** Always use `--output-dir` in the session workspace. The canonical downstream files are `{gene_slug}_primer_design.json` and `{gene_slug}_primers.csv`. The script also writes legacy aliases `primer_design.json` and `primers.csv` for backward compatibility, but downstream skills should prefer the prefixed files.

Every new primer JSON carries explicit `direction`, `target_start`, and
`target_end` per oligo. Reverse oligos are stored as the reverse complement of
their target segment. Before writing artifacts, the script reconstructs the
entire target and requires exact length/hash equality. `primer_set_sha256` binds
the ordered name/direction/sequence set; downstream ordering must recompute it.

The design artifact also records `design_parameters` and a
`primerize_design_search.v1` audit block. Native Primerize is retained when its
designer preflight has no hard Tm, requested-length, or unintended-complement
risk. If native Primerize produces an oligo below 55 C, violates the requested
CLI annealing-length interval (itself constrained to 15-60 bp), or has at least
12 bp of unintended contiguous complementarity, the script evaluates exactly one deterministic
thermodynamic-overlap-splitter candidate using the same approved sequence and
CLI length/Tm parameters. Oligo length and junction overlap are independent:
the splitter keeps overlap in an 18-30 bp band while every annealing oligo
separately satisfies the requested minimum and maximum length. It selects the
candidate only when it removes every designer-preflight hard risk and
reconstructs the exact approved target. Each attempt records its primer-set
hash, reconstructed-target hash, requested-length conformance, and vector-tail
binding state. This bounded recovery does not declare the design valid:
`validate_primers.py` must still independently validate the persisted artifact.
Do not use `--disable-quality-recovery` in a normal workflow; it is only for
controlled comparison of an unrecovered native layout.

With a v4 `--vector-design`, the script emits `primerize_pca.v2`. Its
`core_insert` binds the approved optimized CDS, while `assembly_target` binds
the physical `left arm + core + right arm` sequence. Top-level `gene_length`
and `sequence_checksum` are v2 compatibility aliases for the physical target.
The actual Primerize engine input and target reconstruction are that full
composite. Oligos therefore require no synthetic `five_prime_tail`, and
post-design tail injection is forbidden.

Primerize writes `vector_homology_junction.v2`, binds its path and SHA-256 in
`provenance.vector_homology_junction`, and records the real first/last primer,
primer-set, assembly-target, and core-insert hashes. Validation reconstructs
the complete target, verifies its vector-derived prefix/suffix, and separately
verifies the declared core interval. Downstream ordering and correction use the
physical target while identity/translation continue to use the core.

Legacy `vector_assembly_design.v3` produces `primerize_pca.v1` with its original
terminal-tail semantics. Consumers branch only by explicit schema and encoding
mode; they never infer the mode from missing fields.

The number of PCA oligos is sequence-dependent. If a verified alternating
design would otherwise contain an odd number of oligos and end in F, the script
rebalances the final interval into an alternating terminal F/R pair. It never
relabels an F oligo as R: the adjusted pair must still reconstruct the exact
physical target and satisfy the configured length, Tm, and overlap constraints.

## Validation (Post-Execution)

Design and validation are two separate `run_command` invocations, run one after
the other. First call `run_primerize.py` alone and let it finish; then, as a
distinct second `run_command`, call `validate_primers.py` on the artifact it
produced. Never chain the two scripts in one command (no `&&`, `;`, pipes, or a
second `.py` in the same invocation) and never emit an ad-hoc script to combine
them: each `run_command` must invoke exactly one canonical entrypoint. When a
request asks for "the oligo file and a design-quality/validation report," that
is still this same two-call sequence, not a single combined command.

After running `run_primerize.py`, execute the validation script:

```bash
python /home/user/skills/primerize-pca/scripts/validate_primers.py \
  --input /path/to/output/{gene_slug}_primer_design.json
```

Use the prefixed `*_primer_design.json` file for validation. Do not pass the primers CSV or a separate `--sequence` argument in new plans; those are tolerated only for backward compatibility.

**Validation checks:** the core biological/layout checks are
`target_reconstruction`, `primer_set_identity`, `tm_minimum`, `tm_stdev`,
`overlap_range`, `dimer_free_energy`, `primer_length_range`,
`gc_content_range`, `hamming_distance`, and `assembly_feasibility`. New design
artifacts also receive `vector_homology_binding` and
`design_parameter_conformance`; v2 artifacts additionally receive
`sequence_scope_binding`. When `--sequence` is supplied for v2 it checks the
core identity, not the larger physical target. A reverse-labeled forward
substring or target/primer hash conflict is a hard error. `overlap_range` recognizes both
forward/reverse-complement adjacent PCA overlap orientations; 15-35 bp is
accepted as practical, 18-27 bp is ideal. `dimer_free_energy` is a heuristic
screen: 8-11 bp non-overlap complementarity is a warning for review, and >=12
bp is a hard error.

**Flow:**

1. Design, inspect the recorded bounded-search audit, and validate the selected persisted artifact.
2. Validation pass → proceed to `request_expert_review` with the design and complete validation result.
3. Validation warning → request expert review with the complete warning set; do not present it as a clean pass or continue silently to ordering.
4. Validation hard failure after the bounded search → do not repeat the same command; use the remaining DBTL budget for a materially different parameter set or assembly strategy. Request review when the iteration budget is exhausted or a genuine tradeoff requires a user decision.

For an isolated `tm_minimum` hard failure, a materially different native
Primerize retry may raise `--min-length` within the 15-60 bp contract so the
undersized terminal oligo is redesigned. Run this at most once per DBTL
iteration, record the changed parameter, and accept it only after independent
validation reports zero hard failures. Do not select a splitter candidate that
trades the low-Tm error for a hard unintended-complement error.

If a review request is deferred because iteration budget remains, continue internally with a corrected full command. Do not present the deferred review as a final waiting state, and do not repeat the same failed or incomplete command.

## Comparative Strategy Mode

When upstream Todo context includes `strategy_design_requested=true` or `oligo_strategy_count`:

- Read [`references/method_boundaries.v1.json`](references/method_boundaries.v1.json)
  before planning. It is the versioned source of truth for the single-gene PCA
  length boundary, direct-evidence window, Primerize/platform oligo limits, and
  difficulty thresholds. `plan_split_strategies.py` loads and validates this
  resource itself and fails closed when it is missing, malformed, or internally
  inconsistent; do not recreate these limits from prose.

- First run `plan_split_strategies.py` on the optimized FASTA. This creates a deterministic, evidence-backed review payload with conservative, balanced, and compact PCA split strategies.

```bash
python /home/user/skills/primerize-pca/scripts/plan_split_strategies.py \
  --input /home/user/bucket/{gene}_optimized.fasta \
  --count 3 \
  --output /home/user/bucket/{gene}_split_strategies.json
```

- The script also writes these required evidence artifacts next to the review JSON:
  - `evidence_pack.json`
  - `difficulty_report.json`
  - `strategy_comparison.json`
  - `strategy_report.md`
- If the optimized FASTA contains multiple records, both `plan_split_strategies.py` and `run_primerize.py` must use the accession from `{gene}_sequence_identity_approved.json`. Matching is by complete accession/header token, never substring (`P1` must not select `P10`). Do not pass a candidate-pool FASTA as the final source unless the selected accession is present and confirmed.
- Local curated evidence is used first. If local evidence is empty and the environment allows outbound network access, rerun with `--allow-remote-evidence` to use PubMed first and arXiv as a last-resort literature candidate source. Remote fallback records are draft evidence and still require expert review before ordering.
- If `data.evidence_gate.allows_ordering=false`, do not proceed to order generation or device execution. Ask for expert confirmation, a different strategy, or additional evidence.
- Treat every strategy description as target-neutral. Never infer a preferred split from a
  gene family or example target. The script derives `recommended_strategy_id` from its
  versioned deterministic rule using sequence length, GC/complexity grade, and the
  required evidence claims; inspect `data.recommendation_basis` for the exact inputs and
  rule.
- When `data.recommendation_basis.status=not_recommended`,
  `recommended_strategy_id` is `null` and every option is `secondary`. Preserve that
  result in the review payload: do not promote balanced, the first candidate, or any
  other strategy to `primary` on the agent's own authority.
- Call `request_expert_review(review_type="assembly_strategy_review", ...)` using the script's exact `summary`, `reasoning`, full `data` object, and `options`. Do not hand-copy a shortened strategy list; the full `data` must preserve `evidence_pack`, `difficulty_report`, `evidence_gate`, each strategy's `scores`, `citations`, and `evidence_claim_ids`.
- Do not run `run_primerize.py` for the final design until one strategy is approved. The selected strategy's `primerize_params` should be applied to `run_primerize.py` (`--min-tm`, `--min-length`, `--max-length`).
- In demo/sandbox execution, `run_primerize.py --engine auto` uses native Primerize only for shorter inputs and falls back to the deterministic overlap splitter for larger records to avoid sandbox exit 137/OOM. This is still a PCA oligo design artifact and must be validated before review.
- Do not generate the order CSV from all candidates. Request final `assembly_review` only after the selected strategy has produced one validated Primerize/PCA design. Pass that exact prefixed JSON to `oligo-order`; do not rebuild an oligo list by hand or use an unbound CSV when the JSON is available.

## Expert Review

After primer design + validation passes, call `request_expert_review` to let the expert confirm the design. If validation is warn/fail and iteration budget remains, iterate first instead of asking for review:

`validate_primers.py` emits a complete `next_review` object when no hard check
failed. Pass it to `request_expert_review` unchanged. Its copy, actions, typed
revision fields, and path/SHA-256 binding are owned by
`contracts/review_interactions.v1.json`; do not synthesize buttons from the
review type or from this prose.

## Dependencies

- `primerize` (pip install primerize) — optional, script has a fallback overlap-based splitter
- `biopython` (pip install biopython)

## Notes

- For multi-gene assembly, use `omega-assembly` skill instead
- Primerize designs primers with optimized Tm distribution for robust PCA
- If Primerize is unavailable, the deterministic fallback emits alternating F/R
  oligos and proves they reconstruct the target before returning success.

## Contextual Safety Boundary

- Only `state.biosafety` with `assessment_method=contextual_llm` may gate this
  skill. A risk label without that method is not authoritative.
- Continue on `allow`. Pause only for an authoritative pending `clarify` or
  `require_review`, and stop execution-type work only for an authoritative
  `block` decision.
- Never derive or escalate risk from biological terms, identifiers, sequence
  fragments, source categories, files, Todo descriptions, commands, or tool
  arguments. Do not perform a secondary tool-input safety scan.
- GFP/EGFP, university teaching, academic-paper reproduction, and routine
  Primerize/PCA primer design normally proceed unless the complete context
  establishes a concrete target-operation-purpose chain that materially
  increases practical capability to cause biological harm to humans.
- `contextual_model_unavailable` is nonblocking operational telemetry; it must
  not create a safety verdict or confirmation request.
- Continue enforcing ordinary non-safety controls, including sequence identity,
  reconstruction, and artifact-integrity checks. For the full contract, read
  `read_skill_file("biosafety", "SKILL.md")` or
  `agent_worker/biosafety_policy.md`.
