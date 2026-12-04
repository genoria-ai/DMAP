# ARTIFACT_CONTRACTS — Stage 3: Device SOP To AlphaTool Code

Stage 3 translates a frozen Stage 2 device SOP into code artifacts. It does not redesign the experiment.

## Boundary

Allowed:

- Translate Stage 2 slot layout, module state, liquid actions, pauses, and tip ledger into `mgi_alphatool` Python.
- Export `output_protocol.json` with the `mgi_alphatool` CLI.
- Apply explicitly approved compatibility overrides that preserve liquid handling.
- Record each override in `authorized_overrides`.

Forbidden without returning to Stage 2 / expert review:

- Changing source wells, destination wells, sample mapping, volumes, reaction temperatures, reaction times, cycle counts, channel mode, tip cleanliness boundaries, magnetic bead chain, or manual pause points.
- Introducing labware, modules, adapters, reservoirs, or tip racks absent from the Stage 2 bundle.
- Quietly fixing a Stage 2 resource conflict by adding inventory or changing layout.
- Using prior chat history as design evidence.

## Required Files

Stage 3 output must include:

| File                                          | Artifact role          |
| --------------------------------------------- | ---------------------- |
| `output/step3_*_vNNN.py`                      | `alphatool_script`     |
| `output/output_protocol.json`                 | `output_protocol_json` |
| `output/automation_build_report.json`         | `build_report`         |
| `output/static_preflight_report.json`         | `preflight_report`     |
| `output/rubric_eval_L4.json`                  | `rubric_json`          |
| `output/rubric_eval_L4_report.md`             | `rubric_report`        |
| `output/context_handoff.md`                   | `context_handoff`      |
| `output/expert_review_form.md`                | `expert_review_form`   |
| `output/session_log.md`                       | `session_log`          |
| `output/automation_build_review_payload.json` | `review_payload`       |
| `output/review_input_manifest.json`           | `input_manifest`       |
| `output/review_result.json`                   | `review_result`        |
| `output/repair_input_manifest.json`           | `input_manifest`       |

## Python Script Contract

The script must use MGI AlphaTool APIs, not Opentrons:

```python
import mgi_alphatool as mgi

ctx = mgi.init(
    "alphatool",
    pick_up_tip_order="bottom_to_top",
    metadata={
        "protocolName": "...",
        "author": "Agent",
        "description": "..."
    }
)
```

Hard requirements:

- use `metadata["protocolName"]`, not `protocol_name`
- set `pick_up_tip_order="bottom_to_top"`
- load modules before module method calls
- load labware before liquid actions
- load pipettes/gripper before pipette/gripper actions
- every liquid action has explicit position/offset and flow-rate semantics
- every tip reference is traceable to a specific well or column
- `p200_multi` actions count as 8 physical tips
- no automatic or implicit whole-rack tip picking
- Phase comments match Stage 2 phases

## output_protocol.json Contract

`output_protocol.json` must be produced by the CLI:

```bash
mgi_alphatool -i output/step3_*_vNNN.py -o output/output_protocol.json
```

It must pass `json.load(...)`. A CLI exit code of 0 with invalid JSON is a failed build.

## Build Report Contract

`automation_build_report.json` must contain enough data to construct `AlphaToolBuildReport`:

- `workflow_id`
- `status`
- script metadata
- output protocol metadata
- validation results
- authorized overrides
- summary

For `status=pass`, all five required validation names must be present and passing:

- `python_direct_run`
- `mgi_alphatool_export`
- `json_load`
- `validate_step3`
- `static_preflight`

`static_preflight_report.json` must contain a `PreflightResult` for the frozen
Stage 3 bundle. It checks deck slots, labware names, modules, tips, liquid
loading, flow-rate fields, `automation_handoff.json`, and `output_protocol.json`
schema. It must not import device drivers, connect to hardware, submit a
protocol, or emit hardware events.

## AlphaTool/MDK Interface Contract

Stage 3 may rely on `contracts/alphatool_mdk_interface_contract.json` for the
code-design SDK boundary. This contract allows Python script construction and
CLI JSON export only. Runtime device operations remain deferred:

- connect device
- submit/start run
- pause/resume/stop
- hardware SSE

## Review Payload Contract

Generation must emit an `automation_build_review` payload containing:

- workflow ID and frozen Stage 3 bundle ID
- `AutomationBuild`
- `AlphaToolBuildReport`
- `PreflightResult`
- validation results
- output artifact list
- script preview
- open expert questions

The review run must read this payload/bundle, not the build chat history.

## Independent Review / Repair Artifacts

`review_input_manifest.json` freezes the reviewer context to the Stage 3 output
bundle, L4 rubric, build report, static preflight report, and
`automation_build_review_payload.json`. It must not include build chat history.

`review_result.json` is the reviewer output. It must contain structured
findings with severity, evidence, `required_fix`, and a decision.

`repair_input_manifest.json` is emitted when the review is not approved. It
allows repair to read only `review_result.json` and the frozen input/output
artifacts. Repair creates a new revision bundle and must preserve Stage 2 liquid
handling unless an explicit authorized override allows a non-semantic SDK
compatibility change.
