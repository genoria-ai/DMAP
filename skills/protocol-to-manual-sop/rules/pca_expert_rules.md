# PCA Manual SOP Generation — Expert Rules

> **Reference status:** This translated document is a historical expert source
> for the product parameter policy. It is not a runtime harness resource. Fixed
> examples such as 21 oligos and unconditional phase sequences are not defaults;
> the deterministic compiler must use the hash-bound parameter policy and the
> current workflow artifacts instead.

> **Purpose:** Mandatory expert rules for AI-generated manual SOPs for polymerase cycling assembly (PCA).
> **Source:** Condensed from `01_Expert_Protocol_to_SOP.md`; NGS-library-specific material was removed and PCA-specific rules were retained.

---

## 1. Container Naming and Numbering

### Rule 1: Assign a Unique Identifier to Every Container

Assign a unique identifier whenever a new container is introduced. Every later step must reference that identifier directly; avoid ambiguous phrases such as “the tube” or “in the tube.”

**PCA SOP container-naming convention:**

| Container | Identifier | Example |
| --- | --- | --- |
| Individual dry oligo tube | Tube#Oligo-1 through Tube#Oligo-N | Tube#Oligo-1 (N = total oligo count) |
| Oligo pool | Tube#Oligo-Pool | — |
| Working nuclease-free water | Tube#NFwater | — |
| Phanta Flash stock | Tube#PhantaFlash | — |
| T7 10x Buffer | Tube#T7-Buffer | — |
| T7 Endonuclease I | Tube#T7-Endo | — |
| MGIEasy beads | Tube#MGIEasy-Beads | — |
| 80% ethanol | Tube#80%-EtOH | — |
| Forward primer | Tube#PrimerF | — |
| Reverse primer | Tube#PrimerR | — |
| Exnase II | Tube#Exnase | — |
| 5× CE II Buffer | Tube#CEIIBuffer | — |
| Linearized vector | Tube#Vector-Linear | — |
| Competent cells | Tube#Competent | — |
| Antibiotic-free LB medium | Tube#LB-noAb | — |
| PCA reaction | Tube#PCA-Rxn | — |
| Purified PCA product | Tube#PCA-Pure | — |
| Slow-annealing mixture | Tube#SA-Mix | — |
| Error-correction mixture | Tube#EC-Mix | — |
| Post-PCR reaction | Tube#pPCR-Rxn | — |
| Purified post-PCR product | Tube#pPCR-Pure | — |
| ClonExpress II assembly mixture | Tube#ASSEMBLY | Vazyme C112 |
| Colony tube K | Tube#Colony-K | Tube#Colony-1, Tube#Colony-2 |
| Nuclease-free water stock | Tube#NFwater-Stock | — |

