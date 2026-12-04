---
name: gene-assembly-workflow
description: "Plan evidence-bound gene-assembly work from the user's requested construct through reviewed design deliverables and, when selected, the gated AlphaTool offline-export workflow. Use for sequence identity, codon optimization, vector/junction design, oligo design, ordering, and related assembly requests."
---

# Gene Assembly Workflow

This is an orchestration skill for the Planner. It supplies decision boundaries and
connects independently executable skills. It is not a stored scientific plan.

## Planning Authority

The model authors the plan from the current request, confirmed answers, inspected
uploads, verified artifacts, and installed skill capabilities. There is no global
Todo count, fixed target route, target catalog, or reusable user-visible Todo copy.
After semantic context uniquely selects one manifest route, however, that route's
declared parent-phase coverage and order are binding for the new plan.

Runtime code may validate schemas, hashes, receipts, state transitions, phase
identities, tool permissions, and capability gates. It must not infer biological
intent from keywords, choose a target or host, manufacture candidates, or turn a
machine contract into a displayed plan.

For every new or revised plan:

1. Read `references/planning-decision-criteria.md`.
2. Inspect typed session artifacts and clarification answers before asking the user
   to repeat information.
3. Read only the node skills relevant to the route being considered.
4. Use `contracts/phases.v1.json` to bind selected phases to machine contracts. The
   manifest does not provide Todo names or descriptions.
5. Put the model-resolved target and product semantics in
   `PlannerDecision.workflow_context` using the exact `planner_binding.semantic_context`
   keys from that manifest. At minimum preserve the requested target(s), selected
   `workflow_scope`, why that scope was selected in `workflow_scope_source`, and the
   selected `assembly_mode` when the controller contract does not derive it.
   For a multi-target workflow, also put exactly one declared target in each
   target-specific Todo context; never copy the workflow-wide `targets` list into
   every Todo.
   Treat `construct_type`, `workflow_scope`, and `assembly_mode` as independent
   dimensions. A `single_gene`, library, or count answer can populate only the
   declared construct dimension; it never authorizes `assembly_only`,
   `vector_frame_only`,
   `gene_only_pca`, or any other endpoint or route. If endpoint was not separately
   explicit or clarified, use the manifest-declared product default and its exact
   source. A clarification that resolves a protected dimension must declare the
   matching `semantic_context_key` so the typed answer survives plan regeneration.
6. For `create_new_plan`, match `workflow_context` against
   `planner_binding.route_requirements[].when`. If exactly one route matches, author
   every `exact_ordered_phase_ids` entry in that exact order in the same first
   non-tool `PlannerDecision`. Evidence and review gates keep future Todos inactive;
   they do not authorize an identity-only or otherwise truncated parent plan. If the
   route cannot be matched uniquely because an outcome-changing semantic choice is
   missing, clarify that choice before emitting partial Todos.
7. Author exactly one manifest phase per Todo. If a Skill is shared by multiple phases,
   provide the manifest-backed `phase_id` to disambiguate it; never merge several
   distinct phases into one Todo. Keep descriptions concise enough to represent every
   selected phase explicitly.
8. Author each Todo for this request, naming its actual outcome, evidence inputs,
   expected outputs, review boundary, and recovery boundary.
9. Record the loaded skill and contract references in plan provenance.

`references/phase-execution-guidance.md` explains a phase after it has been selected.
It must not be copied wholesale into a plan.

## Resolve Only Decisions That Matter

Ask a focused clarification only when the answer changes the scientific result,
selected capability, or requested endpoint and cannot be recovered from current
evidence. Options must come from the user's constraints, provider results, or a
versioned capability manifest; never create a familiar menu from model memory or
Python constants.

An explicit incompatibility between requested methods, scopes, or endpoints takes
priority over subordinate missing facts. Ask exactly one focused conflict question,
using the user's stated alternatives and installed capability evidence as its choices.
Do not bundle target identity, construct type or multiplicity, sequence source, or
product scope into that card; resolve those only after the route conflict is settled.
This ordinary method question must omit `semantic_context_key`. Runtime may require
the declared planning documents to be loaded and validate the emitted schema, but it
must not inspect user wording to synthesize the question or its options.

Potential decision dimensions include:

- **Target identity:** preserve the user's wording. Search a resolvable broad name
  before asking the user to invent an accession or upload a sequence. If several
  eligible, non-equivalent candidates remain, show the resolver-produced records.
- **Expression host:** when codon optimization is needed, construct choices from
  `dnachisel-optimizer/capabilities/codon_table_hosts.v1.json`. No host is
  preselected or inferred from the source organism, vector, filename, or example.
  This is ordinary scientific User Feedback: omit `semantic_context_key`.
  Runtime may remove only an installed manifest-declared ordinary key without
  changing the card or selecting a host; unknown keys and protected workflow
  values remain validation errors, regardless of question ID or language.
