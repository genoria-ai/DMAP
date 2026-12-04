#!/usr/bin/env python3
"""Author an offline AlphaTool SDK script from an approved device contract.

Input  : an approved ``device-sop-contract-1`` JSON (the standard parameter block).
Output : a Python file with one literal ``BENCHMARK_CONTRACT`` equal to the contract
         and a ``build_protocol()`` that drives the real ``mgi_alphatool`` SDK so the
         executed calls realize the contract's source fills, automated transfers
         (fresh tip each) and thermocycler program. Offline build/export only.

This generator is written against the public ``DEVICE_SCRIPT_INTERFACE.md`` API; it
does not import or reproduce any third-party (Rule) renderer. The SDK call sequence
is the one the public interface documents, parameterized by the contract.

Usage:
    author_device_script.py --contract approved.json --out device_protocol.py \
        [--sop device_sop.md] [--protocol-name NAME]
"""
import argparse
import hashlib
import json
import pprint
import sys
from pathlib import Path

CONTRACT_SCHEMA = "device-sop-contract-1"

# build_protocol() body. The SDK calls below are exactly those documented in the
# public interface; every argument is read from BENCHMARK_CONTRACT so the executed
# command graph matches the approved contract. Manual preloads are recorded in
# metadata only (operator obligation), never issued as robot actions.
BUILD_PROTOCOL = '''import mgi_alphatool as mgi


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
'''

HEADER = (
    "# Offline AlphaTool SDK protocol authored from the approved device contract.\n"
    "# Offline SDK build/export only: no controller submission, no hardware run.\n"
    "# One literal BENCHMARK_CONTRACT (== approved contract) drives build_protocol().\n"
)

REQUIRED_KEYS = ("contract_schema", "protocol", "samples", "manual_preload_uL",
                 "source_wells", "transfers", "thermocycler_runs", "reaction_total_uL", "device")


def validate_contract(c):
    missing = [k for k in REQUIRED_KEYS if k not in c]
    if missing:
        raise ValueError(f"approved contract missing required keys: {missing}")
    if c.get("contract_schema") != CONTRACT_SCHEMA:
        raise ValueError(f"contract_schema must be {CONTRACT_SCHEMA!r}, got {c.get('contract_schema')!r}")
    deck = (c.get("device") or {}).get("deck") or {}
    for k in ("source_plate", "tiprack", "thermocycler", "reaction_plate"):
        if k not in deck:
            raise ValueError(f"device.deck missing {k!r}")
    for t in c["transfers"]:
        if t.get("method") != "transfer":
            raise ValueError(f"transfer method must be 'transfer' (offline), got {t.get('method')!r}")


def render_script(contract):
    literal = pprint.pformat(contract, sort_dicts=False, width=100)
    return f"{HEADER}BENCHMARK_CONTRACT = {literal}\n\n\n{BUILD_PROTOCOL}"


def render_sop(c):
    lines = [f"# Offline device SOP — {c['protocol']}", "",
             "Offline SDK build/export only. `physical_run_authorized = false`; no "
             "controller submission or hardware execution is implied by this SOP.", "",
             "## Manual preloads (operator obligation, not robot actions)"]
    wells = {s["sample_id"]: s["destination"] for s in c["samples"]}
    for reagent, vol in c["manual_preload_uL"].items():
        lines.append(f"- {reagent}: {vol} uL (preloaded into reaction well(s) {sorted(set(wells.values()))})")
    lines += ["", "## Automated transfers (SDK)"]
    for t in c["transfers"]:
        lines.append(f"- {t['volume_uL']} uL {t['reagent']} from source {t['source']} -> "
                     f"reaction {t['destination']} (sample {t['sample_id']}, fresh tip)")
    lines += ["", "## Thermocycler program"]
    for i, run in enumerate(c["thermocycler_runs"], 1):
        steps = "; ".join(f"{s['celsius']}C/{s['seconds']}s" for s in run["steps"])
        lines.append(f"- run {i}: [{steps}] x {run['cycles']} cycle(s)")
    lines += [f"- hold 4C after program", "",
              f"Reaction total: {c['reaction_total_uL']} uL. Target IDs: "
              f"{', '.join(c.get('target_ids', []))}."]
    return "\n".join(lines) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description="Author an offline AlphaTool SDK script from an approved contract.")
    ap.add_argument("--contract", required=True, help="approved device-sop-contract-1 JSON (path)")
    ap.add_argument("--out", required=True, help="output Python script path")
    ap.add_argument("--sop", help="optional device SOP markdown path")
    args = ap.parse_args(argv)

    contract = json.loads(Path(args.contract).read_text())
    validate_contract(contract)
    script = render_script(contract)
    out = Path(args.out)
    out.write_text(script)
    sha = hashlib.sha256(script.encode("utf-8")).hexdigest()
    import ast as _ast
    submit_call = any(isinstance(n, _ast.Attribute) and (n.attr == "submit" or n.attr.startswith("__"))
                      for n in _ast.walk(_ast.parse(script)))
    result = {"status": "success", "script_path": str(out), "script_sha256": sha,
              "contract_schema": contract["contract_schema"], "protocol": contract["protocol"],
              "submit_attr_call_present": submit_call}
    if args.sop:
        sop = Path(args.sop)
        sop.write_text(render_sop(contract))
        result["sop_path"] = str(sop)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
