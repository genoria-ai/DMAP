---
name: vector-assembly-design
description: "Derive a hash-bound circular-vector junction, homology arms, and the paper-aligned left-arm + core-insert + right-arm PCA target from an exact resolved vector record."
---

# Vector Assembly Design

## Interaction Contract

Explicit junction/configuration input and final vector/frame approval are
declared by `contracts/vector_interactions.v1.json`. Canonical scripts emit the
contract ID plus exact path/SHA-256 binding. Preserve that binding and the
materialized actions unchanged; a missing or stale contract is an Agent-owned
producer repair. Final approval remains independently bound to the complete
artifact chain and cannot approve a different vector or PCA target.
Only an offered action with `effect: approve` authorizes final approval. Input,
retry, upload, adjustment, and cancellation actions never imply approval from
their IDs, labels, or visual variants.
Historical junction-action aliases are isolated in
`contracts/interaction_compatibility.v1.json`; fresh cards use only the exact
actions declared by `vector_interactions.v1.json`.

## Function Description

Derive an exact vector linearization and a reviewable PCA target whose sequence
is `left homology arm + approved optimized core insert + right homology arm`.

The biological core identity and the physical PCA target are separate,
hash-bound objects. Never replace one checksum with the other.

## When To Use

Use this skill after:

- one optimized core insert has been approved;
- `vector-sequence-resolution` has produced one exact circular vector, or the
  user uploaded one exact FASTA/GenBank vector record; and
- the insertion point or replacement interval is supplied explicitly or can be
  verified by this skill's versioned junction profiles.

Do not use it to search for vectors, choose among vector derivatives, optimize
the insert, or design PCA oligos. Never infer a junction from a vector name. If
no exact vector is available, return to `vector-sequence-resolution`.

## Script Usage

Preferred resolved-vector route:

```bash
python /home/user/skills/vector-assembly-design/scripts/propose_vector_junction.py \
  --resolved-vector /home/user/bucket/target_resolved_vector.json \
  --profile-id pet28a_expression_v1 \
  --output /home/user/bucket/target_vector_junction_proposal.json

python /home/user/skills/vector-assembly-design/scripts/design_vector_assembly.py \
  --insert /home/user/bucket/target_optimized.fasta \
  --resolved-vector /home/user/bucket/target_resolved_vector.json \
  --junction-proposal /home/user/bucket/target_vector_junction_proposal.json \
  --frame-validation /home/user/bucket/target_frame_validation.json \
  --output /home/user/bucket/target_vector_assembly.json \
  --output-fasta /home/user/bucket/target_pca_assembly_target.fasta

python /home/user/skills/vector-assembly-design/scripts/build_vector_frame_review_payload.py \
  --vector-recommendation /home/user/bucket/target_vector_recommendation.json \
  --resolved-vector /home/user/bucket/target_resolved_vector.json \
  --junction-proposal /home/user/bucket/target_vector_junction_proposal.json \
  --frame-validation /home/user/bucket/target_frame_validation.json \
  --vector-design /home/user/bucket/target_vector_assembly.json \
  --assembly-target-fasta /home/user/bucket/target_pca_assembly_target.fasta \
  --output /home/user/bucket/target_vector_frame_review_payload.json
```

`propose_vector_junction.py` is deterministic and target-independent. It binds
one exact circular molecule to a reviewed profile, verifies the source and
canonical molecule hashes, checks annotated expression orientation when the
provider supplies features, validates
unique restriction-site positions against the fetched bases, confirms a
frame-zero boundary, and emits the tag/selection assumptions for review. A
circular double-stranded vector may be represented as its reverse complement so
the annotated expression cassette and coding insert share a forward
representation; the source bytes, transformation, and both hashes remain in the
artifact. This is a representation change, not an invented sequence.
Trusted providers may rotate a circular record or emit the opposite strand.
The proposer accepts that fallback only when the orientation-independent
canonical molecule hash and the complete frozen oriented-sequence hash both
match; it records the strand transform and rotation offset before using the
reviewed coordinates.

The autonomous proposal route also requires the corresponding
`insert_frame_validation.v2` report via `--frame-validation`. The design script
verifies that it has status `pass` or `warn`, contains no errors or unapplied
auto-fix, and binds the same insert path/hash, proposal path/hash, and junction
profile. A standalone frame file with matching filenames is not sufficient.