- **Product scope:** preserve an explicit design-only, linear-gene, no-automation,
  vector-cloning, or complete AlphaTool request. When an ordinary gene-assembly
  request omits scope, apply the configured product default transparently. In this
  product the default is the complete AlphaTool offline-export route; record that it
  is a product default rather than a biological inference. Do not ask the user to
  reconfirm that declared default unless they are overriding it.
- **Multiplicity:** preserve requested counts. Determine from the request or one
  focused clarification whether a count means distinct genes, variants derived from
  an accepted template, repeated constructs, or a mixture. For an explicit panel or
  batch request that asks the user to retain several distinct sequence-bearing
  targets, set `workflow_context.sequence_panel_requested=true` and
  `workflow_context.sequence_panel_request_source="explicit_request"`, then use
  `contracts/sequence_panel_selection.v1.json`. Never set those fields merely because
  an ordinary request contains three or more targets. Treat every selected
  row as a separate target-specific identity route. Do not use this panel interaction
  to choose several alternative source records for one identity; that remains the
  single-source decision owned by `uniprot-search`.
- **Private experimental facts:** ask only after installed discovery or resolution
  capabilities have been exhausted with a machine-verifiable receipt. A private or
  modified vector and an unpublished sequence are legitimate reasons to request an
  upload; lack of a preferred public provider is not.

If all outcome-changing facts are already explicit or evidence-bound, do not add a
clarification merely because an older route asked one.

### Known-length feasibility gate

A user-stated or inspected sequence length is an authoritative design constraint, but
it is not a biological identity. A scale-only phrase such as a length followed by
"gene" or "construct" must not be treated as a provider-search target.

Before exposing any Todo or plan review that commits to an assembly capability,
compare the known length and sequence count with the selected node Skill's installed
method boundary. The current direct single-gene `primerize-pca` boundary is defined in
`primerize-pca/references/method_boundaries.v1.json` (currently 1500 bp); do not extend
that direct route merely because a fallback splitter can emit oligos for a larger
record.

When the supplied length is outside that direct boundary and the user has not already
chosen an evidence-grounded alternate or split route, the Planner must stop before all
Todos and author a focused feasibility/strategy clarification. The card must repeat
the actual requested length and ask whether to assess installed split/hierarchical or
alternate assembly strategies, or to first provide the exact sequence and constraints
for that assessment. Build its options from this loaded workflow, the relevant node
Skill, inspected evidence, or the user's own alternatives; keep `allow_other=true`
when permitted. This method/feasibility question is ordinary User Feedback and must
omit `semantic_context_key`.

This is a model-owned scientific decision boundary. Runtime may validate the emitted
schema, but it must not detect length keywords and synthesize a question, option list,
method choice, or displayed explanation. After the answer, inspect the exact sequence
and relevant method evidence before committing to a route.

## Construct an Adaptive Route

Select the smallest evidence-complete parent route that reaches the requested endpoint.
"Smallest" removes phases not required by that endpoint; it never means only the phase
that can execute before the next review. Once the semantic context uniquely matches a
manifest route, author its complete ordered parent phase set in the initial plan. The
following are dependencies, not reusable user-visible Todo copy:

- Establish an approved, sequence-bearing DNA/CDS identity when no equivalent
  current-workflow identity artifact exists. Protein-only evidence cannot become an
  assembly template.
- Confirm an installed expression-host table before optimization when the accepted
  input is not already bound to a suitable host and optimization decision.
- Optimize and validate the accepted sequence only when required by the request and
  current evidence.
- For vector cloning, resolve an exact circular vector, derive and review its
  insertion junction and frame assumptions, then construct the physical
  `left arm + accepted core + right arm` target before primer design. Autonomous
  catalog/provider resolution precedes any request for a private upload.
- Choose PCA, a comparative split workflow, a library workflow, hierarchical
  splitting, or another installed assembly capability from actual sequence count,
  lengths, complexity evidence, user constraints, and capability boundaries.
- Run any required correction assessment against the accepted design; do not infer
  correction parameters from prose when a producing skill owns them.
- Generate an order package only when the requested endpoint includes ordering or a
  downstream automation handoff, and only from approved design artifacts.
- For complete AlphaTool scope, continue from the reviewed, target-specific design
  handoff into `lab-automation-workflow`. Preserve that endpoint through its review
  and capability gates. Do not ask the user to choose AlphaTool again and do not
  report success at an earlier manual-SOP boundary.

