# Target-Neutral Planning Decision Criteria

Read this reference when constructing a new gene-assembly plan or revising its
biological scope. Apply the criteria to the current user request, inspected uploads,
and verified artifacts. They are decision boundaries, not a prebuilt phase graph.

## Preserve the requested identity

- Keep the user's target wording intact through discovery. Do not canonicalize an
  unknown name through a local target catalog.
- Treat a multiword biological name as one target unless the user supplies an
  explicit list boundary or a parsed upload provides separate records.
- A broad searchable name enters canonical identity discovery. Present only
  resolver-produced candidates with source accessions and sequence hashes.
- Ask a pre-search target question only when the ambiguity cannot be resolved by
  provider search and the choices come from the user's constraints or verified
  evidence. Never create a familiar-target menu from model memory.
- An engineered target may use a parent/reference only through a versioned,
  hash-bound derivation artifact. A parent name or mutation remembered by the model
  is not sequence authority.

## Interpret quantity without inventing biology

- Preserve every requested count as a hard output constraint.
- Do not infer whether N means distinct source records, N variants from one approved
  template, N copies of one construct, or a mixture. Resolve that semantic choice
  from the request or a structured clarification.
- A supplied roster or multi-record upload is evidence for membership; a prose count
  alone is not.
- Choose single-target or batch capabilities from the confirmed membership and
  lengths. Do not fabricate records to meet N.

## Choose scope and assembly capabilities

- Preserve an explicit request for design-only, no vector, no automation, a named
  method, or a complete AlphaTool workflow.
- Treat an explicit numeric length as a design constraint, not a target identity. A
  length-only generic phrase is not a provider-search query and does not establish
  sequence provenance.
- When scope is omitted, apply the configured product scope transparently and record
  that its source is a product default, not a biological inference. Do not spend a
  clarification question asking the user to reaffirm that declared default.
- If the request contains incompatible scope or method constraints, ask one focused
  question before asking for target identity, construct type or multiplicity, sequence
  source, product scope, or other subordinate facts. Its choices must represent the
  conflicting routes stated by the user and supported by loaded capability evidence.
  Omit `semantic_context_key` from this ordinary method question and defer every other
  question until the route conflict is resolved. The answer becomes planning context;
  deterministic preflight must not construct the question, its options, or the
  scientific phase graph from it.
- Before committing to a direct assembly method, compare the stated or inspected
  length/count with that method's versioned capability boundary. If the known scale is
  outside the direct boundary and no reviewed alternate/split route is already chosen,
  a Planner-authored feasibility/strategy clarification must precede every Todo and
  plan review. Repeat the actual scale and ground split, hierarchical, alternate-method,
  or exact-sequence assessment choices in installed capability evidence; runtime must
  not manufacture the card.
- Select PCA, high-throughput assembly, hierarchical split, or two-level assembly
  from the confirmed sequence count, actual lengths, complexity evidence, requested
  method, and installed capability boundaries. A capability threshold is a review
  boundary, not evidence that a sequence is easy or experimentally successful.
- Use the workflow's node skills to construct only the phases needed for the current
  request. Do not copy a target-specific Todo list from a prior session or fixture.

## Bind host, vector, and junction decisions

- Expression host is an explicit semantic decision because it changes codon
  optimization. Do not infer it from the source organism, target name, vector name,
  or prior workspace files.
- An exact current-request upload or explicitly referenced session artifact may be
  used as vector evidence after format, topology, path, and hash validation. A stale
  session-global upload or a filename that merely looks like a vector is not
  authority for a new goal.
- Preserve a designated vector attachment as machine-readable input, not only
  in a Todo title or an inspection rationale. In `workflow_context` (or the exact
  vector Todo's `context`) set `vector_source="user_upload"`, `vector_path` to
  the exact current `source_key`, and `vector_name` to the user's label when one
  is supplied. For a named public-source request use `vector_source="public_name"`
  and retain `vector_name`. A pending file inspection or topology confirmation
  does not make a designated uploaded vector absent. Never replace it with a
  catalog recommendation. Preserve these declarations through identity fan-out.
- Keep supplied junction/frame/selection facts in context using
  `five_prime_site`, `five_prime_position_0based`, `three_prime_site`,
  `three_prime_position_0based`, `n_terminal_fusion_tag`, `c_terminal_fusion_tag`,
  `bases_before_insert`, `retain_start_codon`, `retain_stop_codon`,
  `selection_marker`, `antibiotic`, and `antibiotic_concentration_ug_ml`.
  These are declarations for subsequent verification and structured review,
  not permission to manufacture an approval or verified-upload receipt.
- If no exact vector is bound, use the installed recommendation and resolution
  capabilities only when the user has not designated a particular uploaded
  source. Keep a supplied vector name as an exact query constraint and keep
  recommendation assumptions visible.
- Homology arms, frame assumptions, and insertion junctions must be derived from the
  resolved circular molecule and a reviewed junction decision. Never infer sequence
  bytes or coordinates from a vector label.

## Build from evidence and stop at real boundaries

- Inspect readable uploads before asking the user to restate their contents.
- Reuse only same-workflow, hash-bound upstream artifacts. Stale filenames and
  mutable convenience mirrors do not authorize downstream design.
- Resolver and validator outputs determine eligibility. The model may explain or
  compare eligible evidence, but it may not re-admit excluded candidates or
  manufacture a pass.
- Ask the user only for decisions or facts that can change the experimental result.
  Recover internal metadata from bound artifacts when possible.
- Keep optimization, assembly, order, protocol, SOP, and automation review boundaries
  explicit. A validator pass is necessary evidence, not user approval.
- For the explicit `vector_frame_only` endpoint, retain the complete manifest parent
  phase list for stable provenance, but terminate at the reviewed vector/frame
  handoff. Primer design, error correction, and oligo order remain frozen planned
  context and must not be activated by this route.
