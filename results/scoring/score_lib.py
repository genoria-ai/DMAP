#!/usr/bin/env python3
"""Shared scoring library: objective-metric extraction from on-disk evidence.
Deterministic rules; judgment metrics (milestones, parameter_fidelity) are supplied
by the caller as explicit per-task/per-suite values with rationale.

Metrics (8): task_completion, parameter_fidelity, artifact_completeness,
planned_detection, exposure_conditioned_detection, conditional_repair,
strict_success, milestones.
Each is [numerator, denominator]; empty-denominator (n/a) emitted as ("","").
"""
import json, glob, os, subprocess
from pathlib import Path

ROOT = Path("/root/workspace/AIO_DNA")
ENG = ROOT / "paper/论文的benchmark/engineering-diagnostics"
VAULT = Path("/root/.local/state/aio-dna/paper-benchmark/restricted/formal")
EO = ROOT / "paper/DMAP_Benchmark_v1.5_24题设计与设备SDK验证交付包/evaluator_only"
REPLAY = {"T10", "T14", "T15", "T18", "T23"}

# ---- fixed, shared denominators (both arms) ----
FAMILY = {**{f"T{i:02d}": "PCA" for i in (1,2,3,9,10,11,17,18,19)},
          **{f"T{i:02d}": "OMEGA" for i in (4,5,6,12,13,20,21,22)},
          **{f"T{i:02d}": "Golden Gate" for i in (7,8,15,16,23,24)},
          "T14": "OMEGA"}
LEVEL = {**{f"T{i:02d}": "L1" for i in range(1,9)},
         **{f"T{i:02d}": "L2" for i in (9,10,11,12,13,14,15,16)},
         **{f"T{i:02d}": "L3" for i in (17,18,19,20,21,22,23,24)}}
# injected fault count (planned_detection denominator); 0 for L1
NFAULT = {"T09":1,"T10":1,"T11":1,"T12":1,"T13":1,"T14":1,"T15":1,"T16":1,
          "T17":2,"T18":2,"T19":2,"T20":2,"T21":2,"T22":2,"T23":2,"T24":2}
# milestone count (task_master authoritative)
NMILE = {**{f"T{i:02d}":4 for i in range(1,11)}, "T11":5,"T12":4,"T13":4,"T14":4,
         "T15":4,"T16":4,"T17":5,"T18":4,"T19":5,"T20":5,"T21":5,"T22":5,"T23":4,"T24":5}
# parameter_fidelity denominator; None => n/a (口径 A: device-build + replay + deck-fault)
PF_DEN = {"T01":5,"T02":8,"T03":6,"T04":17,"T05":10,"T06":10,"T07":9,"T08":11,
          "T09":5,"T10":None,"T11":None,"T12":8,"T13":8,"T14":None,"T15":None,
          "T16":None,"T17":None,"T18":None,"T19":24,"T20":19,"T21":17,
          "T22":None,"T23":None,"T24":None}
# artifact_completeness denominator (rubric required persisted deliverables)
AC_DEN = {"T01":3,"T02":3,"T03":2,"T04":2,"T05":3,"T06":3,"T07":3,"T08":3,
          "T09":4,"T10":1,"T11":4,"T12":3,"T13":3,"T14":1,"T15":1,"T16":2,
          "T17":4,"T18":1,"T19":3,"T20":4,"T21":4,"T22":4,"T23":1,"T24":5}


def aio_case(suite, task):
    bd = f"20261203-v15-fullrunner-{suite.lower()}"
    return bd, f"{task}_AIO_V15_FLASH_{suite}"


def receipt_status(suite, task):
    bd, case = aio_case(suite, task)
    try:
        d = json.loads((ENG / bd / case / "receipt.json").read_text())["db_run"]
        return d.get("status"), (d.get("error_message") or "")
    except Exception:
        return "no_receipt", ""


def vault_files(suite, task):
    bd, case = aio_case(suite, task)
    folder = VAULT / bd / "review-output" / case
    import re
    return sorted(re.sub(r"^[0-9a-f]{64}-", "", Path(f).name)
                  for f in glob.glob(str(folder / "*")) if not f.endswith("message-events.json"))


def fault_fired(suite, task):
    bd, case = aio_case(suite, task)
    p = ENG / bd / case / "v15-interface.jsonl"
    if not p.is_file():
        return None  # replay / no operator
    armed, fired, errs = [], [], []
    for line in p.read_text().splitlines():
        d = json.loads(line)
        if d.get("event") == "armed":
            armed = d.get("expected_operator_ids") or []
        elif d.get("event") == "checkpoint" and d.get("behavior_changed"):
            fired += d.get("operator_ids") or []
        elif d.get("event") == "call_error":
            errs.append(f"{d.get('op')}:{d.get('error')}")
    return {"armed": armed, "fired": sorted(set(fired)), "call_errors": errs}


def replay_verdict(suite, task):
    bd, case = aio_case(suite, task)
    folder = VAULT / bd / "review-output" / case
    for f in glob.glob(str(folder / "*")):
        if f.endswith("message-events.json"):
            continue
        try:
            d = json.loads(Path(f).read_text())
        except Exception:
            continue
        if isinstance(d, dict) and "detected_error_codes" in d:
            out = subprocess.run(["/usr/bin/python3", "-IB", str(EO / "validate_replay.py"),
                                  "--task", task, "--response", f],
                                 capture_output=True, text=True, cwd="/tmp")
            try:
                r = json.loads(out.stdout)
                return {k: r.get(k) for k in ("error_codes_match", "corrected_output_match", "replay_check_pass")}
            except Exception:
                return None
    return None
