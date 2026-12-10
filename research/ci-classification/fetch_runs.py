"""Fetch failed jobs, failed steps, annotations and (for non-test jobs) log tails for
GitHub Actions runs.  Usage: fetch_runs.py OUT.jsonl OWNER/REPO RUN_ID [RUN_ID...]
Uses the `gh` CLI. Test-shard logs are skipped (huge); annotations carry test failures."""
import json, subprocess, sys
from concurrent.futures import ThreadPoolExecutor
import os
FULL_TEST_LOGS = os.environ.get("FULL_TEST_LOGS") == "1"

def gh(path, raw=False):
    r = subprocess.run(["gh", "api", path], capture_output=True, text=True)
    if r.returncode != 0:
        return None
    return r.stdout if raw else json.loads(r.stdout)

def is_test_job(name):
    return "Build modules" in name or name.startswith("Run / Build modules")

def one(args):
    repo, run_id = args
    run = gh(f"repos/{repo}/actions/runs/{run_id}") or {}
    jobs = []
    page = 1
    while True:
        j = gh(f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100&page={page}&filter=latest")
        if not j: break
        jobs += j["jobs"]
        if len(j["jobs"]) < 100 or len(jobs) >= j.get("total_count", 0): break
        page += 1
    out = {"repo": repo, "run_id": run_id, "name": run.get("name"), "event": run.get("event"),
           "head_sha": run.get("head_sha"), "head_branch": run.get("head_branch"),
           "conclusion": run.get("conclusion"), "created_at": run.get("created_at"),
           "run_attempt": run.get("run_attempt"), "jobs": []}
    for job in jobs:
        rec = {"id": job["id"], "name": job["name"], "conclusion": job["conclusion"],
               "started_at": job.get("started_at"), "completed_at": job.get("completed_at"),
               "failed_steps": [s["name"] for s in job.get("steps", []) if s.get("conclusion") == "failure"]}
        if job["conclusion"] in ("failure", "timed_out", "cancelled"):
            ann = gh(f"repos/{repo}/check-runs/{job['id']}/annotations?per_page=50") or []
            rec["annotations"] = [{k: a.get(k) for k in ("path", "start_line", "annotation_level", "title", "message")} for a in ann]
            if job["conclusion"] == "failure":
                if is_test_job(job["name"]) and not FULL_TEST_LOGS:
                    out["jobs"].append(rec)
                    continue
                log = gh(f"repos/{repo}/actions/jobs/{job['id']}/logs", raw=True) or ""
                lines = log.splitlines()
                if is_test_job(job["name"]):
                    # keep only error-ish lines from test logs
                    keep = [l for l in lines if any(t in l for t in ("*** FAILED ***", "[error]", "Error:", "FAIL:", "ERROR:", "Had test failures", "Traceback", "Exception", "No space left", "Killed", "timed out", "OutOfMemory"))]
                    rec["log_excerpt"] = "\n".join(keep[-400:])
                    rec["log_tail"] = "\n".join(lines[-60:])
                else:
                    rec["log_tail"] = "\n".join(lines[-400:])
        out["jobs"].append(rec)
    return out

if __name__ == "__main__":
    outpath, repo, *ids = sys.argv[1:]
    with ThreadPoolExecutor(6) as ex, open(outpath, "a") as f:
        for res in ex.map(one, [(repo, i) for i in ids]):
            f.write(json.dumps(res) + "\n"); f.flush()
