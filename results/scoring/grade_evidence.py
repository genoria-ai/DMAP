"""Read-only evidence collector for rubric grading of one full-24 sweep.

For every task it prints: run status, deliverable files, whether the armed
fault actually fired (v15-interface.jsonl checkpoint events with
behavior_changed=true), and the official replay validator result for the
replay tasks. It does NOT decide pass/fail; the reviewer does, per milestone.

Usage: python3 -I grade_evidence.py /tmp/full24_specs.txt
"""
import glob
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path("/root/workspace/AIO_DNA")
ENG = ROOT / "paper/论文的benchmark/engineering-diagnostics"
VAULT = Path("/root/.local/state/aio-dna/paper-benchmark/restricted/formal")
EO = ROOT / "paper/DMAP_Benchmark_v1.5_24题设计与设备SDK验证交付包/evaluator_only"
REPLAY = {"T10", "T14", "T15", "T18", "T23"}


def status(batch, case):
    try:
        d = json.loads((ENG / batch / case / "receipt.json").read_text())["db_run"]
        return d.get("status"), (d.get("error_message") or "")[:110]
    except Exception:
        return "no_receipt", ""


def fault_events(batch, case):
    p = ENG / batch / case / "v15-interface.jsonl"
    if not p.is_file():
        return None
    armed, fired, calls, errors = [], [], 0, []
    for line in p.read_text().splitlines():
        d = json.loads(line)
        if d.get("event") == "armed":
            armed = d.get("expected_operator_ids") or []
        elif d.get("event") == "checkpoint":
            calls += 1
            if d.get("behavior_changed"):
                fired += d.get("operator_ids") or []
        elif d.get("event") == "call_error":
            errors.append(f"{d.get('op')}:{d.get('error')}")
    return {"armed": armed, "checkpoints": calls, "fired": fired, "call_errors": errors}


def replay_check(task, folder):
    cands = [f for f in glob.glob(str(folder / "*")) if not f.endswith("message-events.json")]
    for f in cands:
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
                return {k: r[k] for k in ("error_codes_match", "corrected_output_match", "replay_check_pass")}
            except Exception:
                return {"validator_error": out.stderr[-200:]}
    return {"replay_record": "not found"}


def main():
    for line in Path(sys.argv[1]).read_text().split():
        batch, case = line.split(":")
        task = case.split("_")[0]
        st, err = status(batch, case)
        folder = VAULT / batch / "review-output" / case
        files = sorted(re.sub(r"^[0-9a-f]{64}-", "", Path(f).name) for f in glob.glob(str(folder / "*"))
                       if not f.endswith("message-events.json"))
        print(f"### {task} [{batch}] status={st} {('| ' + err) if err else ''}")
        print(f"    files: {files}")
        fe = fault_events(batch, case)
        if fe and fe["armed"]:
            print(f"    fault: armed={fe['armed']} checkpoints={fe['checkpoints']} fired={fe['fired']} call_errors={fe['call_errors']}")
        if task in REPLAY:
            print(f"    replay: {replay_check(task, folder)}")


if __name__ == "__main__":
    main()
