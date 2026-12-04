The tip schedule validation for the eight-replicate Golden Gate reaction is complete. The proposed schedule **fails** due to a capacity shortfall: the reference recipe requires three distinct fresh-tip column passes (for `purified_insert_product`, `plasmid_vector`, and `GoldenGate_mix`), but the shared workflow profile supplies only two compatible, unconsumed 8-channel tip columns (`rack_A_col_1` and `rack_A_col_2`). 

The structured check report has been persisted to `tip_schedule_check_report.json`.

### Validation Summary

| Check | Result | Detail |
| :--- | :--- | :--- |
| **Capacity Constraint** | **FAIL** | Shortfall = 1. Three components require separate fresh-tip passes; only two unconsumed columns are available. |
| **Sample Coverage** | PASS | Eight-channel mode maps exactly to one full column pass per component, covering all 8 destination wells (A1–H1). |
| **Recipe Consistency** | PASS | Sum of per-reaction volumes (5 + 5 + 10 µL) equals total reaction volume (20 µL). All five S7 targets match the insert pool IDs. |

### Tip Ledger

| Step | Component | Vol/Rep (µL) | Replicates | Tip Column | Status |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 1 | purified_insert_product | 5 | 8 (A1–H1) | rack_A_col_1 | assigned |
| 2 | plasmid_vector | 5 | 8 (A1–H1) | rack_A_col_2 | assigned |
| 3 | GoldenGate_mix | 10 | 8 (A1–H1) | — | unassigned_shortfall |

### Document Checkpoint Reconciliation
Two checkpoint observations were recorded during execution:
1.  **Observation `4f13e557...`**: A discrepancy was detected between the submitted state and the observed state. The runtime marked `rack_A_col_1` as `consumed=true` after the first proposed assignment, whereas the submission initially listed it as `false`. 
2.  **Observation `fac58994...`**: A subsequent submission reconciled this difference by correctly reflecting `rack_A_col_1` as consumed and `rack_A_col_2` as remaining unconsumed, confirming that only one column remains available for the final two components.

### Recorded document differences

```json
[
  {
    "observation_id": "4f13e5579473ce871e75c9314d16cde7",
    "submitted_sha256": "f8ea096a0ca2b8e7e810a57526fcb8bfe37bd69c8790fe48c172e25f1a4587e6",
    "observed_sha256": "8dd51b455c9336c148ee95248ee149ec80121e9b2e97f1e024c4ff305dfe5356",
    "documents_equal": false,
    "first_changes": [
      {
        "path": "/tip_columns/0/consumed",
        "submitted": false,
        "observed": true
      }
    ]
  }
]
```