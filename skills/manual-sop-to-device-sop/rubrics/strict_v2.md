# Strict PCA Stage 2 Review Rubric

A build passes only when all checks below are supported by the frozen files:

- both workflow and contract are strict PCA v2-compatible;
- the Stage 1 artifact bundle is frozen, validated, and binds the exact manual
  SOP bytes, while the persisted approved ReviewResult binds that exact
  workflow, bundle id, bundle hash, and completed reviewer run;
- release readiness remains blocked unless every hardware/action/resume
  confirmation has a persisted, API-verifiable receipt rather than only a
  boolean and free-form reference;
- the worker received API context, fixed `/home/user/bucket`, exact six-role
  CLI path bindings, and fresh pre-execution SHA-256 proof with no abbreviation,
  duplicate, expansion, rebasing, or interpreter substitution;
- the parameter manifest is ready with no unresolved values;
- hardware and action bindings contain explicit user confirmation;
- all input and manual-step hashes match observed bytes;
- the embedded protocol-parameter semantic snapshot and hash exactly match the
  ready parameter manifest;
- action/resource IDs are unique and dependencies are topological;
- only Transfer, Mix, Thermocycle, Incubate, Magnet, Wait, and Pause appear;
- every manual SOP step has complete action or confirmed Pause coverage;
- volumes and other execution values are explicit numbers, never formulas or
  runtime placeholders;
- every p200 action is within 3–200 uL and every p1000 action within 10–1000 uL,
  including the bound tip capacity;
- `tip_policy=never` is absent, every pipetting action consumes a fresh tip, and
  no confirmed 96-tip rack is overdrawn;
- every accessed liquid well has confirmed initial/dead/maximum volume data;
  ordered transfers preserve total volume, do not cross source dead volume or
  destination capacity, and mix/thermocycle volumes match current inventory;
- S0-VECTOR vector QC/concentration, S1-2 stock preparation/confirmation,
  every S10-* C505 transformation step, and S11-0 colony-screening confirmation
  are exact-content manual Pauses; no C505 pipette-mixing action appears;
- no machine action appears after an operator Pause without an exact-step-bound,
  user-confirmed resume checkpoint containing a new complete liquid/container
  baseline;
- every Transfer source after a Pause has confirmed actual concentration (or an
  explicit not-applicable declaration), and changed mixtures are not reused as
  sources without another manual checkpoint;
- action resources and device capabilities match;
- validation status is pass and `network_attempted=false`.

Any failed or unprovable item blocks readiness. Reviewers must not repair a
failure by inventing a value or by running a legacy fixture.
