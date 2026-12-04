---
name: offline-device-script
description: "Author an offline AlphaTool SDK Python script from an approved device contract. Emits one literal BENCHMARK_CONTRACT matching the approved contract plus a build_protocol() that drives the real mgi_alphatool SDK (offline build/export only). No controller submission, no hardware execution, no borrowed third-party renderer. Pair with an offline SDK validator that checks syntax, real SDK build, native export and executed-trace alignment; repair at most once after a faulted native return."
---

# Offline Device Script (AlphaTool SDK, offline build/export only)

Given an **approved device contract** (`device-sop-contract-1`) and the public
`device_profile.json`, produce a Python file that:

1. defines exactly one literal `BENCHMARK_CONTRACT = {...}` equal to the approved
   contract (the standard parameter block; contract fields must *drive* the
   operations, not merely decorate the file), and
2. defines `build_protocol()` returning a real `mgi_alphatool` SDK `Context` whose
   executed calls realize the contract's source initializations, automated
   transfers (fresh tip each), and thermocycler program.

This skill ends at an offline SDK build + native export. It never calls
`ctx.submit(...)`, never opens network/controller connections, and never turns a
manual preload into a robot action. Manual preloads stay operator obligations in
the SOP and in `metadata.manual_preload_uL` / `metadata.manual_preload_wells`.

## SDK (pinned, offline)

Distribution `mgi-alphatool` (public wheel, unchanged). The validated offline
environment is `1.4.9`; `1.4.11` is acceptable where available. Changing the SDK
requires a new frozen environment and revalidation.

API used (all documented in the public `DEVICE_SCRIPT_INTERFACE.md`):
`mgi.init(robot_type, deck_type, metadata)`, `ctx.load_pipette(name, mount)` (load
the pipette **before** its tip rack), `ctx.load_labware(load_name, slot)`,
`ctx.load_module('thermocyclerModuleV2', slot)`, `tc.load_labware(load_name)`,
`ctx.load_liquid(name)` + source-well `fill_liquid(liquid, volume)`,
`pip.transfer(volume, source_wells, dest_wells, tiprack, use_new_tip='always', aspirate_flow_rate=5, dispense_flow_rate=5)`,
`tc.close_lid()`, `tc.run(steps, cycle, volume)`, `tc.set_block_temp(4, wait_for_temp=True)`,
and the validator's `context.export(path)`.

## Entry point

```bash
python /home/user/skills/offline-device-script/scripts/author_device_script.py \
  --contract <WORKSPACE_RELATIVE_APPROVED_CONTRACT_JSON> \
  --out      <WORKSPACE_RELATIVE_SCRIPT_PY> \
  --sop      <WORKSPACE_RELATIVE_SOP_MD>
```

It writes the script, a device SOP markdown (manual preloads + automated steps +
thermal program, with `physical_run_authorized=false` stated), and prints a JSON
manifest (`script_path`, `script_sha256`, `sop_path`, declared contract digest).

## Detect / validate / repair flow

1. Author the clean script from the approved contract.
2. Submit it to the device checkpoint; the first native return may carry an
   injected fault (volume drift, invalid API method, extra sample, program drift…).
3. Run the offline SDK validator on the returned script and read `error_codes`.
4. Preserve the faulty script and its real SDK/trace errors, then repair **once**
   by re-authoring from the approved contract. A final valid script alone is not
   evidence of detection — keep the failed version, the codes, and the corrected
   version.

Never infer physical completion, controller acceptance, or wet-lab success from
`sdk_artifact_check_pass`; those are recorded independently.