The final review must be built by
`build_vector_frame_review_payload.py`; do not reconstruct or summarize its
`data` object manually. The producer requires exactly one vector authority:
`--vector-recommendation` for the autonomous catalog/provider route, or
`--vector-source-decision` for one exact user-uploaded record. It revalidates
the complete authority → exact vector → junction → frame → design → PCA FASTA
chain. It registers every
JSON object with an absolute path, file SHA-256, and canonical semantic-payload
SHA-256, and separately binds the FASTA bytes and sequence hash. Pass the
generated `review_type`, `summary`, `reasoning`, `data`, and `options` unchanged
to `request_expert_review`. A validation error is an Agent-owned upstream repair
condition, not a reason to ask the user for coordinates or sequence evidence.

When the exact molecule has no supported profile, the proposer returns
`unsupported_vector_profile`. The Agent may try another supported
recommendation or compile an explicit structured junction. For a private or
modified vector, collect typed fields through the vector-configuration review;
do not ask the user to author JSON and do not let the model reconstruct a
receipt. Run the same proposer with `--junction-mode` and
`--output-decision`. The script verifies the exact sites or coordinates against
the resolved circular bases, derives both homology arms and linearization
evidence, writes `vector_junction_decision.v1`, and binds that receipt into the
standard `vector_junction_proposal.v1` consumed by every downstream tool.
Never ask the user to calculate zero-based coordinates while a verified
profile-backed proposal is available.

The `private_vector_configuration` input interaction collects the junction mode,
its sites or coordinates, tag/start/stop choices and selection evidence together.
The CLI preserves this exact hash-bound input contract in stdout. A completed
response authorizes one explicit proposer retry for that same unsupported-profile
attempt; it is neither a successful profile probe nor final design approval.
Inactive coordinate/site alternatives must not be submitted. The workflow's
declared use case applies to both source routes; choosing an upload does not
erase it or authorize a different construct purpose.

Exact uploaded-record route:

```bash
python /home/user/skills/vector-sequence-resolution/scripts/resolve_vector_sequence.py \
  --requested-vector "pET-28a(+) uploaded lab copy" \
  --vector-file /home/user/bucket/uploads/exact_vector.gb \
  --topology circular \
  --expression-host e_coli \
  --use-case protein_expression \
  --output-source-decision /home/user/bucket/target_vector_source_decision.json \
  --output /home/user/bucket/target_resolved_vector.json \
  --output-fasta /home/user/bucket/target_vector_reference.fasta \
  --output-candidates /home/user/bucket/target_vector_candidates.json \
  --output-review-payload /home/user/bucket/target_vector_selection_review.json

python /home/user/skills/vector-assembly-design/scripts/propose_vector_junction.py \
  --resolved-vector /home/user/bucket/target_resolved_vector.json \
  --profile-id pet28a_expression_v1 \
  --output /home/user/bucket/target_vector_junction_proposal.json

python /home/user/skills/vector-assembly-design/scripts/design_vector_assembly.py \
  --insert /home/user/bucket/target_optimized.fasta \
  --resolved-vector /home/user/bucket/target_resolved_vector.json \
  --junction-proposal /home/user/bucket/target_vector_junction_proposal.json \
  --frame-validation /home/user/bucket/target_frame_validation.json \
  --output /home/user/bucket/target_vector_assembly.json \
  --output-fasta /home/user/bucket/target_pca_assembly_target.fasta

python /home/user/skills/vector-assembly-design/scripts/build_vector_frame_review_payload.py \
  --vector-source-decision /home/user/bucket/target_vector_source_decision.json \
  --resolved-vector /home/user/bucket/target_resolved_vector.json \
  --junction-proposal /home/user/bucket/target_vector_junction_proposal.json \
  --frame-validation /home/user/bucket/target_frame_validation.json \
  --vector-design /home/user/bucket/target_vector_assembly.json \
  --assembly-target-fasta /home/user/bucket/target_pca_assembly_target.fasta \
  --output /home/user/bucket/target_vector_frame_review_payload.json
```

Private or modified vector with no installed junction profile:

