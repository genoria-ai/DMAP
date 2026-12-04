# Stage 1 context sidecar template

The compiler serializes this concept as `stage1_context.json`. It does not edit
the upstream `experiment_context.json`.

```json
{
  "schema_version": "code_design.stage1_context.v1",
  "workflow_id": "<same as protocol parameter manifest>",
  "bundle_id": "<frozen Stage 1 bundle ID>",
  "stage": "manual_sop_review_pending",
  "generated_by": "protocol-to-manual-sop",
  "source_experiment_context": {
    "file": "experiment_context.json",
    "sha256": "sha256:<digest>"
  },
  "source_protocol": {
    "file": "<gene_slug>_experiment_protocol.md",
    "sha256": "sha256:<digest>"
  },
  "parameter_manifest": {
    "file": "protocol_parameter_manifest.json",
    "sha256": "sha256:<digest>"
  },
  "manual_sop": {
    "file": "<gene_slug>_manual_sop.md",
    "validator": {"status": "pass", "exit_code": 0}
  },
  "stage1_bundle": {
    "file": "stage1_bundle_manifest.json",
    "sha256": "sha256:<digest>",
    "frozen": true
  },
  "review_input_manifest": {
    "file": "stage1_review_input_manifest.json",
    "sha256": "sha256:<digest>"
  },
  "next_review": "sop_review",
  "next_skill": null,
  "blocking_condition": "approved Stage 1 ReviewResult is required"
}
```
