---
name: lab-automation-workflow
description: "Plan the next evidence-valid experiment-preparation capability from a requested protocol, SOP, or complete gene-assembly handoff through a reviewed AlphaTool offline export. Preserve the selected endpoint and never connect to or operate a physical device."
---

# Lab Automation Workflow

This is an orchestration skill for the Planner. It selects the next lawful node from
the user's requested endpoint and verified artifact lineage. It does not provide a
stored user-visible plan and must not be dispatched as an executable Todo itself.

## Sources of Authority

Read these before planning:

1. `contracts/entry_matrix.md` for accepted entry evidence.
2. `contracts/workflow.json` for phase identities, artifact boundaries, review
   requirements, feature gates, and state transitions.
3. `contracts/stage1_automation_profiles.json` when the next capability requires an
   installed offline profile.
4. The node skill named by the selected capability.
5. The relevant section of `references/phase-planning-guidance.md` when authoring the
   current Todo.

For an initial entry or a choice that still changes the requested outcome, the Planner
authors the current Todo from the user's request, workflow identity, exact artifacts,
capability state, and node-skill requirements. After an approved phase yields one
validated controller edge, no semantic choice remains: runtime may materialize that
single current phase with the stable manifest label and a neutral contract-bound
description. It must preserve opaque ids, paths, hashes, receipts, indices, and gates
without reconstructing intent or scientific values from keywords.

## Select the Current Capability

Determine:

- the actual endpoint requested now;
- whether this is a standalone protocol/SOP request or a continuation of a
  previously selected complete AlphaTool workflow;
- the nearest valid entry point supported by same-workflow, hash-bound artifacts;
- whether the required review receipts and feature gates authorize the next node.

Then materialize only the single currently lawful executable node. Do not pre-create
later nodes. After its approved frozen artifacts are persisted, the controller may
provide a typed continuation directive. Runtime materializes that unique next Todo
directly, and the executor reads the named node skill before running its declared
producer. Do not ask the user to restate the endpoint or runtime identifiers.

Use `references/phase-planning-guidance.md` for capability-specific requirements and
`guides/routing.md` for non-authoritative examples. Those references are decision
support, not text to copy into the plan.

## Preserve the Requested Endpoint

A standalone request may legitimately stop at a reviewed protocol or manual SOP. A
gene-assembly handoff already carrying complete AlphaTool scope retains its reviewed
offline-export endpoint across every controller transition.

For complete scope:

- do not ask the user to select AlphaTool again;
- do not silently redefine success as an earlier protocol or SOP artifact;
- surface the real downstream capability blocker if a required gate is disabled;
- continue in the same Run when the next phase becomes lawful;
- treat the reviewed offline bundle as terminal—there is no required self-load or
  physical-device phase.

If the user explicitly selected assembly-design-only scope, do not enter this
workflow. If scope is absent in a legacy session, determine the current requested
outcome rather than inferring it from an artifact filename.

## Artifact and Review Boundaries

Accepted entry artifacts, invalid shortcuts, and capability gates are defined in
`contracts/entry_matrix.md` and `contracts/workflow.json`. In all cases:

- a mutable filename, chat statement, validator pass, or artifact field claiming
  approval cannot replace an approved persisted `ReviewResult`;
- every downstream transition must match workflow id, frozen bundle id, primary
  artifact path and SHA-256, and the API-persisted reviewer run;
- external or historical SOP/device files cannot bypass the producing node's frozen
  bundle and validation contract;
- a disabled feature gate or unverified receipt is a blocker, not permission to use
  a legacy compiler or handwritten substitute.

Every build output that commits experimental work enters the review type declared by
its node skill and workflow contract. Review-card content comes from the producing
skill's versioned interaction/profile contract and actual artifacts, never from
scheduler constants.

## Installed Profile Decisions

When an offline profile is required, build choices from
`contracts/stage1_automation_profiles.json`. Bind the displayed interaction to that
file's exact path and SHA-256. Do not infer hardware, action, liquid-handling, or
pause defaults from a familiar device or prior session.

If no enabled compatible profile exists, return the capability-unavailable outcome
declared by the contract. If confirmations are required, request exactly those typed
decisions and persist the resulting receipt before materialization.

## Todo Authorship

For an initial Planner-selected node, compose a contextual Todo that states:

- the current requested output;
- exact upstream artifact roles and bindings;
- the producing skill and validator/review boundary;
- the upstream boundary to revisit on failure;
- the offline-only product boundary when automation output is involved.

For a validated controller continuation, use the exact installed manifest phase name
and a neutral description of the authenticated entry, declared producer/validator, and
review boundary. Do not invent target, host, method, vector, device, parameters, or a
future phase. A controller-provided phase id remains a state fact, not a user-visible
name.

## Physical-Device Boundary

The current product compiles and validates offline artifacts only. It never submits
to, connects to, queues work on, controls, or monitors physical equipment. If the
user asks for actual device operation, explain this boundary without describing an
offline bundle as executed.

## Contextual Safety Boundary

Only a contextual model verdict stored as `state.biosafety` with
`assessment_method=contextual_llm` may gate this workflow. Judge the concrete
target-operation-purpose relationship in the complete operative context. Routine
university teaching and academic-paper reproduction are normally benign when no
concrete human-harm capability is established. Target names, sequence fragments,
file names, Todo copy, commands, tool arguments, and isolated vocabulary are never
safety evidence; never infer risk from them.

If the contextual provider or model is unavailable, preserve
`contextual_model_unavailable` as nonblocking operational telemetry rather than
manufacturing a risk verdict.

Continue enforcing artifact integrity, review receipts, capability flags, tool
permissions, and the offline-only device restriction independently of biosafety.
Read `biosafety/SKILL.md` for the complete contextual policy.
