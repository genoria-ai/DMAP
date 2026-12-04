# Phase Execution Guidance

Read only the section for a phase that the Planner selected from the current
request, evidence, and installed capabilities. These requirements explain how to
execute a selected phase; they are not a fixed Todo sequence and do not supply
user-visible Todo copy.

The control-plane binding for phase IDs, skills, Todo types, stages, review types,
artifact roles, tool boundaries, and required command arguments is
`contracts/phases.v1.json`. Runtime code validates and hash-binds that manifest. It
must not add the prose below to a Todo name or description.

## Sequence identity discovery

- Read `multi-source-sequence-search/SKILL.md`; it owns provider invocation,
  candidate merging, eligibility, identity resolution, and its interaction payload.
- Preserve the requested target unchanged. Use reviewed protein evidence only as
  reference evidence and resolve an annotated DNA/CDS record before assembly.
- Follow the provider fallbacks declared by that skill. An unavailable optional
  provider does not justify skipping a still-available canonical source or asking
  for an upload prematurely.
- Present only resolver-produced candidates. If several eligible sources remain,
  persist the user's exact selection and rerun resolution against that source before
  final identity approval.
- Produce the resolver's versioned identity, candidate, reference FASTA, and review
  payload artifacts. Do not hand-author them or relabel protein bytes as DNA.

## Expression-host confirmation

- Read the installed codon-table capability manifest through the host-confirmation
  and DNAChisel optimizer skills.
- Ask for an explicit host choice only when optimization requires one. Every option
  must resolve to an installed table, and no option is preselected.
- Do not infer a host from a target name, source organism, vector, filename,
  recommendation, or prior-workflow artifact.
- Persist the exact current-workflow review receipt before optimization.

## Codon optimization

- Read `dnachisel-optimizer/SKILL.md` before invoking its scripts.
- In a new gene-assembly workflow, use the worker-generated approved sequence
  identity artifact as the optimizer input. Do not replace it with a bare reference
  FASTA to bypass an identity or receipt conflict.
- Pass the explicitly confirmed expression host and preserve the identity binding in
  the optimization report.
- Run the canonical optimizer and validator. Request `optimization_review` only from
  their actual artifacts and do not advance to primer design before approval.

## Vector and frame validation

- Read, as applicable, the vector recommendation, sequence resolution, insert/frame
  validation, and vector assembly design skills.
- Reuse an exact vector record already bound to the current workflow. A
  sequence-bearing accession may enter resolution directly. If identity is absent,
  use the installed recommendation and resolution capabilities before asking for a
  private upload.
- When several non-equivalent exact records remain, present the resolver's unchanged
  candidates in `vector_selection`. A vector label alone is not sequence evidence.
- If the user did not supply a junction, derive a proposal from the exact resolved
  circular record. Verify sites, orientation, frame/tag assumptions, and versioned
  evidence; do not ask the user to invent raw coordinates while a verified proposal
  is available.
- Validate the reviewed optimized core before vector assembly design. Derive the
  physical `left arm + optimized core + right arm` target and bind all source,
  proposal, frame, design, FASTA, and review artifacts by path and SHA-256.
- The final `vector_frame_review` card has exactly one authority established by
  current evidence: an autonomous catalog/provider recommendation or a
  server-verified exact uploaded vector. Do not select that authority in scheduler
  code.

## PCA primer design

- Read `primerize-pca/SKILL.md` and consume the exact accepted optimized core.
- Always preserve the canonical input, output directory, and reviewed assembly mode
  on design and retry commands.
- For vector cloning, pass the exact reviewed vector-design artifact. Primerize acts
  on the separately bound composite physical target; do not append homology arms a
  second time.
- Run the canonical validator and request `assembly_review` from the produced
  artifacts before order preparation.

## Assembly-strategy comparison

- Use this phase only when the current request or evidence requires a comparative
  design decision.
- Read the comparative mode in `primerize-pca/SKILL.md` and run the canonical
  strategy planner against the accepted optimized sequence.
- Preserve its complete candidate, evidence, difficulty, score, citation, and gate
  payload. The user or expert selects an exact candidate from that review; scheduler
  code may propagate only that selected structured record and its parameters.
- Do not run final Primerize design until the selected strategy and evidence gate
  authorize it.

## Error-correction assessment

- Read `error-correction/SKILL.md` and consume only the accepted primer-design
  artifact from the same workflow instance and target.
- Invoke the canonical assessment with the exact primer-design path and the
  runtime-provided workflow/target-scoped output directory. Do not substitute bare
  length or oligo-count values, workspace globs, directory-creation shell chains, or
  guessed filenames.
- Produce a correction plan bound to the target and primer-set hashes. A negative
  assessment still emits the formal zero-round artifact.
- This is an artifact-only phase. Order generation remains blocked until its exact
  path and SHA-256 are present.

## Oligo-order preparation

- Read `oligo-order/SKILL.md` and consume the exact accepted assembly design and, for
  the standard single-gene path, its same-workflow error-correction plan.
- Generate the order file, design report, and target-specific handoff through the
  canonical script. Preserve identity, host, primer, vector, correction, and output
  provenance.
- Request `order_preview` from those artifacts before any downstream automation
  transition.

## Variant-library generation

- Read `mutant-library-design/SKILL.md` only after the user or reviewed context
  establishes a library route.
- Use the accepted template, explicit strategy parameters, exact requested count,
  and current-workflow confirmed host. No mutation strategy, mutation count, or host
  is selected by scheduler code.
- Run the canonical generator and validator, then request `library_review` for the
  complete multi-record output before assembly.

## Variant-library assembly and order

- Read `omega-assembly/SKILL.md` for an accepted library or other request that
  selected that capability. Pass the exact accepted multi-record FASTA to the
  canonical runner and validator.
- Request `assembly_review` from the actual OMEGA artifacts before passing the exact
  accepted design to `oligo-order`.
- Generate and review the requested library deliverables without relabeling an
  assembly method or reconstructing records from prose.
