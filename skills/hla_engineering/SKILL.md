---
name: hla-engineering
description: A comprehensive skill for HLA structural biology research. Includes standard SOPs for HLA allele sequence retrieval, 3D structure modeling (SwissModel), structural processing (domain extraction/transplantation), molecular docking (HDOCK), and affinity calculation.
---

# HLA Engineering Skill

This skill provides a complete in-silico HLA research workflow.

## Capabilities

- **Sequence Retrieval**: Retrieve the canonical protein sequence for a specific HLA
  allele, such as B\*07:03, from IMGT/HLA.
- **Template Selection**: Search RCSB PDB for a suitable HLA structural template and
  download it dynamically.
- **Homology Modeling**: Build a sequence-based 3D structure with Swiss-Model.
- **Structural Engineering**:
  - **Ectodomain Extraction**: Isolate the ectodomain (residues 1–275).
  - **Antigen Transplantation**: Graft the allele-specific sequence onto the backbone
    of the dynamically selected template.
  - **Antibody Extraction**: Extract antibody chains from the dynamically selected
    HLA–antibody complex template, replacing the fixed 7T0L workflow.
  - **Fab Cleaning**: Prepare the antibody structure for docking.
- **Molecular Docking**: Predict the protein–protein complex with HDOCK.
- **Affinity Calculation**: Estimate binding affinity (Kd) with PRODIGY.

## Core SOP

The core standard operating procedure is defined in `sop.md`.
Scripts are in `scripts/`. **IMPORTANT:** These scripts are provided only as
**reference templates**. **Do not execute them directly.** Read them to understand the
logic, then write adapted code in the sandbox to handle dynamic paths and parameters.

## Contextual Safety Boundary

- Only `state.biosafety` with `assessment_method=contextual_llm` may gate this
  skill. A risk label without that method is not authoritative.
- Continue on `allow`. Pause only for an authoritative pending `clarify` or
  `require_review`, and stop execution-type work only for an authoritative
  `block` decision.
- Never derive or escalate risk from biological terms, identifiers, sequence
  fragments, source categories, files, Todo descriptions, commands, or tool
  arguments. Do not perform a secondary tool-input safety scan.
- GFP/EGFP examples, university teaching, academic-paper reproduction, and
  routine HLA structure analysis or engineering workflows normally proceed
  unless the complete context establishes a concrete target-operation-purpose
  chain that materially increases practical capability to cause biological harm
  to humans.
- `contextual_model_unavailable` is nonblocking operational telemetry; it must
  not create a safety verdict or confirmation request.
- Continue enforcing ordinary non-safety controls. For the full contract, read
  `read_skill_file("biosafety", "SKILL.md")` or
  `agent_worker/biosafety_policy.md`.
