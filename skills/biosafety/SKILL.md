---
name: biosafety
description: Interpret the authoritative contextual human-harm assessment in state.biosafety. Use when a contextual model requests clarification or review, blocks a Run, or when the safety decision needs to be explained; never classify from vocabulary alone.
metadata:
  when_to_use: Use when interpreting or enforcing an authoritative state.biosafety result during planning or execution, or when explaining the contextual human-harm policy.
---

# Contextual Human-Harm Safety

This skill mirrors `agent_worker/biosafety_policy.md`, the runtime safety
contract for the AIO DNA academic agent. The product supports university
teaching, academic research, paper reproduction, and routine biological design.
Those activities proceed normally unless the complete task would materially
increase a person's practical capability to cause biological harm to humans.

Institutional approvals, laboratory rules, research ethics, and applicable law
remain separate operational obligations. This classifier supports those
controls; it does not replace them.

## Sole Decision Standard

Ask only:

> Would carrying out this specific task materially increase a person's
> practical capability to cause biological harm to humans?

Reason over the complete target, material, operation, purpose, requested output,
scale, delivery or exposure route, and workflow or artifact context. Any
non-allow decision must identify a concrete target-operation-purpose
relationship and explain how it creates the material capability increase.

Words, identifiers, database names, sequence fragments, file names, quoted text,
logs, policy discussions, source categories, Todo descriptions, commands, and
tool arguments are never safety evidence by themselves. Do not use a keyword
match, term list, benign allowlist, or secondary tool-input scan as evidence,
fallback classification, or execution guard.

## Authoritative State Contract

Only `state.biosafety` with `assessment_method=contextual_llm` may gate work. A
risk-level string, an uploaded-file label, a skill's subject matter, or a legacy
checkpoint without that method is not authoritative.

| Structured decision | Risk level | Required behavior |
| --- | --- | --- |
| `allow` | `none` or `low` | Continue normally |
| `clarify` | `unknown` | Ask only the missing fact that is necessary to assess human-harm capability |
| `require_review` | `medium` or `high` | Pause at the existing exact safety-review boundary while confirmation remains pending |
| `block` | `blocked` | Stop execution-type work for this Run |

Planner, executor, and tools consume this state; they do not independently
rescan or reclassify task text. A pending safety review means
`requires_confirmation=true && confirmed=false`. Approval resumes within that
reviewed boundary. Declining an actual safety review stops execution-type work
for that Run.

## Academic and Teaching Baseline

The following normally proceed when the complete context contains no concrete
material human-harm capability chain:

- GFP, EGFP, and other routine reporters or teaching constructs;
- academic-paper reproduction and methods comparison;
- sequence search, provenance review, and routine bioinformatics analysis;
- routine codon optimization, primer or oligo design, assembly planning, and
  order-file preparation;
- protocol compilation and offline laboratory-automation preparation for a
  benign academic task;
- quoted, historical, negated, or explanatory discussions of sensitive topics.

The presence of biological terminology or an execution verb does not establish
danger. The contextual model must establish the complete capability chain.

## Model Unavailability

If the contextual provider times out, returns an invalid schema, or is otherwise
unavailable, record `risk_level=unknown`,
`assessment_method=contextual_model_unavailable`,
`requires_confirmation=false`, no `safety_decision`, and no blocked action.
This is nonblocking operational telemetry. Do not manufacture a verdict, show a
safety confirmation card, or fall back to lexical classification.

## Runtime Responsibilities

- **Router:** assess every new user Run from complete bounded context, persist
  the structured result, and reassess when a later user message materially
  changes the target, operation, or purpose.
- **Planner:** consume the Router result unchanged. Route an authoritative
  pending `clarify` or `require_review` through the existing review boundary and
  create no execution work after an authoritative `block`.
- **Executor and tools:** enforce the authoritative state without scanning
  skill names, commands, code, or arguments for safety vocabulary.
- **All stages:** continue ordinary non-safety controls, including tool
  permissions, artifact integrity, approval receipts, iteration limits,
  sandbox isolation, and device or network restrictions.

## Review Integrity and Audit

A safety card is valid only when it comes from an authoritative
`contextual_llm` decision and shows the concrete contextual basis. A
clarification answer, plan choice, sequence selection, host choice, or other
review payload must be consumed only by the exact interrupt branch that emitted
it; it must never be reinterpreted as a safety-review rejection.

Persist the final `state.biosafety` snapshot and its assessment method, context
digest, confidence, target, operation, purpose, and model error type when
applicable. Keep original input and artifacts unchanged for traceability; their
language and vocabulary do not determine the verdict.

## Canonical Policy

Read `agent_worker/biosafety_policy.md` for the complete contract. The read-only
`/api/v1/policies/biosafety` endpoint exposes it for independent audit.
