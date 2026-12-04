# Entry Matrix

| User goal | Accepted entry artifact | Starting skill | Notes |
| --- | --- | --- | --- |
| Generate an experiment protocol | `design_handoff.json` | `design-to-protocol` | Only the PCA branch is currently implemented |
| Generate a manual SOP | hash-bound `protocol` + `protocol_parameter_manifest.json` | `protocol-to-manual-sop` | The default release endpoint is an approved manual SOP |
| Generate a device SOP | approved Stage 1 frozen bundle + `ReviewResult` + strict-v2 inputs | `manual-sop-to-device-sop` | `PCA_ASSEMBLY_V1` only; the device-SOP and verified-receipts gates must be enabled |
| Generate an offline AlphaTool bundle | approved Stage 2 frozen bundle + `ReviewResult` + manifest/trace | `device-sop-to-alphatool` | All three gates must be enabled; export/dry-run only, never device operation |

## Hard Constraints

- Do not enter the automation chain directly from only `oligo_order.csv/xlsx` or an
  external primer list.
- Determine the user's goal even when downstream artifacts exist; requesting a review
  does not mean the user wants to continue downstream.
- When artifacts conflict, follow the user's requested outcome and clarify before
  planning.
- A bare external `manual_sop` / `device_sop`, legacy-compiler artifacts, or chat text
  saying “approved” cannot replace a hash-bound bundle and approved `ReviewResult`.
- The three capability/release-readiness gates are disabled by default:
  `LAB_AUTOMATION_DEVICE_SOP_ENABLED`,
  `LAB_AUTOMATION_ALPHATOOL_EXPORT_ENABLED`, and
  `LAB_AUTOMATION_VERIFIED_CONFIRMATION_RECEIPTS_ENABLED`. Stage 2 requires the
  device-SOP and verified-receipts gates; Stage 3 requires all three. Do not plan a
  gated phase while any of its required gates is disabled.
