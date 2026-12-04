#!/usr/bin/env python3
"""Build per-task summaries from the raw run records in results/.
Outputs (written next to this script):
  time_and_intervention.csv     run, task, status, duration_min, llm_calls, tool_calls,
                                review gates by kind, human_interventions
  validation_repair_review_authorization.csv
                                run, task, tool_errors, nonzero_sandbox_exits, agent_retries,
                                faults_planned, faults_delivered, review_gates, scope_allow, scope_deny
  summary.json                  aggregates (all runs, completed-only, per run)
Usage: python3 build_summaries.py   (run from anywhere)"""
import json, glob, os, csv, statistics, collections
from datetime import datetime
HERE = os.path.dirname(os.path.abspath(__file__))
R = os.path.dirname(HERE)
RUNS = ("R02", "R03", "R04")


def jl(p):
    if not os.path.exists(p):
        return []
    out = []
    for line in open(p, encoding="utf-8"):
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except Exception:
                pass
    return out


def ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


time_rows, vr_rows = [], []
for run in RUNS:
    for i in range(1, 25):
        t = f"T{i:02d}"
        c = f"{R}/AIO_{run}/cases/{t}_AIO_V15_FLASH_{run}"
        rec = f"{c}/receipt.json"
        pm = jl(f"{c}/provider_models.jsonl")
        if os.path.exists(rec):
            d = json.load(open(rec))["db_run"]
            status, dur = d["status"], (d.get("duration_ms") or 0) / 60000
            llm, tools, note = d.get("llm_calls"), d.get("tool_calls"), ""
        else:  # run stopped manually; derive span from model-call timestamps
            status = "failed"
            dur = (ts(pm[-1]["at"]) - ts(pm[0]["at"])).total_seconds() / 60 if pm else None
            llm, tools, note = len(pm), None, "no receipt: stopped manually; duration = first-to-last model call"
        gates = collections.Counter(a.get("kind") for a in jl(f"{c}/auto-approvals.jsonl"))
        time_rows.append({"run": run, "task": t, "status": status,
                          "duration_min": round(dur, 2) if dur is not None else "",
                          "llm_calls": llm, "tool_calls": tools,
                          "review_gates_plan": gates.get("plan", 0), "review_gates_tool": gates.get("tool", 0),
                          "review_gates_review": gates.get("review", 0),
                          "review_gates_total": sum(gates.values()),
                          "approved_by": "auto_approver (isolated sandbox)" if gates else "",
                          "human_interventions": 0, "note": note})
        ev = json.load(open(f"{c}/events.json")) if os.path.exists(f"{c}/events.json") else []
        iface = jl(f"{c}/v15-interface.jsonl")
        armed = next((x.get("expected_operator_ids") or [] for x in iface if x.get("event") == "armed"), [])
        delivered = sorted({o for x in iface if x.get("event") == "checkpoint" and x.get("behavior_changed")
                            for o in (x.get("operator_ids") or [])})
        scope = collections.Counter(x.get("decision") for x in jl(f"{c}/scope_checks.jsonl"))
        vr_rows.append({"run": run, "task": t, "status": status,
                        "tool_errors": sum(1 for e in ev if e.get("event_type") == "tool_call_end" and e.get("tool_status") == "error"),
                        "nonzero_sandbox_exits": sum(1 for e in ev if e.get("sandbox_exit_code") not in (None, "0", 0)),
                        "agent_retries": sum(1 for e in ev if e.get("event_type") == "agent_retry"),
                        "faults_planned": len(armed), "faults_delivered": len(delivered),
                        "review_gates": sum(gates.values()),
                        "scope_allow": scope.get("allow", 0) + scope.get("native_metadata_read", 0),
                        "scope_deny": sum(v for k, v in scope.items() if k not in ("allow", "native_metadata_read"))})


def write(name, rows):
    with open(f"{HERE}/{name}", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader(); w.writerows(rows)


write("time_and_intervention.csv", time_rows)
write("validation_repair_review_authorization.csv", vr_rows)


def stats(xs):
    xs = [x for x in xs if x not in ("", None)]
    return {"n": len(xs), "mean": round(statistics.mean(xs), 2), "median": round(statistics.median(xs), 2),
            "min": round(min(xs), 2), "max": round(max(xs), 2)} if xs else {}


rule = json.load(open(f"{R}/Rule_R02/suite_status.json"))["per_task"]
summary = {
    "duration_min_all_runs_including_failures": stats([r["duration_min"] for r in time_rows]),
    "duration_min_completed_only": stats([r["duration_min"] for r in time_rows if r["status"] == "completed"]),
    "duration_min_failed_only": stats([r["duration_min"] for r in time_rows if r["status"] != "completed"]),
    "per_run": {run: {"duration_min": stats([r["duration_min"] for r in time_rows if r["run"] == run]),
                      "completed": sum(r["status"] == "completed" for r in time_rows if r["run"] == run)} for run in RUNS},
    "review_gates_total": sum(r["review_gates_total"] for r in time_rows),
    "review_gates_by_kind": {k: sum(r[f"review_gates_{k}"] for r in time_rows) for k in ("plan", "tool", "review")},
    "human_interventions_total": 0,
    "tool_errors_total": sum(r["tool_errors"] for r in vr_rows),
    "nonzero_sandbox_exits_total": sum(r["nonzero_sandbox_exits"] for r in vr_rows),
    "agent_retries_total": sum(r["agent_retries"] for r in vr_rows),
    "faults_planned_total": sum(r["faults_planned"] for r in vr_rows),
    "faults_delivered_total": sum(r["faults_delivered"] for r in vr_rows),
    "scope_decisions_allow": sum(r["scope_allow"] for r in vr_rows),
    "scope_decisions_deny_or_other": sum(r["scope_deny"] for r in vr_rows),
    "rule_reference": {"elapsed_seconds": stats([p["elapsed_seconds"] for p in rule]),
                       "review_gates": 0, "human_interventions": 0,
                       "note": "deterministic local pipeline with no LLM calls; its run time is not comparable to the agent"},
}
json.dump(summary, open(f"{HERE}/summary.json", "w"), indent=2)
print(json.dumps(summary, indent=1))
