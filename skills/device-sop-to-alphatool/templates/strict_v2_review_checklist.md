# Strict Stage 3 Offline Bundle Review

- Workflow id / source stage:
- Frozen Stage 2 bundle id / file SHA-256:
- Stage 2 bundle kind/frozen/output-manifest validation passed: yes / no
- Approved Stage 2 ReviewResult SHA-256 / reviewer run id:
- API persisted reviewer provenance and canonical artifact equality passed: yes / no
- API context CLI binding passed (fixed workspace, exact paths, fresh SHA-256): yes / no
- No duplicate/abbreviated/expanded flags, interpreter substitution, or vendor-wheel override: yes / no
- All three capability/release-readiness gates enabled: yes / no
- Action manifest SHA-256:
- Translation trace SHA-256:
- Restricted device SOP SHA-256:
- Generated script SHA-256:
- Vendored SDK SHA-256:
- SDK import provenance passed (fresh temp cwd + module file under extraction root): yes / no
- SDK output protocol SHA-256:
- Export trace SHA-256:
- Static validation SHA-256 and status:
- Dry-run report SHA-256 and status:
- Network attempted: false / true
- Bound inventory, pipette range, fresh-tip, and capacity checks passed: yes / no
- Semantic snapshot; exact S0-VECTOR/S1-2/S10-*/S11-0 Pauses; and resume checkpoints reviewed: yes / no
- Every waitForResume params.message and app pauseMessage exactly matches its hash-bound operator instruction: yes / no
- Post-Pause Transfer source concentrations are explicitly confirmed: yes / no
- All action-to-script-to-output entries reviewed: yes / no
- Offline-only boundary reviewed: yes / no
- Publication status before this review: unpublished / invalid
- Decision: approve offline export / changes required / blocked
- Reviewer and evidence reference:

Approval means the bundle is eligible for offline handoff. It is not approval
to connect to or execute on a real device.
