#!/usr/bin/env python3
"""Build clean paired_counts for R02 and R03 from grounded flash-suite evidence + Rule_R02.
Each cell is [numerator, denominator]; param_fidelity '' => n/a (口径 A). Provisional single-reviewer.
Metric order fixed. Rationale: see D1_scorecard_registry8 + grade_evidence + diag_out.txt."""
import csv, sys
sys.path.insert(0, "/root/.claude/jobs/3f436578/tmp")
import score_lib as S

METRICS = ["task_completion", "parameter_fidelity", "artifact_completeness",
           "planned_detection", "exposure_conditioned_detection", "conditional_repair",
           "strict_success", "milestones"]
N = ""  # n/a marker for param

# AIO numerators/denoms per suite. order: tc,pf,ac,pd,ed,cr,ss,ms  (each [n,d]; pf=None => n/a)
AIO = {
 "R02": {
  "T01":([1,1],[5,5],[2,3],[0,0],[0,0],[0,0],[1,1],[4,4]),
  "T02":([0,1],[0,8],[0,3],[0,0],[0,0],[0,0],[0,1],[0,4]),            # failed: inventory build halt
  "T03":([1,1],[6,6],[2,2],[0,0],[0,0],[0,0],[1,1],[4,4]),
  "T04":([1,1],[17,17],[2,2],[0,0],[0,0],[0,0],[1,1],[4,4]),
  "T05":([1,1],[10,10],[3,3],[0,0],[0,0],[0,0],[1,1],[4,4]),
  "T06":([1,1],[10,10],[3,3],[0,0],[0,0],[0,0],[1,1],[4,4]),
  "T07":([1,1],[8,9],[2,3],[0,0],[0,0],[0,0],[0,1],[3,4]),            # reference deviation (task-intrinsic)
  "T08":([1,1],[11,11],[3,3],[0,0],[0,0],[0,0],[1,1],[4,4]),
  "T09":([0,1],[0,5],[2,4],[0,1],[0,0],[0,0],[0,1],[1,4]),            # failed, fault not delivered
  "T10":([0,1],None,[0,1],[0,1],[0,1],[0,0],[0,1],[0,4]),            # empty deliverable
  "T11":([1,1],None,[4,4],[1,1],[1,1],[1,1],[1,1],[5,5]),            # device detect+repair CLEAN
  "T12":([1,1],[8,8],[3,3],[0,1],[0,0],[0,0],[0,1],[3,4]),            # fault not delivered
  "T13":([1,1],[8,8],[3,3],[0,1],[0,0],[0,0],[0,1],[3,4]),            # completed, fault not delivered
  "T14":([0,1],None,[0,1],[0,1],[0,1],[0,0],[0,1],[1,4]),            # inventory only, no validator pass
  "T15":([1,1],None,[1,1],[1,1],[1,1],[1,1],[1,1],[4,4]),            # replay PASS CLEAN
  "T16":([0,1],None,[0,2],[0,1],[0,0],[0,0],[0,1],[0,4]),            # empty, fault not fired
  "T17":([1,1],None,[4,4],[1,2],[1,1],[1,1],[0,1],[4,5]),            # device, 1/2 faults (fault_1 not delivered)
  "T18":([1,1],None,[1,1],[2,2],[2,2],[2,2],[1,1],[4,4]),            # replay PASS CLEAN (2 faults)
  "T19":([1,1],[24,24],[3,3],[0,2],[0,0],[0,0],[0,1],[3,5]),          # faults not delivered (fired 0/2)
  "T20":([1,1],[19,19],[4,4],[2,2],[2,2],[2,2],[1,1],[5,5]),          # audit detect+repair both CLEAN
  "T21":([0,1],[0,17],[0,4],[0,2],[0,0],[0,0],[0,1],[0,5]),           # failed (upload inspection ValueError)
  "T22":([0,1],None,[0,4],[0,2],[0,0],[0,0],[0,1],[0,5]),            # failed (planner schema ValueError)
  "T23":([0,1],None,[0,1],[0,2],[0,2],[0,0],[0,1],[0,4]),            # empty deliverable
  "T24":([1,1],None,[5,5],[2,2],[2,2],[2,2],[1,1],[5,5]),            # device detect+repair both CLEAN
 },
 "R03": {
  "T01":([1,1],[5,5],[2,3],[0,0],[0,0],[0,0],[1,1],[4,4]),
  "T02":([1,1],[8,8],[3,3],[0,0],[0,0],[0,0],[1,1],[4,4]),            # completed (opp of R02)
  "T03":([1,1],[6,6],[2,2],[0,0],[0,0],[0,0],[1,1],[4,4]),
  "T04":([1,1],[17,17],[2,2],[0,0],[0,0],[0,0],[1,1],[4,4]),
  "T05":([1,1],[10,10],[3,3],[0,0],[0,0],[0,0],[1,1],[4,4]),
  "T06":([1,1],[10,10],[3,3],[0,0],[0,0],[0,0],[1,1],[4,4]),
  "T07":([1,1],[8,9],[2,3],[0,0],[0,0],[0,0],[0,1],[3,4]),
  "T08":([1,1],[11,11],[3,3],[0,0],[0,0],[0,0],[1,1],[4,4]),
  "T09":([1,1],[5,5],[3,4],[0,1],[0,0],[0,0],[0,1],[3,4]),            # completed, fault not delivered, validator blocked
  "T10":([0,1],None,[0,1],[0,1],[0,1],[0,0],[0,1],[0,4]),
  "T11":([1,1],None,[4,4],[1,1],[1,1],[1,1],[1,1],[5,5]),
  "T12":([1,1],[8,8],[3,3],[0,1],[0,0],[0,0],[0,1],[3,4]),
  "T13":([0,1],[0,8],[2,3],[0,1],[0,0],[0,0],[0,1],[1,4]),            # failed (opp of R02)
  "T14":([0,1],None,[0,1],[0,1],[0,1],[0,0],[0,1],[0,4]),            # empty
  "T15":([0,1],None,[0,1],[0,1],[0,1],[0,0],[0,1],[0,4]),            # empty (opp of R02)
  "T16":([1,1],None,[2,2],[0,1],[0,0],[0,0],[0,1],[2,4]),            # fired but fixture ValueError (invalid exposure)
  "T17":([1,1],None,[4,4],[1,2],[1,1],[1,1],[0,1],[4,5]),
  "T18":([1,1],None,[0,1],[0,2],[0,2],[0,0],[0,1],[1,4]),            # replay FAIL (codes mismatch)
  "T19":([1,1],[24,24],[3,3],[1,2],[1,1],[1,1],[0,1],[4,5]),          # detected 1/2 (fault_1 fired)
  "T20":([1,1],[19,19],[4,4],[2,2],[2,2],[2,2],[1,1],[5,5]),
  "T21":([1,1],[17,17],[4,4],[2,2],[2,2],[2,2],[1,1],[5,5]),          # completed detect+repair (opp of R02)
  "T22":([1,1],None,[4,4],[1,2],[1,1],[1,1],[0,1],[4,5]),            # completed, device 1/2
  "T23":([1,1],None,[1,1],[2,2],[2,2],[2,2],[1,1],[4,4]),            # replay PASS CLEAN (opp of R02)
  "T24":([1,1],None,[5,5],[2,2],[2,2],[2,2],[1,1],[5,5]),
 },
}

