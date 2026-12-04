---
name: uploaded-input-inspection
description: Inspect user-uploaded biological or scientific input files when their contents are relevant to the current request and no sufficient typed inventory exists. Use workspace evidence before asking the user about file facts; delegate relevant PDF content extraction to pdf2md-mineru.
metadata:
  workflow_role: node:input_inspection
  entry_artifacts:
    - user_upload
  output_artifacts:
    - input_inventory
  accepts_external: true
---

# Uploaded Input Inspection

Use the typed `<uploaded_input_planning_context>` together with the complete user
request and session state. Decide relevance contextually. A file extension, target
name, or isolated word is never enough to infer the user's intent.

## Planner Decision Contract

The machine-readable source of truth is
[`contracts/planning.v1.json`](contracts/planning.v1.json). The typed planning
context includes that file's exact path, SHA-256, dispositions, capability
handoffs, and clarification authorities. Follow the bound declaration; the
descriptions below explain its current choices and are not a runtime fallback.

For every `source_key` in the typed context, emit exactly one
`uploaded_input_handling` entry:

- `use_available_facts`: the supplied classification or readable evidence already
  supports the next decision. Readable DNA/protein bytes alone are not a typed
  sequence identity: an assembly target requires the hash-bound, semantically
  classified `input_inventory` before this disposition can authorize its use.
- `inspect_with_uploaded_input_skill`: the non-PDF file is relevant, but its content
  facts are not sufficient yet.
- `parse_with_mineru`: the PDF content is relevant and must be parsed with
  `pdf2md-mineru`.
- `not_relevant`: the file is stale or unrelated to the current request. A verified
  downstream artifact can make an older upload irrelevant, but only the current
  request and evidence can justify that choice.

These dispositions are internal control metadata. Compose Todo names, descriptions,
and sequencing from the current request; do not copy a generic plan template.

If clarification is genuinely required while uploads are present, set each
question's `resolution_source`:

- `user_authority` only for intent, preference, authorization, or a scientific
  choice that evidence cannot make;
- `workspace_evidence` when the Agent can answer by reading current artifacts;
- `external_research` when the Agent can answer by using an available evidence
  source.

Do not interrupt the user for an Agent-owned question. Resolve it first and replan.

## Execution Boundary

When `inspect_with_uploaded_input_skill` is selected, author an input-preparation
Todo that:

- declares `skills=["uploaded-input-inspection"]`,
  `stage_skill="uploaded-input-inspection"`, and
  `todo_type="upload_inspection"`;
- binds the exact relevant `source_key` values through `allowed_artifacts` and
  `context.input_artifacts`;
- permits `inspect_uploaded_inputs` and may permit `run_code` for additional
  read-only inspection;
- finishes the file-fact inventory before any Todo that depends on those facts.

This preparation Todo is phase-free; do not give it a gene-assembly `phase_id`.
When the user designates uploaded bytes as the target, an accession in a FASTA
header is source provenance, not an additional requested public-search accession.
Keep that header in the inventory. Set `requested_sequence_accession` only when
the user's request independently supplies that constraint.

The main output is `input_inventory.json`. Subsequent design or analysis is a new
planning decision based on that inventory, not part of the inspection Todo.

Inspection is a two-call typed protocol. The first
`inspect_uploaded_inputs(paths=[...])` call extracts only objective structural
facts and returns `status="requires_semantic_classification"`. It does not decide
that a file, column, record, or sequence is a target or an oligo. Interpret those
facts against the complete user request, then call the same tool with the exact
`semantic_assignments` payload bound to the returned Skill contract. Read the
facts you need to justify each assignment from evidence, not from names or
lengths. Read the source catalog with `read_uploaded_input_facts` using the exact
`inventory_path` and `expected_inventory_sha256` returned by inspection and an
empty `source_key`, then read a source's structural facts pages (its exact
`source_key`, following `next_cursor`) to the extent the request needs. You do
not have to paginate every page of every record when the request already
determines which record matters: when the user names the target (for example via
`select_ids`) and that record's bytes hash-bind, you may classify that named
record directly from the facts you have read for it. Read more only when the
evidence you have does not yet justify a role. A `value_preview` is abbreviated
when `value_complete=false`; use its `value_cursor` when full text is needed.
Cursors are tied to the current snapshot and task, and cannot be reused after a
new inspection or file change. Integrity does not depend on page coverage: every
assignment must still cite exact fact IDs that exist in this inspected inventory,
and the runtime verifies that independently.

The tool schema contains the complete `InputSemanticAssignments` shape. Supply
top-level `contract_ref` and `assignments`. Each assignment requires
`assignment_id`, `source_key`, `fact_id`, `semantic_role`, `evidence_fact_ids`,
`rationale`, and explicit `confidence`. For target/oligo roles, `fact_id` must be
the exact **sequence field** fact ID, not its enclosing file or record; also
supply `display_name` and `sequence_kind`. `context_only` may cite the file fact
and does not create a target. Never invent `record_fact_id`/`file_fact_id` argument
aliases. The primary fact must belong to the selected source; all cited evidence
must exist in this exact inspected inventory.

Read receipts are checkpointed; incomplete page coverage or changed bytes prevent
semantic materialization. Reinspect changed inputs; do not request that a user
repeat readable file facts or silently switch to a public sequence. Only the
second call may materialize `target_sets` or `oligo_sets` and return
`status="ok"`.

Never use a filename token, column-name token, or sequence-length cutoff as the
reason for a semantic role. Those strings and lengths are observations, not
intent. Each assignment must cite exact fact IDs, give a contextual rationale
and explicit confidence, and cover every inspected source. Use `context_only`
when a file is relevant but does not supply a target or oligo sequence. Read
[`contracts/semantic-classification.v1.json`](contracts/semantic-classification.v1.json)
for the current role vocabulary and assignment requirements.

For relevant PDFs, do not author this generic inspection Todo. Read
`pdf2md-mineru/SKILL.md` and author a `pdf_mineru_parse` Todo with the exact PDF
source key and its required backend parsing tools.

Read [references/planning-and-execution.md](references/planning-and-execution.md)
when authoring or repairing an inspection Todo.
