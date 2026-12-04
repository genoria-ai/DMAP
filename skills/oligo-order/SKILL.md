---
name: oligo-order
description: "Generate oligo order files (CSV/Excel) and a hash-bound design report/handoff from one explicitly selected primer design. Use for the final gene-assembly ordering step, vendor CSV/XLSX output, or purchase review. Preserves oligo amount semantics and refuses a ready handoff when host, upstream provenance, or the exact error-correction assessment is unresolved."
---

# Oligo Order Generation Skill

Generate oligo order files and a complete **design report package** for the gene assembly workflow.

**Output package** (per run):

- `oligo_order.csv` / `oligo_order.xlsx` — vendor order file
- `design_packages/{gene_slug}_{primer_hash}/design_report.md` — target-specific,
  human-readable full design report (project summary, sequence info, primer
  design, oligo handling SOP, PCA protocol reference)
- `design_packages/{gene_slug}_{primer_hash}/design_handoff.json` — immutable,
  target-specific machine-readable handoff for the next Planner phase,
  emitted only when required provenance, expression host, and the exact
  target/primer-bound error-correction assessment are resolved

Root-level `design_report.md` and `design_handoff.json` are compatibility
mirrors for legacy download consumers. They are mutable aliases and must never
be used as review identity or automation-entry authority; use the exact
path+SHA from `output_artifacts` with `role=design_handoff`.

## When to Use

- After assembly design (PCA or OMEGA) produces an oligo list
- Final step in gene assembly workflow
- User asks to generate an order/purchase file for oligonucleotides

## Script Usage

```bash
# Standard usage — always pass --workspace so provenance paths can be verified
python /home/user/skills/oligo-order/scripts/generate_order.py \
  --input /path/to/oligo_design.json \
  --output /path/to/oligo_order.csv \
  --format csv \
  --error-correction-plan /path/to/error_correction/target/correction_plan.json \
  --workspace /home/user/bucket

# XLSX variant
python /home/user/skills/oligo-order/scripts/generate_order.py \
  --input /path/to/oligo_order.csv \
  --output /path/to/oligo_order.xlsx \
  --format xlsx \
  --amount-nmol 25 \
  --purification STD \
  --workspace /home/user/bucket
```

**Important**: Always provide `--workspace`, and pass the exact approved prefixed
`{gene}_primer_design.json` as `--input`. The script recomputes
`primer_set_sha256` and dispatches sequence semantics only by the declared
Primerize schema and vector-junction binding mode:

- `primerize_pca.v1` + `vector_homology_junction.v1/terminal_tails` reconstructs
  the optimized core from verified `annealing_sequence` fields and preserves
  legacy 5' homology-tail ordering.
- `primerize_pca.v2` + `vector_homology_junction.v2/target_encoded` reconstructs
  and hashes the complete physical `left arm + core insert + right arm` target.
  It rejects non-empty `five_prime_tail` fields and separately verifies the
  declared core interval and core hash.

The script stops on any schema/mode, hash, length, interval, or orientation
conflict. Its
`provenance.optimization_report` (and, when present, sequence identity,
approval receipt, and vector-homology junction) must carry explicit `path` +
`sha256` pointers inside the workspace. Do not select upstream artifacts by
workspace glob or rebuild an approved set by hand.

A downstream-ready handoff requires the sequence identity itself; an
optimization report without a hash-bound V3 identity is draft-only. An
approved identity also requires its verified approval receipt. The selected
Primerize artifact must declare `success=true`, verified `input_binding`, and a
verified target reconstruction; missing fields cannot be inferred from the
oligo rows.

For v2, the handoff retains both identities under `sequence_targets`:
`assembly_target` is the physical PCA/error-correction product and
`core_insert` is the approved optimized biological sequence. Compatibility
fields `target_sequence_sha256` and `gene_length_bp` continue to alias the
physical target; they must not replace or overwrite the separate core binding.

The handoff also requires one `error_correction_plan.v1` produced from the
exact selected primer design. Pass its workspace-local path through
`--error-correction-plan`. For compatibility, the primer design may instead
carry an explicit `provenance.error_correction_plan={path,sha256}` pointer. If
both are present, they must identify the same file and hash. Never locate a
correction plan through a workspace glob or a generic filename.

### Arguments

| Argument          | Required | Default    | Description                                           |
| ----------------- | -------- | ---------- | ----------------------------------------------------- |
| `--input`         | Yes      | -          | Input JSON or CSV file with oligo data                |
| `--output`        | Yes      | -          | Output file path (.csv or .xlsx)                      |
| `--format`        | No       | `csv`      | Output format: `csv` or `xlsx`                        |
| `--amount-nmol`   | No       | `25`       | Tube-label synthesis amount in nmol                   |
| `--concentration` | No       | -          | Deprecated compatibility alias for `--amount-nmol`   |
| `--purification`  | No       | `STD`      | Purification method (STD, HPLC, PAGE)                 |
| `--scale`         | No       | `25nm`     | Synthesis scale                                       |
| `--workspace`     | No       | output dir | Workspace directory to collect upstream context files |
| `--error-correction-plan` | For ready handoff | - | Exact hash-bound `error_correction_plan.v1` path |