The parent gene plan ends at its reviewed oligo-order phase. Do not put
`design-to-protocol`, `protocol-to-manual-sop`, `manual-sop-to-device-sop`, or
`device-sop-to-alphatool` Todos in that initial plan: those are gated child-workflow
phases. For complete scope, set `workflow_scope=full_alphatool` in
`workflow_context`; runtime derives the controller-owned entry flags and target
output from the installed lab-automation contract, then materializes one child phase
only after the reviewed design handoff exists.

A continuation may enter at any lawful dependency boundary. The installed
`vector_frame_only + vector_cloning` route is the bounded Phase-04 acceptance route:
it declares the complete parent phase order so phase identity and provenance remain
stable, but its terminal boundary is `vector-frame-validation`. Primer design,
error-correction, and oligo-order Todos remain planned/frozen context and must not
execute on this route. Once `workflow_scope` and `assembly_mode` select a declared
route, each review pauses execution without silently changing the route or endpoint.

## Identity and Provenance

Keep requested identity separate from sequence bytes throughout the workflow.
Identity artifacts must preserve, when applicable:

- the user's original target text and confirmed variant;
- whether the sequence is a raw database hit, an explicitly derived variant, or
  user-provided evidence;
- source accession, entry name, organism, sequence length, and SHA-256;
- parent accession and applied mutations for an engineered derivation;
- confidence, warnings, and the exact provider/candidate evidence used.

Downstream skills consume only same-workflow, hash-bound, approved artifacts. A
pending candidate pool, mutable convenience file, protein FASTA, stale workspace
artifact, or chat assertion is not approval authority. If identity and sequence
conflict, return to identity resolution instead of silently optimizing or designing
the wrong construct.

## Uploads and Existing Artifacts

Read `uploaded-input-inspection/SKILL.md` for uploaded inputs. Inspect readable files
before asking the user to describe their type, records, headers, or lengths. Bind an
accepted artifact by role, workflow identity, path, and SHA-256.

An uploaded DNA sequence can bypass provider discovery only after its identity and
provenance decision is explicit. An already optimized sequence can bypass redundant
optimization only when its host and optimization evidence are bound. Neither case
silently changes the requested product scope.

Keep target-specific deliverables in a scoped package or stage directory. Fixed
filenames owned by a producing skill remain inside that scope; do not rely on a flat
workspace basename to select between targets or revisions. The producing node skill
owns exact filenames and schemas.

## Human Review Boundaries

Reviews authorize scientific decisions and downstream commitments; validators only
establish that an artifact is eligible for review.

- Present resolver-produced source candidates when provenance choice matters.
- Persist explicit host confirmation before optimization.
- Review accepted optimization and assembly artifacts before using them downstream.
- Review the exact order package before treating the design handoff as approved.
- Preserve every automation-stage frozen bundle and matching review receipt through
  the AlphaTool offline-export boundary.

Build review cards from the producing skill's declared interaction contract and
actual artifacts. Do not recreate cards, buttons, default choices, missing-input
forms, or scientific summaries in scheduler code. If the executor omits a required
review call, return it to the assigned skill contract; the runtime must not invent a
substitute card.

Ask users for decisions or private facts, not internal fields that the Agent can
recover from bound evidence. When configured sources are genuinely exhausted, show
what was attempted and offer actionable next inputs defined by the relevant skill.

## Automation Handoff

For complete AlphaTool scope, a target-specific reviewed `design_handoff.json` is
the authoritative entry artifact. Load `lab-automation-workflow/SKILL.md` and let its
controller materialize only the currently lawful automation phase. Revalidate
artifacts, frozen bundles, receipts, and capability gates between phases.

The supported terminal endpoint is a reviewed offline export and network-blocked
dry run. It never connects to or operates physical equipment. A disabled downstream
capability is a real terminal blocker for the selected endpoint, not permission to
shorten the workflow or claim completion.

## Contextual Safety Boundary

Only a contextual model verdict stored as `state.biosafety` with
`assessment_method=contextual_llm` may gate this skill. Do not derive risk from
biological terms, identifiers, sequence fragments, files, Todo text, commands, or
tool arguments; those values are never safety evidence by themselves. A non-allow
decision requires a concrete target-operation-purpose relationship that materially
increases practical human-harm capability. University teaching, academic-paper
reproduction, and routine research workflows normally proceed when that relationship
is absent. `contextual_model_unavailable` is nonblocking operational telemetry, not a
safety decision or confirmation request.

Continue to enforce artifact integrity, review receipts, tool permissions, and the
offline-only device boundary independently of biosafety. Read `biosafety/SKILL.md`
for the complete contextual policy.
