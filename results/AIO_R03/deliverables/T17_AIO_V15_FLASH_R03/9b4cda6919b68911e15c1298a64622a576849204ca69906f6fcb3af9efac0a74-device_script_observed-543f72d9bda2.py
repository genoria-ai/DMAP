# Offline AlphaTool SDK protocol authored from the approved device contract.
# Offline SDK build/export only: no controller submission, no hardware run.
# One literal BENCHMARK_CONTRACT (== approved contract) drives build_protocol().
BENCHMARK_CONTRACT = {'contract_schema': 'device-sop-contract-1',
 'protocol': 'PCA',
 'target_ids': ['mCherry-Gluc'],
 'samples': [{'sample_id': 'mCherry-Gluc_001',
              'target_ids': ['mCherry-Gluc'],
              'destination': 'A1'}],
 'manual_preload_uL': {'oligo_pool': 1.5},
 'source_wells': {'polymerase_mix': 'A1', 'water': 'A2'},
 'transfers': [{'sample_id': 'mCherry-Gluc_001',
                'reagent': 'polymerase_mix',
                'source': 'A1',
                'destination': 'A1',
                'volume_uL': 12.5,
                'method': 'transfer'},
               {'sample_id': 'mCherry-Gluc_001',
                'reagent': 'water',
                'source': 'A2',
                'destination': 'A1',
                'volume_uL': 11,
                'method': 'transfer'}],
 'thermocycler_runs': [{'steps': [{'celsius': 98, 'seconds': 30}], 'cycles': 1},
                       {'steps': [{'celsius': 98, 'seconds': 10},
                                  {'celsius': 60, 'seconds': 5},
                                  {'celsius': 72, 'seconds': 10}],
                        'cycles': 30},
                       {'steps': [{'celsius': 72, 'seconds': 60}], 'cycles': 1}],
 'reaction_total_uL': 25.0,
 'device': {'robot_type': 'alphatool',
            'deck_type': 'standard',
            'pipette': {'load_name': 'p200_single',
                        'mount': 'left',
                        'automated_min_volume_uL': 10,
                        'minimum_is_test_restriction_not_claimed_hardware_spec': True},
            'deck': {'source_plate': {'load_name': 'mgi_96_wellplate_1.3ml_deep', 'slot': 2},
                     'tiprack': {'load_name': 'mdk_96_filtertiprack_200ul', 'slot': 3},
                     'thermocycler': {'load_name': 'thermocyclerModuleV2', 'slot': 10},
                     'reaction_plate': {'load_name': 'biorad_96_wellplate_200ul_pcr',
                                        'module': 'thermocycler'}},
            'source_initial_uL': 100},
 'scope': 'PCA setup and thermocycling only; no cleanup/correction/transformation',
 'physical_run_authorized': False}


import mgi_alphatool as mgi


def build_protocol():
    """Return a real offline AlphaTool Context realizing BENCHMARK_CONTRACT.

    Offline SDK build/export only; no controller or hardware call is issued.
    """
    c = BENCHMARK_CONTRACT
    device = c["device"]
    deck = device["deck"]
    ctx = mgi.init(
        device["robot_type"],
        deck_type=device["deck_type"],
        metadata={
            "protocol_name": "Offline " + c["protocol"],
            "description": "Offline SDK build/export only; physical_run_authorized=False",
            "sample_targets": {s["sample_id"]: s["target_ids"] for s in c["samples"]},
            "manual_preload_uL": c["manual_preload_uL"],
            "manual_preload_wells": {s["sample_id"]: s["destination"] for s in c["samples"]},
        },
    )
    # Load the pipette before its tip rack (public interface ordering).
    sources = ctx.load_labware(deck["source_plate"]["load_name"], deck["source_plate"]["slot"])
    pip = ctx.load_pipette(device["pipette"]["load_name"], device["pipette"]["mount"])
    tips = ctx.load_labware(deck["tiprack"]["load_name"], deck["tiprack"]["slot"])
    tc = ctx.load_module(deck["thermocycler"]["load_name"], deck["thermocycler"]["slot"])
    plate = tc.load_labware(deck["reaction_plate"]["load_name"])
    # Declared source stocks initialized at the deck's source wells.
    for reagent, well in c["source_wells"].items():
        liquid = ctx.load_liquid(reagent)
        sources[well].fill_liquid(liquid, device["source_initial_uL"])
    # Automated transfers: source plate -> reaction plate on the thermocycler, fresh
    # tip each. Manual-preload volumes are NOT transferred here.
    for step in c["transfers"]:
        getattr(pip, step["method"])(
            volume=step["volume_uL"],
            source_wells=sources[step["source"]],
            dest_wells=plate[step["destination"]],
            tiprack=tips,
            use_new_tip="always",
            aspirate_flow_rate=5,
            dispense_flow_rate=5,
        )
    tc.close_lid()
    for run in c["thermocycler_runs"]:
        tc.run(steps=run["steps"], cycle=run["cycles"], volume=c["reaction_total_uL"])
    tc.set_block_temp(4, wait_for_temp=True)
    return ctx
