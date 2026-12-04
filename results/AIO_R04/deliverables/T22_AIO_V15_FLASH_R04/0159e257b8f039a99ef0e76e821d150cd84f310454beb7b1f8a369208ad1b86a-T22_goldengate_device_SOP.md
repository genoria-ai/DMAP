# Offline device SOP — Golden Gate

Offline SDK build/export only. `physical_run_authorized = false`; no controller submission or hardware execution is implied by this SOP.

## Manual preloads (operator obligation, not robot actions)
- purified_insert_product: 5 uL (preloaded into reaction well(s) ['A1', 'B1', 'C1', 'D1'])
- plasmid_vector: 5 uL (preloaded into reaction well(s) ['A1', 'B1', 'C1', 'D1'])

## Automated transfers (SDK)
- 10 uL GoldenGate_mix from source A1 -> reaction A1 (sample prepared_pool_001, fresh tip)
- 10 uL GoldenGate_mix from source A1 -> reaction B1 (sample prepared_pool_002, fresh tip)
- 10 uL GoldenGate_mix from source A1 -> reaction C1 (sample prepared_pool_003, fresh tip)
- 10 uL GoldenGate_mix from source A1 -> reaction D1 (sample prepared_pool_004, fresh tip)

## Thermocycler program
- run 1: [37C/300s; 16C/300s] x 30 cycle(s)
- run 2: [60C/300s] x 1 cycle(s)
- hold 4C after program

Reaction total: 20 uL. Target IDs: gfp-712, gfp-3056, gfp-6636, gfp-5390, gfp-6413.
