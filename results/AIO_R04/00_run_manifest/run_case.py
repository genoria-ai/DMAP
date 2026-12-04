"""Drive the P1 upload-fix A/B batch: T02/T03/T09 at concurrency 3.

Loads the frozen qwen3.8-27b profile into the environment, launches the
background auto-approver once, and runs each isolated case (prepare -> upload ->
execute -> cleanup) concurrently through isolation.py. Each case owns its own
project network, services, API socket and workspace, so parallel execution is
isolated. Mirrors the diagnostic batch driver; only the scheduler is concurrent.
"""
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BATCH = Path(__file__).resolve().parent
ROOT = Path("/root/workspace/AIO_DNA")
PYTHON = ROOT / ".venv/bin/python"
PROFILE = Path("/root/.config/aio-dna/paper-benchmark/bailian-qwen38-flash.env")


def load_profile(env):
    for line in PROFILE.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
            v = v[1:-1]
        env[k] = v
    return env


def operation(case, *args):
    env = dict(os.environ, AIO_PAPER_REPAIR_CASE=case, PYTHONDONTWRITEBYTECODE="1")
    load_profile(env)
    logp = BATCH / case / f"driver-{args[0]}.log"
    logp.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with logp.open("ab") as out:
        subprocess.run([str(PYTHON), "-B", str(BATCH / "aio_runner" / "isolation.py"), *args],
                       env=env, cwd=BATCH, stdout=out, stderr=subprocess.STDOUT, check=True)


def run_one(case):
    try:
        for cmd in ("prepare", "upload", "execute"):
            print(f"[{case}] {cmd} ...", flush=True)
            operation(case, cmd)
        receipt = json.loads((BATCH / case / "receipt.json").read_bytes())
        print(f"[{case}] receipt: status={receipt['db_run']['status']}", flush=True)
        return receipt
    finally:
        if (BATCH / case / "service_images.json").exists():
            print(f"[{case}] cleanup ...", flush=True)
            try:
                operation(case, "cleanup")
            except Exception as e:
                print(f"[{case}] cleanup error: {e}", flush=True)


if __name__ == "__main__":
    os.umask(0o077)
    cases = sys.argv[1:] or json.loads((BATCH / "aio_runner/cases.json").read_bytes())["case_order"]
    approver = subprocess.Popen([str(PYTHON), "-B", str(BATCH / "auto_approver.py")],
                                cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    try:
        with ThreadPoolExecutor(max_workers=int(os.environ.get("AIO_SMOKE_CONCURRENCY", "6"))) as pool:
            jobs = {case: pool.submit(run_one, case) for case in cases}
            for case, job in jobs.items():
                try:
                    print(case, "OK", job.result()["db_run"]["status"], flush=True)
                except Exception as e:
                    print(case, "FAIL", type(e).__name__, str(e)[:300], flush=True)
    finally:
        approver.terminate()
        try:
            approver.wait(timeout=10)
        except Exception:
            approver.kill()
