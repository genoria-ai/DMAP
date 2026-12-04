# Device SOP: Golden Gate

prepared insert pool plus vector preloaded, add mix and thermocycle; no upstream OMEGA wet process

Manual preload: {'purified_insert_product': 5, 'plasmid_vector': 5}

- prepared_pool_001: 10 uL GoldenGate_mix from A1 to A1
- prepared_pool_002: 10 uL GoldenGate_mix from A1 to B1
- prepared_pool_003: 10 uL GoldenGate_mix from A1 to C1
- prepared_pool_004: 10 uL GoldenGate_mix from A1 to D1

Thermocycler: [{'steps': [{'celsius': 37, 'seconds': 300}, {'celsius': 16, 'seconds': 300}], 'cycles': 30}, {'steps': [{'celsius': 60, 'seconds': 300}], 'cycles': 1}]

Offline SDK build/export; controller and hardware runs are separate evidence.
