# Strict PCA Stage 3 Review Rubric

A bundle passes only when all checks below are proven by frozen artifacts:

- all three feature/release-readiness gates were enabled for this explicit offline build;
- the frozen Stage 2 bundle has the exact workflow/stage/kind/id/SHA-256 and a
  passing output manifest that binds the action manifest, trace, device SOP, and report;
- the approved ReviewResult binds that exact bundle, and API persistence proves
  its reviewer run for the same user/session/workflow; supplied and persisted
  artifact refs are canonically equal, including metadata;
- the worker command was bound to API context: fixed `/home/user/bucket`, exact
  bundle/review paths, fresh pre-execution SHA-256 checks, no abbreviation,
  duplicate, shell expansion, interpreter substitution, or vendor-wheel override;
- all Stage 2 files and upstream bindings match their paths, sizes, hashes, and strict schemas;
- the manual-SOP parameter semantic snapshot, exact Pause contents, and resume
  checkpoints all match their frozen upstream sources;
- confirmed well inventory matches exactly and the full ordered volume,
  pipette-range, fresh-tip, dead-volume, and capacity checks pass again;
- the generated script contains exactly one block per action and no unbound
  action, network import, dynamic code, or file read;
- the pinned vendored SDK hash is recorded;
- the CLI ran from a fresh empty temporary cwd and its same-process import
  provenance proves `mgi_alphatool.__file__` is under the fresh pinned-wheel
  extraction root;
- static validation passed;
- the network-guarded SDK CLI dry-run passed and `network_attempted=false`;
- the SDK-produced protocol JSON is valid and non-empty;
- every action maps to its script-block hash and one or more actual SDK output
  command indexes and hashes;
- S0-VECTOR, S1-2, S10-*, and S11-0 emit only the operator-pause boundary,
  never liquid/module automation; each exported `waitForResume.params.message`
  and app `pauseMessage` equals the exact hash-bound operator instruction, and
  later machine actions have a confirmed volume/concentration checkpoint;
- the versioned bundle records workflow/source stage, Stage 2 bundle/review and
  all three source hashes; it says `offline_only=true` and `exportable=true`
  only after every preceding check passed, while `publication_status` remains
  `unpublished` pending Stage 3 review.

Any missing proof or mismatch blocks export. A reviewer must not substitute a
handwritten protocol JSON or a legacy fixture.
