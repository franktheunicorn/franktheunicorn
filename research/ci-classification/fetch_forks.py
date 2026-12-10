"""Read-only: for the N most recent apache/spark PRs, read their fork's CI runs.
Usage: python3 fetch_forks.py OUT.jsonl [N=120]. Needs `gh` logged in. Makes only GET calls."""
import json, os, re, subprocess, sys
from concurrent.futures import ThreadPoolExecutor

def gh(path, raw=False):
    r = subprocess.run(["gh", "api", path], capture_output=True, text=True)
    if r.returncode != 0:
        return {"_error": r.stderr.strip()[:200]} if not raw else ""
    return r.stdout if raw else json.loads(r.stdout)

ERR = re.compile(r"\*\*\* FAILED \*\*\*|\[error\]|error:|Error:|FAIL:|ERROR|Had test failures|Traceback|"
                 r"Exception|No space left|Killed|timed out|OutOfMemory|CONFLICT|violation|"
                 r"out of sync|not formatted|would reformat|Unformatted|license|mima|Problem|exit code", re.I)

def is_test_job(name):
    return "Build modules" in name

def jobs_for(repo, run_id):
    jobs, page = [], 1
    while True:
        j = gh(f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100&page={page}")
        if "_error" in j: break
        jobs += j["jobs"]
        if len(j["jobs"]) < 100: break
        page += 1
    out = []
    for job in jobs:
        rec = {"name": job["name"], "conclusion": job["conclusion"], "id": job["id"],
               "started_at": job.get("started_at"), "completed_at": job.get("completed_at"),
               "failed_steps": [s["name"] for s in job.get("steps") or [] if s.get("conclusion") == "failure"]}
        if job["conclusion"] in ("failure", "timed_out", "cancelled"):
            ann = gh(f"repos/{repo}/check-runs/{job['id']}/annotations?per_page=30")
            if isinstance(ann, list):
                rec["annotations"] = [{"path": a.get("path"), "title": (a.get("title") or "")[:300],
                                       "message": (a.get("message") or "")[:600]} for a in ann]
            if job["conclusion"] == "failure" and not is_test_job(job["name"]):
                lines = gh(f"repos/{repo}/actions/jobs/{job['id']}/logs", raw=True).splitlines()
                rec["log_err"] = [l[:300] for l in lines if ERR.search(l) and "Error instrumenting" not in l][-60:]
                rec["log_tail"] = [l[:300] for l in lines[-25:]]
        out.append(rec)
    return out

def one(pr):
    n, repo = pr["number"], (pr["head"]["repo"] or {}).get("full_name")
    rec = {"pr": n, "fork": repo, "ref": pr["head"]["ref"], "sha": pr["head"]["sha"],
           "state": pr["state"], "merged_at": pr.get("merged_at"), "author": pr["user"]["login"],
           "author_association": pr.get("author_association"), "created_at": pr["created_at"]}
    if not repo:
        rec["error"] = "fork deleted"; return rec
    wf = gh(f"repos/{repo}/actions/workflows/build_main.yml")
    rec["build_main_state"] = wf.get("state") if "_error" not in wf else wf["_error"]
    perms = gh(f"repos/{repo}/actions/permissions")
    rec["actions_enabled"] = perms.get("enabled") if "_error" not in perms else None
    runs = gh(f"repos/{repo}/actions/runs?branch={pr['head']['ref']}&per_page=50")
    runs = runs.get("workflow_runs", []) if "_error" not in runs else []
    rec["runs"] = [{"id": r["id"], "name": r["name"], "event": r["event"], "head_sha": r["head_sha"],
                    "conclusion": r["conclusion"], "status": r["status"], "run_attempt": r["run_attempt"],
                    "created_at": r["created_at"], "updated_at": r["updated_at"]} for r in runs]
    # attempts of the same run (re-runs): previous attempts' conclusions
    detailed = 0
    for r in rec["runs"]:
        if r["name"] != "Build" or r["conclusion"] not in ("failure", "cancelled", "timed_out"):
            continue
        if detailed >= 4: break
        r["jobs"] = jobs_for(repo, r["id"])
        if r["run_attempt"] and r["run_attempt"] > 1:
            r["attempts"] = [ (gh(f"repos/{repo}/actions/runs/{r['id']}/attempts/{a}") or {}).get("conclusion")
                              for a in range(1, r["run_attempt"]) ]
        detailed += 1
    return rec

if __name__ == "__main__":
    out = sys.argv[1]; n = int(sys.argv[2]) if len(sys.argv) > 2 else 120
    prs = []
    for page in (1, 2):
        prs += gh(f"repos/apache/spark/pulls?state=all&per_page=100&sort=created&direction=desc&page={page}")
    prs = prs[:n]
    with ThreadPoolExecutor(6) as ex, open(out, "w") as f:
        for i, res in enumerate(ex.map(one, prs)):
            f.write(json.dumps(res) + "\n"); f.flush()
            print(i + 1, res["pr"], res.get("fork"), len(res.get("runs", [])), file=sys.stderr)
