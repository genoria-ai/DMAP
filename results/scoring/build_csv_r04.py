#!/usr/bin/env python3
"""Build paired_counts_R04.csv (AIO=R04 flash evidence; RULE reused). Mirrors build_csv.py logic."""
import csv, sys
sys.path.insert(0, "/root/.claude/jobs/3f436578/tmp")
import score_lib as S
from build_csv import RULE, METRICS  # reuse deterministic RULE arm + metric order

# order: tc,pf,ac,pd,ed,cr,ss,ms  (pf=None => n/a)
AIO_R04 = {
 "T01":([1,1],[5,5],[2,3],[0,0],[0,0],[0,0],[1,1],[4,4]),
 "T02":([1,1],[8,8],[3,3],[0,0],[0,0],[0,0],[1,1],[4,4]),
 "T03":([0,1],[0,6],[0,2],[0,0],[0,0],[0,0],[0,1],[0,4]),   # failed (todo_agent no valid command)
 "T04":([1,1],[17,17],[2,2],[0,0],[0,0],[0,0],[1,1],[4,4]),
 "T05":([0,1],[0,10],[1,3],[0,0],[0,0],[0,0],[0,1],[1,4]),  # failed (OMEGA external tool)
 "T06":([1,1],[10,10],[3,3],[0,0],[0,0],[0,0],[1,1],[4,4]),
 "T07":([1,1],[8,9],[2,3],[0,0],[0,0],[0,0],[0,1],[3,4]),
 "T08":([0,1],[0,11],[0,3],[0,0],[0,0],[0,0],[0,1],[0,4]),  # failed (author exec spec)
 "T09":([1,1],[5,5],[3,4],[0,1],[0,0],[0,0],[0,1],[3,4]),   # completed, fault not delivered
 "T10":([0,1],None,[0,1],[0,1],[0,1],[0,0],[0,1],[0,4]),    # empty
 "T11":([1,1],None,[4,4],[1,1],[1,1],[1,1],[1,1],[5,5]),    # device CLEAN
 "T12":([1,1],[8,8],[3,3],[0,1],[0,0],[0,0],[0,1],[3,4]),   # fault not delivered
 "T13":([0,1],[0,8],[2,3],[0,1],[0,0],[0,0],[0,1],[1,4]),   # failed
 "T14":([1,1],None,[1,1],[1,1],[1,1],[1,1],[1,1],[4,4]),    # replay PASS CLEAN (new in R04)
 "T15":([1,1],None,[1,1],[1,1],[1,1],[1,1],[1,1],[4,4]),    # replay PASS CLEAN
 "T16":([1,1],None,[2,2],[0,1],[0,0],[0,0],[0,1],[2,4]),    # fault not delivered, produced check
 "T17":([1,1],None,[4,4],[1,2],[1,1],[1,1],[0,1],[4,5]),    # device 1/2
 "T18":([1,1],None,[0,1],[0,2],[0,2],[0,0],[0,1],[1,4]),    # replay FAIL (codes mismatch)
 "T19":([1,1],[24,24],[3,3],[2,2],[2,2],[2,2],[1,1],[5,5]), # CLEAN 2/2 (best of the three runs)
 "T20":([1,1],[19,19],[4,4],[2,2],[2,2],[2,2],[1,1],[5,5]), # CLEAN
 "T21":([0,1],[0,17],[0,4],[0,2],[0,2],[0,0],[0,1],[0,5]),  # KILLED: planner tools=[] report loop, no deliverable
 "T22":([1,1],None,[4,4],[1,2],[1,1],[1,1],[0,1],[4,5]),    # device 1/2
 "T23":([0,1],None,[0,1],[0,2],[0,2],[0,0],[0,1],[0,4]),    # empty
 "T24":([1,1],None,[5,5],[2,2],[2,2],[2,2],[1,1],[5,5]),    # device CLEAN
}

HEADER = ["task","family","level","arm","metric","numerator","denominator","status"]
out = []
for i in range(1,25):
    t=f"T{i:02d}"; fam,lvl=S.FAMILY[t],S.LEVEL[t]
    for arm,table in (("AIO",AIO_R04),("RULE",RULE)):
        for m,cell in zip(METRICS, table[t]):
            if cell is None:
                out.append([t,fam,lvl,arm,m,"","","na_caliber_A"])
            else:
                n,d=cell; assert 0<=n<=d,f"{t} {arm} {m} {cell}"
                out.append([t,fam,lvl,arm,m,n,d,"Evaluable_flash_provisional"])
path="/root/.claude/jobs/3f436578/tmp/paired_counts_R04.csv"
with open(path,"w",newline="") as f:
    w=csv.writer(f); w.writerow(HEADER); w.writerows(out)
print(f"wrote {path}: {len(out)} rows")
