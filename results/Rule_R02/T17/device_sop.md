# Device SOP: PCA

PCA setup and thermocycling only; no cleanup/correction/transformation

Manual preload: {'oligo_pool': 1.5}

- mCherry-Gluc_001: 12.5 uL polymerase_mix from A1 to A1
- mCherry-Gluc_001: 11 uL water from A2 to A1

Thermocycler: [{'steps': [{'celsius': 98, 'seconds': 30}], 'cycles': 1}, {'steps': [{'celsius': 98, 'seconds': 10}, {'celsius': 60, 'seconds': 5}, {'celsius': 72, 'seconds': 10}], 'cycles': 30}, {'steps': [{'celsius': 72, 'seconds': 60}], 'cycles': 1}]

Offline SDK build/export; controller and hardware runs are separate evidence.