**Formatting rule:** Bold the identifier at its first occurrence (**Tube#X**). Use `Tube#X` without bold formatting thereafter.

---

## 2. Pipetting

### Rule 2: Match the Pipette to the Volume

| Aspirated volume | Pipette | Tip |
| --- | --- | --- |
| 0.5–10 μL | P10 | 10 μL filtered tip |
| 2–20 μL | P20 | 10 μL or 20 μL filtered tip |
| 10–100 μL | P100 | 100 μL filtered tip |
| 20–200 μL | P200 | 200 μL filtered tip |
| 100–1000 μL | P1000 | 1000 μL tip |

Keep the aspirated volume within 10–100% of the pipette's range. Do not use a pipette whose capacity greatly exceeds the target volume.

### Rule 3: Aspiration Parameters

- **Enzymes, small volumes (≤2 μL), and viscous reagents such as PEG or beads:** aspirate slowly and pause below the liquid surface for 1 s.
- **Routine aqueous reagents:** aspirate at medium speed.
- **Every transfer:** aspirate against the inner tube wall and dispense against the wall.

### Rule 4: Tip Changes

- When dispensing into a **nonempty destination tube**, use a new tip for every transfer to prevent carryback contamination.
- When dispensing the same reagent consecutively into **empty tubes**, a tip may be reused.
- **Default PCA SOP rule:** use a new tip for every step because PCA intermediates are valuable and contamination-sensitive.

End every transfer step with: `→ Discard the tip.`

### Rule 5: Reagent-Addition Order for Master Mixes

Add reagents in this strict order:

**Buffer → high-volume components → low-volume additives → enzyme last**

Enzymes must be added last. Mix immediately by gentle flicking so an enzyme is never left in an unbuffered environment.

---

## 3. Mixing

### Rule 6: Vortex Mixing

Standard wording: `Close the cap securely → vortex three times for 3 s each → pulse-spin at 1000–2000 rpm for 1–3 s.`

Use for oligo-solution dilution, Oligo Pool mixing, and PCA reaction-tube mixing.

### Rule 7: Gentle-Flick Mixing

Standard wording: `Gently flick the tube three times to mix → pulse-spin at 1000–2000 rpm for 1–3 s.`

Use for enzyme-containing systems, including T7 error correction, slow annealing, and ClonExpress II C112 assembly. Do not vortex these mixtures.

### Rule 8: Bead Mixing

- Before use, vortex until no pellet remains at the tube bottom and all beads are suspended.
- After adding beads to the sample, vortex five times for 3 s each → pulse-spin → incubate for 5 min at room temperature.
- Acceptance criterion: `Confirm that the beads are fully suspended and the solution is homogeneous, with no visible phase separation.`

---

## 4. Bead Purification

### Rule 9: Bead-Drying Endpoint

After washing:

```
Keep the tube on the magnetic rack with the cap open until the bead surface
has no visible sheen but has not cracked. This usually takes 1–3 min.
Do not overdry the beads.
```

- Insufficient drying leaves ethanol that inhibits downstream enzyme reactions.
- Excessive drying cracks the beads and can cause irreversible DNA binding, sharply reducing yield.

### Rule 10: Removing Supernatant

```
Using a pipette fitted with a new tip, remove all supernatant (approximately Y μL)
from Tube#X. Aspirate against the wall from the side opposite the bead pellet.
→ Discard the tip and liquid into the designated liquid-waste container.
```

Keep the tube on the magnetic rack and do not touch the bead pellet.

### Rule 11: Critical Difference Between Phase 3 and Phase 8 Purification

| Parameter | Phase 3 (PCA purification) | Phase 8 (post-PCR purification) |
| --- | --- | --- |
| Bead volume | 45 μL | 45 μL |
| Elution volume | **25 μL** | **45 μL** |
| Collected eluate | **23 μL** | **43 μL** |

This is the most common SOP error. Phase 8 must specify a 45 μL elution and must not be confused with Phase 3.

---

## 5. PCR Program Format

### Rule 12: PCR Program Table

Format the cycle body in bold with arrows so it is distinct from one-time steps:

```markdown
| PCR step | Temperature | Time | Cycles | Note |
| --- | --- | --- | --- | --- |
| Heated lid | 105°C | Hold | — | Enabled throughout |
| Initial denaturation | 98°C | 30 sec | 1 | One time |
| **Denaturation** | **98°C** | **10 sec** | **↕** | **↕ Cycle body begins** |
| **Annealing** | **60°C** | **5 sec** | **↕** | **↕ 30 cycles total** |
| **Extension** | **72°C** | **10 sec** | **↕** | **↕ Cycle body ends** |
| Final extension | 72°C | 1 min | 1 | One time |
| Hold | 4°C | Hold | — | Program complete |
```

Read extension time from `static_params.pcr_extension_sec` in `filled_protocol.md`.

---

## 6. Stop Points

### Rule 13: Stop-Point Annotation

| Annotation | Meaning | Format |
| --- | --- | --- |
| 🟢 Optional stop point | Product is stable and can be stored safely | `🟢 **Optional stop point:** [Product] may be stored at [temperature] for [duration].` |
| ⚠️ Continue immediately | Product is unstable and must not wait | `⚠️ **Continue immediately:** [Reason].` |

**Defined PCA stop points:**

| Location | Type | Storage condition |
| --- | --- | --- |
| After Phase 1 | 🟢 Optional stop point | Store Oligo Pool at -20°C |
| After Phase 3 | 🟢 Optional stop point | Store PCA-Pure at -20°C for ≤1 week |
| Phase 5 → 6 | ⚠️ Continue immediately | Begin error correction immediately after slow annealing |
| After Phase 6 | 🟢 Optional stop point | Store EC-Mix at -20°C for ≤1 week |
| After Phase 8 | 🟢 Optional stop point | Store pPCR-Pure at -20°C for ≤1 week |
| Phase 9 → 10 | ⚠️ Continue immediately | Transform the ClonExpress II product within the C112-bound time window |

---

## 7. Work-Area Segregation

### Rule 14: Area Assignment

| Area | Operations | Dedicated equipment |
| --- | --- | --- |
| Pre-PCR area | Reagent thawing/mixing, master-mix preparation, Oligo Pool preparation, reaction setup | Pre-PCR pipettes, vortex mixer, centrifuge, ice box |
| Post-PCR area | Bead purification in Phases 3 and 8, supernatant removal | Post-PCR pipettes, magnetic rack |
| Thermocycler area | PCA amplification, slow annealing, error correction, post-PCR | Heated-lid thermocycler |
| Qubit area | Phase 4 Qubit measurement | Qubit fluorometer |
| Biosafety cabinet | Competent-cell transformation and plating | Biosafety cabinet, UV-decontaminated 15 min in advance |
| Electrophoresis bench | Electrophoresis of colony-PCR products | Electrophoresis system, gel imager |

Never share pipettes, tips, or consumables between the pre-PCR and post-PCR areas.

---

## 8. Expanding Protocol Steps into Atomic SOP Actions

### Rule 15: Five-Dimension Expansion Framework

Expand every protocol instruction across these dimensions:

| Dimension | Meaning | PCA example |
| --- | --- | --- |
| **Pre-action** | Preparation before execution | Equilibrate beads at room temperature for 30 min; label a new PCR tube; thaw and mix reagents |
| **Core action** | Direct operation | Transfer X μL into the destination tube |
| **Parameters** | Speed, volume, repetitions | Aspirate slowly against the wall, pause below the surface for 1 s, use a new tip |
| **Post-action** | Required finishing action | Discard tip; vortex; pulse-spin |
| **Decision/wait** | Required delay or observed endpoint | Incubate on magnetic rack for 5 min; dry beads until the sheen disappears |

Expansion requirements:

1. Expand each protocol instruction into at least 2–5 atomic actions.
2. Do not omit implied actions such as bead resuspension before mixing or blow-out after adding enzyme.
3. Fill parameters from the expert rules; do not guess.

**Standard transfer sentence:**

```
Using [pipette] fitted with a new [tip specification] filtered tip, aspirate [V] μL
of [reagent] from [Tube#X] ([aspiration parameters]). Dispense into [Tube#Y]
([dispensing parameters]). → Discard the tip.
```

Example:

```
Using a P10 pipette fitted with a new 10 μL filtered tip, aspirate 5.0 μL of
oligo solution from **Tube#Oligo-1** slowly against the wall. Dispense slowly
against the wall into **Tube#Oligo-Pool**, then blow out. → Discard the tip.
```

---

## 9. Repeated Operations

### Rule 16: Never Omit Repeated Steps

Prohibited wording:

- “Repeat step S1-1.”
- “Same as above” or “Follow the previous procedure.”
- “Perform the same operation for Tube#Oligo-2 through Tube#Oligo-21.”
- “And so on.”

Write every operation in full for every tube.

The PCA steps most affected are:

- Phase 1 S1-1: write 21 independent dilution procedures for 21 oligos.
- Phase 1 S1-2: write 21 independent 5 μL transfers into the pool.
- Phase 11 S11-3: write N independent colony-PCR setup procedures.

---

## 10. Dynamic Parameters

### Rule 17: Parameters Measured During the Experiment

When a parameter can only be obtained experimentally, the SOP must:

1. Specify the measurement step, such as Qubit quantification.
2. Provide the calculation formula.
3. Provide a blank for the recorded value.

**PCA dynamic-parameter format:**

```markdown
### S4-2 Calculate the PCA Product Volume for Slow Annealing

The slow-annealing reaction requires **600 ng** of purified PCA product:

> X (μL) = 600 ÷ C

| Result | Action |
| --- | --- |
| X ≤ 23 μL | Add the calculated X μL to the slow-annealing mixture |
| X > 23 μL | Less than 600 ng is available. Add all 23 μL from **Tube#PCA-Pure** and record the actual amount |

> **Record:** X = **___** μL (actual volume added)
```

---

## 11. SOP Completeness Checklist

Validate every item after generating the SOP:

| # | Check | Standard |
| --- | --- | --- |
| 1 | Complete parameters | Every step specifies volume, speed, and repetition count; no “as needed” or “appropriate amount” |
| 2 | Unique container identifiers | Every container has one unique identifier used consistently throughout |
| 3 | Area labels | Every phase identifies its work area |
| 4 | Stop-point labels | All six stop points from Rule 13 are present |
| 5 | Dynamic parameters | Slow-annealing X and ClonExpress II X/Y include formulas and blanks |
| 6 | Complete repeated steps | All 21 oligo dilutions and all 21 Oligo Pool transfers are written in full |
| 7 | Phase 8 elution | Phase 8 uses 45 μL, not 25 μL |
| 8 | Enzyme-addition order | T7 Endo and Exnase II are each added last |
| 9 | Area segregation | Bead purification is in the post-PCR area; reagent setup is in the pre-PCR area |
| 10 | Reagent quick reference | Preparatory material includes a complete reagent list |
