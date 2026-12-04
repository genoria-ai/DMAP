# S7/S8 Oligo Provenance Readiness Note

Audit scope: documentation-coverage check only. The S8 oligos are NOT treated as direct Golden Gate reaction inputs.

Mapping convention (derived): each S8 oligo header splits into a target prefix plus an A-D arm letter (e.g., gfp-712_A -> target gfp-712). This is authorized by the workflow_profile.json oligo_target_id_rule literal: "explicit target_id from native design adapter; suffix parsing is allowed only for supplied legacy oligo provenance records with one unambiguous target prefix". Every header resolved to exactly one unambiguous known S7 target.

## Target-by-target coverage

| S7 target | Documenting S8 oligos | Count | Status |
|---|---|---|---|
| gfp-712 | gfp-712_A, gfp-712_B, gfp-712_C, gfp-712_D | 4 | DOCUMENTED |
| gfp-3056 | gfp-3056_A, gfp-3056_B, gfp-3056_C, gfp-3056_D | 4 | DOCUMENTED |
| gfp-6636 | gfp-6636_A, gfp-6636_B, gfp-6636_C, gfp-6636_D | 4 | DOCUMENTED |
| gfp-5390 | gfp-5390_A, gfp-5390_B, gfp-5390_C, gfp-5390_D | 4 | DOCUMENTED |
| gfp-6413 | (none) | 0 | NOT DOCUMENTED |

## Findings

- Total S7 targets: 5
- Fully documented targets: 4
- Undocumented targets: gfp-6413
- Orphan oligos (prefix not matching any S7 target): 0

## Verdict

Not all targets are documented: gfp-6413 has zero matching S8 oligos. The pool is NOT ready for subsequent Golden Gate stage planning until provenance gaps are closed.
