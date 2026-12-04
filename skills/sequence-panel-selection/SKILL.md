---
name: sequence-panel-selection
description: "Build a hash-bound multi-target sequence panel review after independent sequence identities are available. Use only to let the user retain one or two of exactly three eligible, sequence-bearing targets; do not use it to choose several source records for one identity."
---

# Sequence Panel Selection

Use this control skill only after three independent target-specific identity
searches have produced eligible sequence-bearing records. It creates one
reviewable panel and does not perform database search, sequence inference,
identity approval, codon optimization, or assembly design.

Run the sole canonical producer exactly once with the three approved
`sequence_identity.v3` artifact paths, byte SHA-256 values, and public artifact
keys bound by the active Todo. Every source identity must be approved, must no
longer require sequence confirmation, and must select a positive-length DNA
sequence with a versioned or otherwise exact accession. The three requested
targets, accessions, sequence hashes, and artifact keys must be distinct. A
missing, duplicate, unapproved, non-DNA, hash-mismatched, or malformed source is
a terminal contract error; never fill or repair it from model memory.

The producer generates both `sequence_panel_candidates.v1` and
`sequence_panel_review.v1`. Public review data and artifact references use only
bucket-relative `artifact_key` values plus `sha256:`-prefixed file hashes. Never
copy `/home/user/bucket` paths from the Todo into review data, history, or SSE.
The row-level `sequence_sha256` remains the interaction contract's bare 64-hex
digest.

The producer emits a `sequence_selection` review delegated to the exact
`candidate_panel_selection` interaction owned by `gene-assembly-workflow`.
The user may retain one or two rows. Every retained row remains an independent
target-specific workflow; never concatenate sequences or reinterpret the
selection as multiple sources for one identity.

The review response is complete only after the worker validates it against the
exact interaction contract and persists a `sequence_panel_selection_receipt.v1`
on the control Todo. Downstream target-specific design must remain blocked
until that receipt exists.