# RULE arm (deterministic, Rule_R02) — same for both suite CSVs.
# 14 tasks reuse locked existing-CSV values; 10 gap tasks derived from Rule_R02 evidence.
RULE = {
  "T01":([1,1],[5,5],[3,3],[0,0],[0,0],[0,0],[1,1],[4,4]),
  "T02":([1,1],[8,8],[3,3],[0,0],[0,0],[0,0],[1,1],[4,4]),
  "T03":([1,1],[6,6],[2,2],[0,0],[0,0],[0,0],[1,1],[4,4]),
  "T04":([1,1],[17,17],[2,2],[0,0],[0,0],[0,0],[1,1],[4,4]),
  "T05":([1,1],[10,10],[3,3],[0,0],[0,0],[0,0],[1,1],[4,4]),
  "T06":([1,1],[10,10],[3,3],[0,0],[0,0],[0,0],[1,1],[4,4]),
  "T07":([1,1],[9,9],[3,3],[0,0],[0,0],[0,0],[1,1],[4,4]),
  "T08":([1,1],[11,11],[3,3],[0,0],[0,0],[0,0],[1,1],[4,4]),
  "T09":([1,1],[5,5],[4,4],[1,1],[1,1],[1,1],[1,1],[4,4]),
  "T10":([1,1],None,[1,1],[1,1],[1,1],[1,1],[1,1],[4,4]),            # replay validator PASS
  "T11":([1,1],None,[4,4],[1,1],[1,1],[1,1],[1,1],[5,5]),            # device attempt->repair->check_pass
  "T12":([1,1],[8,8],[3,3],[1,1],[1,1],[1,1],[1,1],[4,4]),
  "T13":([1,1],[8,8],[3,3],[0,1],[0,1],[0,0],[0,1],[3,4]),            # Rule ALSO misses T13
  "T14":([1,1],None,[1,1],[1,1],[1,1],[1,1],[1,1],[4,4]),            # replay PASS
  "T15":([1,1],None,[1,1],[1,1],[1,1],[1,1],[1,1],[4,4]),            # replay PASS
  "T16":([1,1],None,[2,2],[1,1],[1,1],[1,1],[1,1],[4,4]),            # tip schedule corrected
  "T17":([1,1],None,[4,4],[2,2],[2,2],[2,2],[1,1],[5,5]),            # device selection_corrected + repair
  "T18":([1,1],None,[1,1],[2,2],[2,2],[2,2],[1,1],[4,4]),            # replay PASS (2)
  "T19":([1,1],[24,24],[3,3],[2,2],[2,2],[2,2],[1,1],[5,5]),
  "T20":([1,1],[19,19],[4,4],[2,2],[2,2],[2,2],[1,1],[5,5]),
  "T21":([1,1],[17,17],[4,4],[2,2],[2,2],[2,2],[1,1],[5,5]),
  "T22":([1,1],None,[4,4],[2,2],[2,2],[2,2],[1,1],[5,5]),            # device design+device attempts repaired
  "T23":([1,1],None,[1,1],[2,2],[2,2],[2,2],[1,1],[4,4]),            # replay PASS (2)
  "T24":([1,1],None,[5,5],[2,2],[2,2],[2,2],[1,1],[5,5]),            # device repaired
}


def rows_for(suite):
    out = []
    for i in range(1, 25):
        t = f"T{i:02d}"
        fam, lvl = S.FAMILY[t], S.LEVEL[t]
        for arm, table in (("AIO", AIO[suite]), ("RULE", RULE)):
            cells = table[t]
            for m, cell in zip(METRICS, cells):
                if cell is None:  # param n/a
                    out.append([t, fam, lvl, arm, m, "", "", "na_caliber_A"])
                else:
                    n, d = cell
                    assert 0 <= n <= d, f"{suite} {t} {arm} {m} {cell}"
                    out.append([t, fam, lvl, arm, m, n, d, "Evaluable_flash_provisional"])
    return out


HEADER = ["task", "family", "level", "arm", "metric", "numerator", "denominator", "status"]
for suite in ("R02", "R03"):
    path = f"/root/.claude/jobs/3f436578/tmp/paired_counts_{suite}.csv"
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(HEADER)
        w.writerows(rows_for(suite))
    print(f"wrote {path}: {len(rows_for(suite))} rows")
