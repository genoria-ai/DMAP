# Planning and execution guidance

This reference preserves useful behavior from the former runtime-generated upload
Todo without making it a universal plan template.

## Useful file facts

Inspect the content rather than inferring it from the filename. Depending on the
format and request, useful facts can include:

- format, encoding, parser confidence, and read errors;
- FASTA headers, record count, sequence kind, observed lengths, and truncation;
- table sheets, columns, row groups, target labels, and oligo-set boundaries;
- multiple candidate targets and the evidence that distinguishes them;
- warnings or uncertainties that materially affect downstream work.

`inspect_uploaded_inputs(paths=[...])` is the normal deterministic entry point.
Its first result is a typed structural inventory. Read its exact record, field,
column, alphabet, and length facts, then submit contextual semantic assignments
through the same tool. The assignments must include the path-plus-SHA contract
reference returned by the first call. The second call writes the final typed
`input_inventory.json`. `run_code` is optional and must be read-only: it may
inspect the selected uploads or inventory, but it must not read skill files,
write downstream design artifacts, or invoke a later-stage compiler.

The semantic assignment is an Agent decision, not a parser shortcut. Exact
headers, column names, filenames, lengths, and alphabet summaries may be cited as
facts, but none of them alone determines `target_sequence` or `oligo_sequence`.
Use the full request, relationships among records, and any available scientific
context. If no sequence role is warranted, assign `context_only` rather than
inventing a downstream target.

## Boundaries

- Keep this Todo limited to input facts. Do not generate a manual SOP, device SOP,
  order file, AlphaTool script, `output_protocol.json`, or other downstream output.
- Do not request expert review merely to inventory readable files.
- If several files are relevant, inspect them together when that preserves their
  relationships. If evidence still leaves a real user-owned choice, present the
  candidates and differences after inspection.
- If a file is unreadable or malformed, report the exact source and parser evidence.
  Ask for re-upload or correction only after the Agent has exhausted the available
  read path.
- If the current request starts from a verified downstream handoff and older uploads
  are not relevant, mark them `not_relevant`; do not create an inspection detour.

## PDF delegation

PDF content is a separate capability boundary. When PDF content is relevant, use
`pdf2md-mineru` and its backend tools. Never switch to a local PDF parser, ask the
user to paste an already uploaded PDF, or summarize content that has not been read
from a completed parse bundle.
