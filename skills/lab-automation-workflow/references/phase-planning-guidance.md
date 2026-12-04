# Phase Planning Guidance

Read the section for the single phase selected from the user's requested endpoint
and the verified artifact inventory. This document supplies requirements and
decision criteria; it is not a plan to copy verbatim. Compose the Todo name and
description for the current session, target, artifacts, and constraints.

## Experiment protocol compilation

- Capability: `design-to-protocol`
- Start only from a verified `design_handoff`.
- Compile the design into a reviewable experiment protocol using the production
  compiler and validator described by the node skill.
- Freeze the protocol artifacts and request `protocol_review` before continuation.
- Do not create device-SOP, AlphaTool, or runtime-execution outputs in this phase.

## Manual SOP generation

- Capability: `protocol-to-manual-sop`
- Start only from the verified protocol, experiment context, and parameter
  manifest required by the node skill.
- Produce a lab-readable manual SOP, validate it, freeze its bundle, and request
  `sop_review`.
- Keep device and automation outputs outside this phase.

## Device SOP generation

- Capability: `manual-sop-to-device-sop`
- Start only from the approved Stage 1 bundle and explicit hardware/action
  confirmations required by the node skill.
- Use the strict-v2 production compiler; never infer a missing confirmation or
  hash.
- Validate and freeze the action manifest, trace, and restricted device SOP, then
  request `device_sop_review`.

## AlphaTool offline export

- Capability: `device-sop-to-alphatool`
- Start only from the approved strict-v2 Stage 2 bundle.
- Build a versioned offline bundle with traceability, static validation, and a
  network-blocked dry run.
- Request `automation_build_review` for the frozen export bundle.
- Never connect to, submit to, or operate a real device.

## Controller continuation

After a reviewed phase, runtime may provide a validated controller directive with
the exact next phase, workflow identity, and artifact lineage. Treat those fields as
state-machine facts, load the named node skill, and compose only that current Todo.
Do not recreate future phases, change the selected endpoint, or ask the user to
provide runtime ids. Runtime will bind and validate ids, hashes, phase indices,
permissions, and artifact contracts after planning.
