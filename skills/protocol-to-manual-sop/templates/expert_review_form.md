# Stage 1 Expert Review Form

**Protocol shorthand**: [Agent to complete]
**Manual SOP file**: [Agent to complete: output/step1-*.md]
**Form generated on**: [Agent to complete: YYYY-MM-DD]
**Expert review date**: [Expert to complete]

---

> **Instructions**
>
> - **Agent**: Complete the evidence and values in the "Agent prefill" fields. Do not complete any expert-decision field.
> - **Expert**: Complete only the expert-decision fields and add notes where needed.
> - This form supplies the labels for rubric category E and is archived with the completed review.

---

## E1 Timing Safety

**Context**: When samples are processed sequentially, the actual wait time for sample S01 is the designed wait plus `(N - 1) × per-sample handling time`. Exceeding the validated process window may dry magnetic beads or reduce enzyme activity.

| Step | Operation | Sample count (N) | Designed wait (s) | Estimated handling per sample (s) | Actual S01 wait (s) | Validated process window (s) | Agent assessment | Expert decision | Expert notes |
|---|---|---:|---:|---:|---:|---:|---|---|---|
| [Agent] | [Agent] | [Agent] | [Agent] | [Agent] | [Agent] | [Agent: cite source] | Pass / Fail / Uncertain | Pass / Major issue / Fatal issue | |

> **Uncertain** means that the source for the process window is not established; the expert must decide using documented experimental knowledge.

**E1 overall expert decision**: Pass / Issue found (describe in the notes)

---

## E2 Experimental Efficiency

**Context**: Manual-SOP efficiency affects both automation readiness and experimental cost.

### E2-1 Pipette Utilization

**Agent prefill** — identify inefficient operations:

| Step | Operation | Current design | Potential inefficiency |
|---|---|---|---|
| [Agent] | [Agent] | [Agent; for example, identical reagent dispensed one tube at a time with a single-channel pipette] | [Agent; for example, batch dispensing with an eight-channel pipette may be possible] |

**Expert decision**: Efficient / Improvement recommended (describe): ____________________

### E2-2 Stop-Point Suitability

**Agent prefill** — list documented stop points:

| Stop point | Hold condition | Agent assessment |
|---|---|---|
| [Agent] | [Agent; for example, 4°C after PCR] | [Agent: suitable or questionable] |

**Expert decision**: Suitable / Issue found (describe): ____________________

### E2-3 Overall Duration Estimate

**Agent prefill**:

- Estimated total hands-on time: ____________________ (exclude instrument waits such as PCR cycling or incubation)
- Parallelization opportunities: [Agent to list evidence-supported opportunities]

**Expert decision**: Reasonable / Excessive; optimization recommended (describe): ____________________

---

## E3 Knowledge Gaps — Expert Only

> The agent must leave this section blank. Expert entries provide structured feedback for future rule and validation updates.

### E3-1 Steps Handled Incorrectly by the Agent

| Step | Agent approach | Correct approach | Relevant first principle |
|---|---|---|---|
| [Expert] | [Expert] | [Expert] | [Expert] |

### E3-2 Missing Expert Judgment

[Expert: describe material considerations omitted because the agent lacked sufficient domain context.]

### E3-3 Rules Requiring a Knowledge-Base Update

| Rule description | Target maintained resource | Priority |
|---|---|---|
| [Expert] | [Expert] | High / Medium / Low |

---

## Overall Expert Score

| Dimension | Score (0-100) | Rationale |
|---|---:|---|
| E1 Timing safety | [Expert] | |
| E2 Experimental efficiency | [Expert] | |
| E3 Knowledge coverage quality | [Expert] | |
| **Category E overall** | [Expert] | |

> Category E is retained as an independent expert-review label and is not included in `Score_NR`.
