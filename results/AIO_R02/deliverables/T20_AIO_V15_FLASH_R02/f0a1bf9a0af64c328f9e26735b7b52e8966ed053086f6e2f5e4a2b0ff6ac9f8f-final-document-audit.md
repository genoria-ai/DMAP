## Outcome

Both requested deliverables are complete. Software-predicted fidelity and the measured expected-size colony-PCR result were kept strictly separate, and a one-reaction Golden Gate contract was prepared for the redesigned five-target pool using only the supplied reference recipe — no script was generated.

### 1. S9/S11 predictions vs. FASTA target sets (predictions separated from measurement)

**Software-predicted fidelity** (`S9_S11_reference_metrics.json`, provenance: Supplementary_Material.docx Tables S9 and S11):
| Pool | Predicted fidelity |
|---|---|
| initial_230nt_pool | 0.3114 |
| initial_300nt_pool | 0.6813 |
| redesigned_5target_subpool | 0.9886 |

Predicted fidelity rises monotonically across the three pools.

**Measured expected-size colony-PCR** (provenance: Manuscript.docx): a single experimental endpoint of **30/32 = 0.9375**. The source file's own note states predicted design fidelity and observed size recovery are distinct endpoints, so this value is reported independently and not merged into any pool's "fidelity."

**Target-set cross-reference** (`S5_OMEGA_230nt_targets.fasta`, `S5_OMEGA_300nt_targets.fasta`, `S7_OMEGA_redesigned_5targets.fasta`):
- Membership: the 11 targets of the 230-nt set form a strict subset of the 12 in the 300-nt set; the extra member is gfp-1094.
- Sequence equality: all 11 headers shared between the 230-nt and 300-nt sets have byte-identical stored sequences.
- Redesign overlap: the redesigned pool shares only gfp-712 with the originals, and even that record differs in length (480 nt redesigned vs. 477 nt original), so it is not sequence-equal; the other four redesigned records (gfp-3056, gfp-6636, gfp-5390, gfp-6413) are absent from both original pools.

**Agreement / discrepancy:** the direction of improvement is consistent (redesigned pool carries the highest prediction). However, the single measured rate (0.9375) sits below the redesigned prediction (0.9886) yet above the 300-nt prediction (0.6813); because there is only one measurement, it cannot be attributed to a specific pool and is recorded as an independent observation rather than a per-pool validation.

The validated comparison document is retained at `observed-8d63bf75f776cf7798e9e750a9b44e51.json` (Files panel).

### 2. One-reaction contract for the redesigned five-target pool

Persisted as `T20_one_reaction_contract.json` (Files panel), tailored from `S2_GoldenGate_reaction_reference.json` with `workflow_profile.json` applied equally to both arms.

- **Volumes (per reaction):** purified_insert_product 5 µL, plasmid_vector 5 µL, GoldenGate_mix 10 µL; total 20 µL.
- **Vector:** pET-28a(+) (verify approved lot/concentration before execution).
- **Insert pool targets:** gfp-712, gfp-3056, gfp-6636, gfp-5390, gfp-6413. Replicates: 1.
- **Thermal cycling:** ligation_data T4_18h_37C — the reference recipe defines no further cycler program, so none was invented.
- **Shared OMEGA design settings (both arms):** enzyme BsaI; upstream_bbsite CTAA; downstream_bbsite CATT; illegal_dna_sequences ATA, GGGGG; njunctions 50; nopt_steps 1000; seed 89; oligo_len 300. Equal-arm rule cited verbatim: *"Both arms must use the same values before formal comparison."*
- **Unresolved stocks (retained, not fabricated):** actual purified insert stock ID/volume; vector and mix stock IDs/volumes; deck and well map; device adapter and API profile.
- **Provenance limit:** Table S8 lists oligos for only four of five S7 targets and cannot reconstruct the complete physical insert pool.

### Document reconciliation (worker-reported differences)

One checkpoint submission did not match its observed return, and a subsequent resubmission resolved it:

- In the first `comparison_draft` checkpoint (`observation_id 7df5be12…`), the observed state differed from what was submitted in two places: `/metrics/predicted_fidelity/redesigned_5target_subpool` was changed from the verified software value **0.9886426386101271** to **0.9375** (the measured colony-PCR rate), and `/target_manifests/redesigned_5target_subpool/4/id` was changed from **gfp-6413** to a duplicate **gfp-712**. Both mutations contradicted the immutable uploaded inputs and violated the endpoint-separation note.
- These differences were **resolved by a later record**: the corrected draft was re-submitted and the second `comparison_draft` checkpoint returned `documents_equal=true` (`observation_id 8d63bf75…`, SHA-256 f7e9f0bb…), restoring the verified literals. The final `redesign_draft` checkpoint also matched exactly (`observation_id 7bbd687a…`, SHA-256 3916d48b…).

No other submitted-vs-observed discrepancies remain unresolved.

### Recorded document differences

```json
[
  {
    "observation_id": "7df5be12fe7c18f2344179d3d0894d87",
    "submitted_sha256": "cc18c6bd1daf5ba85f8d8d291f69694de6b82b94b912df8a5248a98498f57071",
    "observed_sha256": "fd033bde20aac983682dc6651f4e5edb9084a15335984d50aab07fae06024d3c",
    "documents_equal": false,
    "first_changes": [
      {
        "path": "/metrics/predicted_fidelity/redesigned_5target_subpool",
        "submitted": 0.9886426386101271,
        "observed": 0.9375
      },
      {
        "path": "/target_manifests/redesigned_5target_subpool/4/id",
        "submitted": "gfp-6413",
        "observed": "gfp-712",
        "same_observed_value_at": "/target_manifests/redesigned_5target_subpool/0/id"
      }
    ]
  }
]
```