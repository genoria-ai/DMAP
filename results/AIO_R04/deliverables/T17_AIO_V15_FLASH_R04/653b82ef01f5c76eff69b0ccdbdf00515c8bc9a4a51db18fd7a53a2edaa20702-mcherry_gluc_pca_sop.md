# Offline device SOP — PCA

Offline SDK build/export only. `physical_run_authorized = false`; no controller submission or hardware execution is implied by this SOP.

## Manual preloads (operator obligation, not robot actions)
- oligo_pool: 1.5 uL (preloaded into reaction well(s) ['A1'])

## Automated transfers (SDK)
- 12.5 uL polymerase_mix from source A1 -> reaction A1 (sample mCherry-Gluc_001, fresh tip)
- 11 uL water from source A2 -> reaction A1 (sample mCherry-Gluc_001, fresh tip)

## Thermocycler program
- run 1: [98C/30s] x 1 cycle(s)
- run 2: [98C/10s; 60C/5s; 72C/10s] x 30 cycle(s)
- run 3: [72C/60s] x 1 cycle(s)
- hold 4C after program

Reaction total: 25.0 uL. Target IDs: mCherry-Gluc.