### Output Format (JSON stdout)

```json
{
  "status": "success",
  "output_file": "/path/to/oligo_order.csv",
  "format": "csv",
  "oligo_count": 46,
  "total_bases": 1467,
  "primer_set_sha256": "sha256:...",
  "order_sequence_list_sha256": "sha256:...",
  "target_sequence_sha256": "sha256:...",
  "sequence_scope": "physical_assembly_target",
  "assembly_target": {
    "scope": "expected_post_pcr_insert",
    "encoding_mode": "target_encoded_homology",
    "length_bp": 757,
    "sequence_sha256": "sha256:..."
  },
  "core_insert": {
    "length_bp": 717,
    "sequence_sha256": "sha256:...",
    "target_start_0_based": 20,
    "target_end_0_based": 737
  },
  "order_file_sha256": "sha256:...",
  "amount_nmol": 25,
  "handoff_ready": true,
  "readiness": {
    "order_package_ready": true,
    "order_approved": false,
    "order_submitted": false,
    "oligos_available": false,
    "protocol_entry_ready": false
  },
  "automation_readiness": {
    "ready_for_automation": false,
    "blockers": ["gene_only_automation_protocol_not_supported"]
  },
  "protocol_entry_validation": {
    "status": "not_applicable",
    "blockers": []
  },
  "error_correction": {
    "status": "verified",
    "assessed": true,
    "decision": "not_required",
    "recommended": false,
    "rounds": 0,
    "round_assessment": {
      "assessed_rounds": 0,
      "executable_rounds": 0,
      "productized_round_limit": 1,
      "execution_cap_applied": false,
      "additional_rounds_not_executed": 0,
      "residual_risk_review_required": false,
      "disposition": "none"
    },
    "artifact": {
      "path": "error_correction/egfp/correction_plan.json",
      "sha256": "sha256:..."
    }
  },
  "primer_set_binding": {"status": "verified"},
  "columns": [
    "Name",
    "Sequence",
    "Length",
    "Tm",
    "GC%",
    "Scale",
    "Purification",
    "Amount(nmol)"
  ],
  "summary": {
    "min_length": 27,
    "max_length": 32,
    "avg_length": 31.9,
    "total_oligos": 46,
    "total_bases": 1467,
    "estimated_cost_cny": 440.1,
    "min_tm": 60.2,
    "max_tm": 65.8
  },
  "report_files": {
    "design_report": "/path/to/design_report.md",
    "design_handoff": "/path/to/design_handoff.json"
  }
}
```

## Validation (Post-Execution)

After running `generate_order.py`, execute the validation script:

```bash
python /home/user/skills/oligo-order/scripts/validate_order.py \
  --input /path/to/order.csv \
  --order-sequence-list-sha256 "sha256:<value from generation>"
```

**Validation checks**: valid_bases_only, no_duplicate_sequences, name_format,
count_range, csv_columns_complete, cost_estimate, and (when supplied)
order_sequence_list_identity. The validator always emits the observed semantic
sequence-list hash.

**Flow:**

1. Run `error-correction` against the exact primer JSON and retain its output path.
2. Generate with `--workspace` and exact `--error-correction-plan` → validate → all pass → `request_expert_review`.
3. Generate → validate → warn/fail/error → fix input or regenerate while `dbtl_iteration_policy.remaining_iterations > 0`.
4. Request expert review only after pass, user-owned missing input, no reasonable fix path, or iteration budget exhaustion.

The order CSV can still be emitted when scientific context is incomplete, but
`design_handoff.json` is ready only when the selected primer JSON points to a
hash-verified optimization report whose output hash equals the reconstructed
core identity (the explicit `core_insert` for v2), whose expression host is
explicit, and whose `assembly_method` or
`strategy` explicitly identifies a supported method (`PCA` or `OMEGA`). Never
default a missing/unknown method to PCA: emit the order file but block the
downstream handoff. Never infer the host (including
`E. coli`) from a tool default, filename, or another JSON in the workspace.
Global workspace scans are non-authoritative hints and must not populate a
ready handoff.

The same ready-handoff rule applies to error correction. A missing assessment,
an inferred binding, a mismatched target/primer-set hash, inconsistent
`decision`/`recommended`/executable `rounds`, an invalid assessed-versus-
executable round disclosure, or a path outside the workspace must fail closed.
A missing plan may still yield a draft CSV/report, but it must return
`status=requires_input`, `handoff_ready=false`, and no new
`design_handoff.json`. A conflicting plan is an error and must be rejected
before writing the order file.