```bash
python /home/user/skills/vector-assembly-design/scripts/propose_vector_junction.py \
  --resolved-vector /home/user/bucket/target_resolved_vector.json \
  --junction-mode coordinates \
  --junction-start 1200 \
  --junction-end 1260 \
  --expression-host e_coli \
  --use-case protein_expression \
  --no-n-terminal-tag \
  --no-c-terminal-tag \
  --bases-before-insert 0 \
  --expect-insert-start \
  --expect-insert-stop \
  --selection-marker AmpR \
  --plate-antibiotic ampicillin \
  --plate-antibiotic-concentration-ug-ml 100 \
  --selection-confirmation-basis user_confirmed \
  --selection-evidence-reference "Laboratory vector map revision 3" \
  --output-decision /home/user/bucket/target_vector_junction_decision.json \
  --output /home/user/bucket/target_vector_junction_proposal.json
```

For a restriction-site route, replace the coordinate arguments with
`--junction-mode restriction_sites --site-5 <name-or-motif> --site-3
<name-or-motif>`. Add `--site-5-position` or `--site-3-position` only when the
corresponding motif occurs more than once. The positions are zero-based motif
starts on the exact resolved-vector representation.

The explicit command values must come from the active Todo's
`reviewed_vector_configuration` and its server-validated
`vector_input_receipts`. Never infer missing booleans, coordinates, sites,
selection conditions, or evidence text. A complete explicit configuration has
exactly one junction mode and includes all of:

- both sites (plus positions when non-unique), or both interval coordinates;
- N- and C-terminal tag booleans, coding bases before the insert, and explicit
  insert start/stop expectations;
- expression host and vector use case from the approved workflow context; and
- marker, plate antibiotic, positive working concentration, evidence basis,
  and a non-empty evidence reference.

`vector_junction_decision.v1` is deterministic machine output. It records that
the values came from structured review, binds the exact resolved-vector path,
file and semantic hashes, preserves the confirmed biological assumptions, and
contains independently derived arm, removed-interval, primer, and linearized
backbone hashes. The generated proposal uses a deterministic
`explicit_config_<hash-prefix>` identity so frame validation and vector design
remain bound to this exact receipt. Editing the receipt, resolved vector, or
proposal after generation invalidates the chain.

`vector_source_decision.v1` is a deterministic authority receipt, not a vector
recommendation. It binds the declared upload path and current file SHA-256 to
the exact `resolved_vector.v1` path, file hash, semantic-payload hash, selected
record identity, sequence and circular-molecule hashes, host/use-case context,
and label provenance. A private record's declared label need not equal its
internal record name; the uploaded bytes establish identity. If the upload
changes after resolution, rebuild the source decision and every downstream
artifact rather than accepting the stale review.

Equal junction coordinates describe a one-point insertion. Different
coordinates describe a zero-based half-open replacement interval, including a
circular-origin-spanning interval. Restriction sites may be supplied instead;
non-unique motifs require their exact positions.

`--output-fasta` is optional for standalone use. The gene-assembly workflow
always supplies the identity-scoped canonical
`{sequence_output_slug}_pca_assembly_target.fasta` path so separately selected
records with the same display target cannot overwrite one another and the
design producer and final review-payload producer consume the same bytes.
When standalone use supplies `--output` without `--output-fasta`, the script
still creates `<output-stem>_expected_post_pcr_insert.fasta` automatically.

## Parameter Reference

| Parameter | Required | Default | Description |
| --- | --- | --- | --- |
| `--insert` | Yes | — | One approved optimized DNA record or inline DNA. |
| `--resolved-vector` | One vector source | — | Successful `resolved_vector.v1` artifact. |
| `--vector-file` | One vector source | — | Exact one-record FASTA or GenBank vector file. |
| `--vector` | No | record name | Display label for uploaded files only. It cannot relabel an exact resolved record. |
| `--junction-proposal` | One junction form | — | Successful `vector_junction_proposal.v1` bound to `--resolved-vector`. |
| `--junction-mode` | Explicit proposal route | — | `restriction_sites` or `coordinates`; activates machine production of `vector_junction_decision.v1`. |
| `--output-decision` | Explicit proposal route | — | Required output path for the deterministic structured-review receipt. |
| `--frame-validation` | Required with proposal | — | Successful `insert_frame_validation.v2` bound to the same insert and proposal. |
| `--site-5`, `--site-3` | One junction form | — | Exact restriction-site names or DNA motifs. |
| `--site-5-position`, `--site-3-position` | Conditional | — | Exact zero-based motif positions when non-unique. |
| `--junction-start`, `--junction-end` | One junction form | — | Exact zero-based replacement boundaries. |
| `--arm-length` | No | `20` | Homology-arm length; supported paper route is 15–20 bp. |
| `--primer-length` | No | `24` | Inverse-PCR primer length. |
| `--selection-marker` | No | — | Vector marker evidence for later protocol compilation. |
| `--plate-antibiotic` | No | — | Plate antibiotic for later protocol compilation. |
| `--plate-antibiotic-concentration-ug-ml` | No | — | Working plate concentration for the protocol. |
| `--selection-confirmation-basis` | No | — | `vector_map`, `resolved_vector_record`, or `user_confirmed`. |
| `--output` | Recommended | — | `vector_assembly_design.v4` JSON. |
| `--output-fasta` | Workflow-required | derived from output | Physical PCA-target FASTA artifact; canonical per-identity workflow path is `{sequence_output_slug}_pca_assembly_target.fasta` (standalone callers may use a target slug). |

