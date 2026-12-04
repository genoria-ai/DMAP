# REVIEW_REPAIR_CONTRACT — Stage 3 Independent Review And Repair

Stage 3 review and repair are separate artifact-only runs. They do not inherit
the Stage 3 build chat, reviewer chat, or session log as prompt memory.

## Review Input

`review_input_manifest.json` is the only entrypoint for an independent review
run. It declares:

- frozen Stage 3 output bundle artifacts
- L4 rubric artifacts
- build and static preflight validator reports
- `automation_build_review_payload.json`

The reviewer may read only files listed in `allowed_artifacts`. The build
script may prepare a `requires_review` placeholder when mechanical checks pass,
but it must not mark the bundle approved. The independent reviewer output must
be structured `ReviewResult` JSON:

```json
{
  "reviewed_bundle_id": "bundle_workflow_gfp_alphatool_v001",
  "decision": "changes_requested",
  "findings": [
    {
      "severity": "major",
      "title": "Validation step not passing",
      "description": "mgi_alphatool_export failed.",
      "criterion_id": "mgi_alphatool_export",
      "evidence_artifacts": [],
      "evidence": [],
      "required_fix": "Repair the Stage 3 bundle until export passes.",
      "blocks_approval": true
    }
  ],
  "required_fix_summary": "Repair findings using frozen artifacts only."
}
```

Blocking findings require both evidence and `required_fix`.

## Repair Input

`repair_input_manifest.json` is produced only when review is not approved. It
declares:

- `review_result.json`
- frozen Stage 3 input/output artifacts
- rubric and validator reports needed to verify the repair

The repair run must not read reviewer discussion or build chat. It reads
structured findings and creates a new revision bundle instead of mutating the
reviewed bundle.

If mechanical checks pass and no findings are available yet, the repair
manifest remains `pending_review`; no repair run should start until an
independent reviewer returns `changes_requested`.

## Non-Negotiable Boundary

Stage 3 repair must not redesign Stage 2. Any SDK compatibility adjustment must
be recorded as an `authorized_override` and must preserve liquid handling:
source/destination wells, volumes, sample mapping, temperatures, timing, cycles,
tip cleanliness boundaries, channel mode, magnetic workflow, and pause points.