`handoff_ready` remains a compatibility alias for
`readiness.order_package_ready`; it does **not** mean that an order was
approved, submitted, synthesized, delivered, or available at the bench.
Generated handoffs use `workflow_stage=order_package_ready`. Automation entry
is expressed separately by `automation_readiness.ready_for_automation`, and is
true only for explicit `assembly_mode=vector_cloning` with a supported
correction decision and zero unresolved findings from the exact downstream
`design-to-protocol` parameter-manifest builder. Supported decisions are the
hash-bound no-correction branch (`recommended=false`, `rounds=0`) and the
reviewed one-round T7E1 branch (`recommended=true`, `rounds=1`,
`t7e1_correction_protocol.v1`). An automatic two-round risk assessment may use
the latter only when the hash-bound plan explicitly discloses the single
additional round as not executed and requires residual-fidelity-risk review.
Verified-looking vector or correction pointers
alone are insufficient. The generator records the detailed result in
`protocol_entry_validation`; gene-only PCA and multi-round correction plans do
not enter the vector-cloning AlphaTool protocol. An explicit executable
multi-round request is never silently converted to one round.

In `design_report.md`, keep ordered oligo bases separate from assembled-product
length. The gel band and extension-time reference must use the reconstructed
core length (or the verified post-PCR insert length when vector tails are
present), never the sum of overlapping ordered oligo lengths.

Sequence identity fields are different: the exact primer design's `gene_length`,
`sequence_checksum`, and `primer_set_sha256` bind what is being purchased. The
independent `order_sequence_list_sha256` hashes the ordered Name/Sequence rows;
`order_file_sha256` hashes serialized file bytes and is not a substitute. They
override metadata guesses. Never derive `gene_length_bp` as
`protein_length * 3`; that is only an estimate and may disagree with the real
CDS/optimized design. `design_handoff.json` carries the target hash, primer-set
hash, ordered sequence-list hash, binding status, and order-file hash for
downstream consumers.

When Primerize added vector homology tails, order the full `sequence` values,
but reconstruct the identity-bound core from `annealing_sequence`. Verify
`five_prime_tail`, terminal primer names and hashes, full `primer_set_sha256`,
and `provenance.vector_homology_junction`. Copy only that verified pointer into
`design_handoff.vector.homology_junction_artifact`; if absent, keep vector
status `unresolved` and never guess a backbone.

## Expert Review

After order generation + validation passes, call `request_expert_review` for final confirmation. If validation is warn/fail and iteration budget remains, iterate first instead of asking for review.
Include `report_files` in `data` so the frontend can surface the download links.
**Also include `report_preview`** — read the generated `design_report.md` file content (first ~3000 chars) and include it as a string for inline preview:

`validate_order.py` emits a complete `next_review` object when no hard check
failed. Enrich only its scientific `data` with the exact generated report files,
preview, and `automation_readiness` evidence, while preserving the emitted
review contract fields and actions unchanged. The visible copy and controls are
owned by `contracts/review_interactions.v1.json`; approval confirms the file
package and never implies vendor submission.

**How to get `report_preview`**: After `generate_order.py` finishes, read the design report file using `run_command("cat {workspace}/design_report.md | head -c 3000")` and include the output as `report_preview`.

This is the final design/order-package step. The expert reviews the generated
file; generation or preview approval is not evidence that a vendor order was
submitted or fulfilled. `design_report.md` and `design_handoff.json` are
generated automatically by the script; you do NOT need to create them separately.

## Input Format

The script accepts two input formats:

### JSON (from run_primerize.py / run_omega.py)

```json
{
  "gene_id": "...",
  "gene_length": 720,
  "sequence_checksum": "sha256:...",
  "primer_set_sha256": "sha256:...",
  "primers": [
    { "name": "...-1F", "direction": "F", "target_start": 0, "target_end": 45, "sequence": "...", "length": 45, "tm": 62.1, "gc": 0.49 }
  ]
}
```

or

```json
{
  "oligos": [
    { "name": "...", "sequence": "...", "length": 45, "tm": 62.1, "gc": 0.49 }
  ]
}
```

### CSV (from OMEGA oligo_order.csv)

CSV with columns: name, sequence, length, tm, gc. CSV is a legacy compatibility
input and cannot prove target reconstruction by itself; when an approved Primerize
JSON exists, use that JSON instead.

## Dependencies

- `openpyxl` (pip install openpyxl) — only needed for xlsx output
- No other dependencies required

## Contextual Safety Boundary

- Only `state.biosafety` with `assessment_method=contextual_llm` may gate this
  skill. A risk label without that method is not authoritative.
- Continue on `allow`. Pause only for an authoritative pending `clarify` or
  `require_review`, and stop execution-type work only for an authoritative
  `block` decision.
- Never derive or escalate risk from biological terms, identifiers, sequence
  fragments, source categories, files, Todo descriptions, commands, or tool
  arguments. Do not perform a secondary tool-input safety scan.
- GFP/EGFP, university teaching, academic-paper reproduction, and routine oligo
  order-file preparation normally proceed unless the complete context
  establishes a concrete target-operation-purpose chain that materially
  increases practical capability to cause biological harm to humans.
- `contextual_model_unavailable` is nonblocking operational telemetry; it must
  not create a safety verdict or confirmation request.
- Continue enforcing ordinary non-safety controls, including artifact integrity
  and explicit order review. For the full contract, read
  `read_skill_file("biosafety", "SKILL.md")` or
  `agent_worker/biosafety_policy.md`.