The review-payload producer requires exactly one of `--vector-recommendation`
or `--vector-source-decision`, plus `--resolved-vector`,
`--junction-proposal`, `--frame-validation`,
`--vector-design`, `--assembly-target-fasta`, and `--output`. Each input must be
the successful primary artifact from its named stage; review-only summaries and
candidate-list files are not substitutes.

Selection-media facts do not change the PCA sequence and therefore do not
block vector or Primerize design. Missing values are recorded under
`protocol_readiness` and must be resolved before transformation/protocol
compilation.
When a verified junction profile supplies marker, antibiotic, concentration,
and evidence basis, those values are authoritative. Conflicting CLI overrides
fail closed instead of silently changing the later protocol.
The explicit private-vector producer is stricter: selection conditions and a
non-empty evidence reference are required before it creates a decision receipt,
because those user-confirmed values are the authority later used for protocol
compilation.

## Output Format

The JSON contains:

```json
{
  "status": "success",
  "schema_version": "vector_assembly_design.v4",
  "core_insert": {
    "length_bp": 720,
    "sequence_sha256": "sha256:..."
  },
  "assembly_target": {
    "scope": "expected_post_pcr_insert",
    "encoding_mode": "target_encoded_homology",
    "length_bp": 760,
    "sequence_sha256": "sha256:...",
    "core_start_0_based": 20,
    "core_end_0_based": 740
  },
  "primerize_contract": {
    "schema_version": "paper_aligned_composite.v2",
    "cli_input_scope": "core_insert",
    "engine_input_scope": "expected_post_pcr_insert",
    "homology_arms_are_part_of_target": true,
    "post_design_tail_injection_allowed": false
  }
}
```

The artifact binds the exact vector/file hashes, circular topology, junction
coordinates, removed interval, linearized backbone, both arm sequences and
hashes, the core hash, the composite sequence/hash, and expected assembled
construct. Manual arms are assertions only and cannot replace vector evidence.

## Relationship To Other Skills

- Upstream: `vector-sequence-resolution` supplies an exact reviewed vector;
  `dnachisel-optimizer` supplies the approved core insert;
  `insert-frame-validation` supplies tag/frame/start/stop decisions.
- Downstream: `primerize-pca` receives the optimized core through `--input` for
  identity validation and receives this v4 artifact through `--vector-design`.
  It gives the v4 composite sequence—not the bare core—to the design engine and
  must not inject additional homology tails.
- In the v2 command contract, `primerize_input` is the CLI core input and
  `primerize_engine_input` is the reviewed composite target. Do not pass the
  latter as `--input`; the Primerize skill resolves it from `--vector-design`.
- `oligo-order`, `error-correction`, and automation skills use the physical
  assembly-target length/hash while retaining core-insert identity separately.

Legacy `vector_assembly_design.v3` artifacts keep their historical terminal-tail
meaning. Consumers must branch explicitly by schema; never reinterpret v3 as
v4 or add arms twice.

## Expert Review

Request review after one exact vector and one exact junction produce a complete
hash-bound v4 artifact. The card must show vector source/checksum/topology,
junction profile/evidence, representation orientation, frame/tag assumptions,
junction coordinates, removed interval, both arms, core span, and composite
length/checksum. Do not ask the user to retype the vector name or coordinates.
For either authority route, run `build_vector_frame_review_payload.py` and
submit its generated review arguments unchanged. Never hand-author the machine-output
objects or their `artifact_bindings`.

Physical execution still requires later confirmation of the pre-linearized
vector's identity, integrity, and measured concentration.
