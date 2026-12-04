# Rubric L2 — PCA protocol to manual SOP

This rubric evaluates a frozen `PCA_ASSEMBLY_V1` Stage 1 candidate. The source
protocol and ready parameter manifest are the evidence anchors. Historical
golden fixtures are not scoring inputs.

## Hard gates

Any failed hard gate makes the candidate fail regardless of presentation.

| ID | Gate | Pass condition |
|---|---|---|
| G2-A1 | Phase structure | At least one explicit `## Phase N` and all selected protocol branches represented |
| G2-A2 | Numbered operations | Actionable operations have stable phase/step identifiers |
| G2-A3 | No omitted language | No “same as above”, vague quantity, or implicit repeated operation |
| G2-A4 | Manifest integrity | Ready shared contract, all source hashes and product policy hash match |
| G2-A5 | Identity integrity | Exact FASTA/design/count alignment; present V3 identity is lineage-bound |
| G2-A6 | Branch integrity | Error-correction content exactly matches correction-plan decision |
| G2-A7 | Validation | Product validator exits 0; skipped validation never passes |

## Parameter criteria

| ID | Weight | Criterion |
|---|---:|---|
| P2-A1 | 3 | Gene length, primer count, vector identity and length match the manifest |
| P2-A2 | 3 | PCA volume, cycles, annealing and extension match provenance-bound values |
| P2-A3 | 3 | Colony-PCR annealing, cycles and extension match provenance-bound values |
| P2-A4 | 3 | Oligo-pool volume is correct and consistent throughout the SOP |
| P2-A5 | 3 | ClonExpress II C112 pmol/mass arithmetic uses retained-backbone/Post-PCR lengths and dynamic volumes remain formulas |
| P2-A6 | 2 | PCR programs include all temperatures, times, cycles, final extension and hold |
| P2-A7 | 2 | QC thresholds and stopping points are explicit and do not invent measurements |

## Execution-quality criteria

| ID | Weight | Criterion |
|---|---:|---|
| E2-B1 | 3 | Container definitions and references are unambiguous |
| E2-B2 | 3 | Pipetting specifies source, destination, volume, compatible tool and tip handling |
| E2-B3 | 3 | Enzyme order, mixing, magnetic separation and timing are physically coherent |
| E2-B4 | 2 | Operation area and expected duration appear for every phase |
| E2-B5 | 2 | Dynamic records, QC records and exception handling are usable by an operator |
| E2-B6 | 2 | Remaining physical-material assumptions are surfaced for expert review |

## Score

Use weights 3 for high and 2 for medium criteria:

```text
Score_NR = hard_gate_pass * 100 * sum(weight * score) / sum(weight)
```

Each score is in `[0, 1]`. A build candidate may be submitted for independent
review only when every hard gate passes and `Score_NR >= 80`. Automated compiler
output currently records a deterministic 100 only when the product validator
passes; the expert review may still request changes on execution-quality items.

## Independent review result

The reviewer records findings against the exact frozen bundle ID. Major or
fatal findings block approval. An approved Stage 1 review confirms only the
manual SOP candidate; it does not enable device conversion or hardware use.
