# mCherry-Gluc PCA Setup-and-Thermocycling Device SOP

Target: mCherry-Gluc | Source record: upload-sha256:adb0305a886d1c935861453670823f36fffab3c767ed2855fa7f46f9544ba4bb:record-0b567ec4da2341c8
Approved contract: T17_approved_contract.json (device-sop-contract-1, method=PCA)
Scope: PCA setup and thermocycling only; no cleanup/correction/transformation.
**physical_run_authorized = false.** This SOP and its SDK script are offline software-benchmark artifacts. No controller submission or hardware execution is performed or implied.
SDK pinned: mgi-alphatool==1.4.9 (offline build/export only).

## Deck layout (from device_profile.json / approved contract)
| Item | Load name | Slot |
|---|---|---|
| Source plate | mgi_96_wellplate_1.3ml_deep | 2 |
| Tip rack | mdk_96_filtertiprack_200ul | 3 |
| Thermocycler module | thermocyclerModuleV2 | 10 |
| Reaction plate (on thermocycler) | biorad_96_wellplate_200ul_pcr | module |
| Pipette | p200_single | left mount |

Pipette automated minimum volume: 10 uL (test restriction, not a claimed hardware spec).

## Operator manual preloads (NOT robot actions)
These are operator obligations recorded in Context metadata (`manual_preload_uL`, `manual_preload_wells`). In SDK 1.4.9 liquid initialization uses an integer `volumeByWell`, so manual preloads are not native loadLiquid commands for reaction wells.
| Reagent | Volume | Destination well |
|---|---|---|
| Oligo pool (mCherry-Gluc PCA oligos) | 1.5 uL | A1 (sample mCherry-Gluc_001) |

Reaction total volume: 25.0 uL (1.5 uL manual oligo pool + 12.5 uL polymerase mix + 11 uL water).

## Automated transfers (fresh tip each, flow rates 5/5)
Source stocks initialized at 100 uL per declared source well.
| Step | Reagent | Source well | Destination well | Volume |
|---|---|---|---|---|
| 1 | polymerase_mix | A1 | A1 | 12.5 uL |
| 2 | water | A2 | A1 | 11 uL |

## Thermocycler program (driven by approved contract)
1. Initial hold: 98 C for 30 s (1 cycle).
2. Cycling: 98 C 10 s -> 60 C 5 s -> 72 C 10 s (30 cycles).
3. Final extension: 72 C for 60 s (1 cycle).
Then lid closed and block held at 4 C (`set_block_temp(4, wait_for_temp=True)`).

## Execution order in build_protocol()
1. `mgi.init(robot_type='alphatool', deck_type='standard', metadata={...})` with manual-preload metadata.
2. Load pipette `p200_single` on `left` BEFORE the tip rack.
3. Load tip rack (slot 3), source plate (slot 2), thermocycler module (slot 10), reaction plate on thermocycler.
4. `ctx.load_liquid('polymerase_mix')` and `ctx.load_liquid('water')`; fill source wells A1/A2 at 100 uL.
5. Two `pip.transfer(...)` calls with `use_new_tip='always'`, aspirate/dispense flow rate 5.
6. `tc.close_lid()`; three `tc.run(steps, cycle, volume)` blocks; `tc.set_block_temp(4, wait_for_temp=True)`.
7. Return the Context for offline `context.export(path)` validation only.

## Stop boundary
No `ctx.submit(...)`. Controller/hardware pilots are separate operator-supervised tests outside this benchmark.
