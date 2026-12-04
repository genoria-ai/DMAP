# SOP Writing Standards — Manual-Operation Sentence Patterns

> **Reference status:** This translated document is a historical writing source,
> not a runtime harness resource. The deterministic Stage 1 compiler, registered
> rubric, validator, hash-bound parameter policy, and current workflow artifacts
> define product behavior.

> **Goal:** An operator must be able to complete the experiment by following the SOP sentence by sentence, without making additional decisions or calculations.

---

## 1. Core Principles

### Make Every Step Self-Contained

Every operation must state:

| Element | Example |
| --- | --- |
| Tool | Use a **P10 pipette** |
| Tip type | Fit a **new 10 μL filtered tip** |
| Source | From **Tube#Oligo-1** |
| Amount | Aspirate **5.0 μL** of oligo solution |
| Aspiration method | Aspirate slowly against the wall |
| Destination | Dispense into **Tube#Oligo-Pool** |
| Dispensing method | Dispense slowly against the wall, then blow out |
| Completion action | → Discard the tip |

### Prohibited Wording

| ❌ Prohibited | ✅ Required |
| --- | --- |
| “Aspirate an appropriate amount” | “Aspirate 5.0 μL” |
| “Mix” | “Vortex three times for 3 s each → pulse-spin at 1000–2000 rpm for 1–3 s” |
| “Add to the tube” | “Dispense into **Tube#PCA-Rxn**” |
| “Repeat step S1-1” | Write every procedural detail in full |
| “Same as above” / “Follow the previous procedure” | Rewrite every step in full |
| “And so on” | Write the complete procedure for each tube |

---

## 2. Standard Sentence Patterns

### 2.1 Pipette Transfer

```
Using [pipette] fitted with a new [N] μL filtered tip, aspirate [V] μL of
[reagent] from [source Tube#] ([aspiration parameters]). Dispense into
[destination Tube#] ([dispensing parameters], blow out). → Discard the tip.
```

**Aspiration parameters:**

| Situation | Parameters |
| --- | --- |
| Routine aqueous reagent | Aspirate slowly against the wall |
| Small enzyme volume (≤2 μL) | Aspirate slowly against the wall and pause below the liquid surface for 1 s |
| Beads or viscous reagent | Aspirate slowly against the wall and pause below the liquid surface for 2 s |

**Dispensing parameters:**

| Situation | Parameters |
| --- | --- |
| Routine transfer | Dispense slowly against the wall, then blow out |
| Enzyme added last | Dispense slowly against the wall, then blow out |

### 2.2 Vortex Mixing

```
**Mix:** Close the cap securely → vortex three times for 3 s each →
pulse-spin at 1000–2000 rpm for 1–3 s → place on ice.
```

### 2.3 Gentle-Flick Mixing for Enzyme-Containing Systems

```
**Mix:** Close the cap securely → gently flick the tube three times →
pulse-spin at 1000–2000 rpm for 1–3 s → place on ice until loading.
```

Do not vortex an enzyme-containing system.

### 2.4 Adding Beads

```
Using a P100 pipette fitted with a new 100 μL filtered tip, aspirate [N].0 μL
of bead suspension from **Tube#MGIEasy-Beads** slowly against the wall and
pause below the liquid surface for 2 s. Dispense slowly against the wall into
**Tube#X**. → Discard the tip.

**Mix:** Close the cap securely → vortex five times for 3 s each, confirming
that beads and sample are homogeneous → pulse-spin at 1000–2000 rpm for
1–3 s → incubate for 5 min at room temperature in a PCR-tube rack, not on a
magnetic rack.
```

### 2.5 Magnetic Separation

```
Place **Tube#X** on the magnetic rack for 5 min, until the beads are fully
collected against the tube wall and the liquid is clear.
```

### 2.6 Ethanol Wash

```
Using a P200 pipette fitted with a new 200 μL filtered tip, aspirate 200.0 μL
of freshly prepared 80% ethanol from **Tube#80%-EtOH** at medium speed.
Dispense down the wall of **Tube#X**, avoiding direct impact on the bead pellet.
→ Discard the tip.

Wait 30 s. Using a P200 pipette fitted with a new 200 μL filtered tip, remove
all 200 μL of ethanol from **Tube#X**, aspirating against the wall from the side
opposite the bead pellet. → Discard the tip.
```

### 2.7 Drying Beads

```
Keep **Tube#X** on the magnetic rack with the cap open until the bead surface
has no visible sheen but has not cracked. This usually takes 1–3 min.
Do not overdry the beads.
```

### 2.8 Eluting DNA

```
Remove **Tube#X** from the magnetic rack. Using a P100 pipette fitted with a
new 100 μL filtered tip, aspirate [V].0 μL of nuclease-free water from
**Tube#NFwater** at medium speed. Dispense against the wall of **Tube#X**,
directing the liquid onto the beads. → Discard the tip.

**Resuspend:** Close the cap securely → vortex five times for 3 s each,
confirming complete bead resuspension → pulse-spin at 1000–2000 rpm for
1–3 s → incubate for 5 min at room temperature.
```

### 2.9 PCR Program Table

```
Confirm that the thermocycler's heated lid is preheated to 105°C. Load
**Tube#X** and run:

| PCR step | Temperature | Time | Cycles | Note |
| --- | --- | --- | --- | --- |
| Heated lid | 105°C | Hold | — | Enabled throughout |
| Initial denaturation | 98°C | 30 sec | 1 | One time |
| **Denaturation** | **98°C** | **10 sec** | **↕** | **↕ Cycle body begins** |
| **Annealing** | **60°C** | **5 sec** | **↕** | **↕ 30 cycles total** |
| **Extension** | **72°C** | **[N] sec** | **↕** | **↕ Cycle body ends** |
| Final extension | 72°C | 1 min | 1 | One time |
| Hold | 4°C | Hold | — | Program complete |
```

### 2.10 Stop Points

```
🟢 **Optional stop point:** Store [Tube#X] at -20°C for [≤N weeks].
```

```
⚠️ **Continue immediately:** [Reason]. Do not pause here.
```

---

## 3. Pipette Selection Reference

| Aspirated volume | Pipette | Tip specification |
| --- | --- | --- |
| 0.5–10 μL | P10 | 10 μL filtered tip |
| 1–20 μL | P20 | 10 μL or 20 μL filtered tip |
| 10–100 μL | P100 | 100 μL filtered tip |
| 20–200 μL | P200 | 200 μL filtered tip |
| 200–1000 μL | P1000 | 1000 μL tip |

---

## 4. Standard Oligo Pool Preparation

In Phase 1 S1-2, write a complete independent operation for every oligo:

```
1. Using a P20 pipette fitted with a new 10 μL filtered tip, aspirate 5.0 μL
   of oligo solution from **Tube#Oligo-1** slowly against the wall. Dispense
   slowly against the wall into **Tube#Oligo-Pool**, then blow out.
   → Discard the tip.

2. Using a P20 pipette fitted with a new 10 μL filtered tip, aspirate 5.0 μL
   of oligo solution from **Tube#Oligo-2** slowly against the wall. Dispense
   slowly against the wall into **Tube#Oligo-Pool**, then blow out.
   → Discard the tip.

[Continue until all N oligos have been written explicitly.]
```

For N oligos, write N independent steps and use a new tip in every step.
