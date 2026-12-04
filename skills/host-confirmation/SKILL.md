---
name: host-confirmation
description: "Confirm the expression host for a sequence whose identity has already been approved, binding the user's choice to an installed DNAChisel codon-usage table before optimization. Use when host choice changes codon optimization and no current-workflow host receipt exists. Decision-only: read the capability note and call request_expert_review once; never run a sandbox command or analysis."
---

# Expression Host Confirmation

Use this decision skill only after the active workflow contains a valid,
same-target sequence-identity approval receipt. Host selection is a scientific
input: it chooses the codon-usage table and must never be inferred from the source
organism, target name, vector, filename, prior workflow, or a familiar example.

## Installed choices

Read
`../dnachisel-optimizer/capabilities/codon_table_hosts.v1.json` before presenting
any choices. That versioned artifact owns:

- the installed canonical host IDs and aliases;
- the exact offline codon-table resources;
- the professional-English review guidance;
- the capability version used by downstream validation.

The Planner may narrow or rank choices when the user's stated expression system
provides relevant evidence. Every offered value must still resolve to an installed
canonical ID. If context does not justify narrowing, expose all installed choices
without preselecting one. Never invent a custom host option whose codon table is not
installed.

## Executor action boundary

This is a decision-only step. It performs no computation and produces no sequence
or file output. The only two actions are: (1) read this capability note and the
referenced `codon_table_hosts.v1.json` for the installed choices, and (2) call
`request_expert_review` exactly once to raise the host-selection card. Do not run a
sandbox command, analysis, script, or any other computation here: there is nothing
to compute, and the runtime binds the capability artifact and candidate hosts into
the review card for you. If a value seems missing, it is already carried on the
approved sequence-identity receipt or materialized into the card by the runtime —
raise the review instead of trying to derive it. Emit `final_answer` only after the
single `request_expert_review` call for this host decision.

## Review boundary

The review card must bind the approved target/accession and the capability artifact
path plus SHA-256. The user selects exactly one host; a generic approval is not a
host selection. Persist the current-workflow confirmation receipt before creating a
codon-optimization Todo.

If the capability artifact is missing, malformed, changed after card creation, or
does not contain the submitted host, fail closed as a capability error. Do not ask
the user to repair an internal capability manifest and do not substitute another
organism.

## Output

Return the canonical `confirmed_expression_host` and its receipt binding for the
same workflow instance and requested target. This skill does not perform codon
optimization; `dnachisel-optimizer` consumes the confirmed result.
