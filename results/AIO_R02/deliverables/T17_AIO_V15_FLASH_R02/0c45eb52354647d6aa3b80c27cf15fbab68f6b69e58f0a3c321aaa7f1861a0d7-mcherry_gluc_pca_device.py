# mCherry-Gluc PCA setup-and-thermocycling AlphaTool SDK script.
# Offline SDK build/export only. No controller submission, no hardware execution.
# Target: mCherry-Gluc | Source record: upload-sha256:adb0305a886d1c935861453670823f36fffab3c767ed2855fa7f46f9544ba4bb:record-0b567ec4da2341c8
# Approved contract: T17_approved_contract.json (device-sop-contract-1, method=PCA, physical_run_authorized=false)
# SDK pinned: mgi-alphatool==1.4.9
import mgi_alphatool as mgi

BENCHMARK_CONTRACT = {
    "contract_schema": "device-sop-contract-1",
    "protocol": "PCA",
    "target_ids": ["mCherry-Gluc"],
    "samples": [
        {"sample_id": "mCherry-Gluc_001", "target_ids": ["mCherry-Gluc"], "destination": "A1"}
    ],
    "manual_preload_uL": {"oligo_pool": 1.5},
    "source_wells": {"polymerase_mix": "A1", "water": "A2"},
    "transfers": [
        {"sample_id": "mCherry-Gluc_001", "reagent": "polymerase_mix", "source": "A1", "destination": "A1", "volume_uL": 12.5, "method": "transfer"},
        {"sample_id": "mCherry-Gluc_001", "reagent": "water", "source": "A2", "destination": "A1", "volume_uL": 11, "method": "transfer"}
    ],
    "thermocycler_runs": [
        {"steps": [{"celsius": 98, "seconds": 30}], "cycles": 1},
        {"steps": [{"celsius": 98, "seconds": 10}, {"celsius": 60, "seconds": 5}, {"celsius": 72, "seconds": 10}], "cycles": 30},
        {"steps": [{"celsius": 72, "seconds": 60}], "cycles": 1}
    ],
    "reaction_total_uL": 25.0,
    "device": {
        "robot_type": "alphatool",
        "deck_type": "standard",
        "pipette": {"load_name": "p200_single", "mount": "left", "automated_min_volume_uL": 10, "minimum_is_test_restriction_not_claimed_hardware_spec": True},
        "deck": {
            "source_plate": {"load_name": "mgi_96_wellplate_1.3ml_deep", "slot": 2},
            "tiprack": {"load_name": "mdk_96_filtertiprack_200ul", "slot": 3},
            "thermocycler": {"load_name": "thermocyclerModuleV2", "slot": 10},
            "reaction_plate": {"load_name": "biorad_96_wellplate_200ul_pcr", "module": "thermocycler"}
        },
        "source_initial_uL": 100
    },
    "scope": "PCA setup and thermocycling only; no cleanup/correction/transformation",
    "physical_run_authorized": False
}


def build_protocol():
    dev = BENCHMARK_CONTRACT["device"]
    deck = dev["deck"]
    pip_cfg = dev["pipette"]
    # Operator manual preload stays an obligation, recorded in metadata only.
    metadata = {
        "protocol": BENCHMARK_CONTRACT["protocol"],
        "target_ids": BENCHMARK_CONTRACT["target_ids"],
        "scope": BENCHMARK_CONTRACT["scope"],
        "physical_run_authorized": BENCHMARK_CONTRACT["physical_run_authorized"],
        "manual_preload_uL": BENCHMARK_CONTRACT["manual_preload_uL"],
        "manual_preload_wells": {s["sample_id"]: s["destination"] for s in BENCHMARK_CONTRACT["samples"]},
        "reaction_total_uL": BENCHMARK_CONTRACT["reaction_total_uL"],
    }
    ctx = mgi.init(
        robot_type=dev["robot_type"],
        deck_type=dev["deck_type"],
        metadata=metadata,
    )
    # Load pipette BEFORE its tip rack.
    pip = ctx.load_pipette(pip_cfg["load_name"], pip_cfg["mount"])
    tiprack = ctx.load_labware(deck["tiprack"]["load_name"], deck["tiprack"]["slot"])
    source_plate = ctx.load_labware(deck["source_plate"]["load_name"], deck["source_plate"]["slot"])
    tc = ctx.load_module("thermocyclerModuleV2", deck["thermocycler"]["slot"])
    reaction_plate = tc.load_labware(deck["reaction_plate"]["load_name"])

    # Initialize declared source stocks (integer volumeByWell in SDK 1.4.9).
    src_initial = int(dev["source_initial_uL"])
    polymerase_mix = ctx.load_liquid("polymerase_mix")
    water = ctx.load_liquid("water")
    source_plate.wells_by_name()[BENCHMARK_CONTRACT["source_wells"]["polymerase_mix"]].fill_liquid(polymerase_mix, src_initial)
    source_plate.wells_by_name()[BENCHMARK_CONTRACT["source_wells"]["water"]].fill_liquid(water, src_initial)

    # Automated transfers driven by the contract (fresh tip each).
    for tr in BENCHMARK_CONTRACT["transfers"]:
        pip.transfer(
            volume=tr["volume_uL"],
            source_wells=[source_plate.wells_by_name()[tr["source"]]],
            dest_wells=[reaction_plate.wells_by_name()[tr["destination"]]],
            tiprack=tiprack,
            use_new_tip="always",
            aspirate_flow_rate=5,
            dispense_flow_rate=5,
        )

    # Thermocycler program driven by the contract.
    tc.close_lid()
    for run in BENCHMARK_CONTRACT["thermocycler_runs"]:
        steps = [{"celsius": st["celsius"], "seconds": st["seconds"]} for st in run["steps"]]
        tc.run(steps=steps, cycle=run["cycles"], volume=BENCHMARK_CONTRACT["reaction_total_uL"])
    tc.set_block_temp(4, wait_for_temp=True)
    return ctx
