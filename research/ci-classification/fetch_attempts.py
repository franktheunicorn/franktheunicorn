"""Read-only: for every fork Build run that was re-run (run_attempt > 1), fetch the jobs of the
earlier attempts, with failed steps, annotations, and log excerpts. These are labelled examples:
the code did not change between attempts, so an earlier-attempt failure that a re-run cleared is
(very likely) a flake or infra.  Usage: fetch_attempts.py spark_fork_ci.jsonl OUT.jsonl"""
import json, re, subprocess, sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
STRONG = re.compile(r"\*\*\* FAILED \*\*\*|\*\*\* ABORTED \*\*\*|Failed tests:|^\[error\]\s+[\w.$]+Suite|"
    r"Had test failures|^(FAIL|ERROR): |received return code|No space left|OutOfMemoryError:|exit code 137|"
    r"^##\[error\]|timed out after|Compilation failed|CONFLICT|HTTP response code|Unformatted|"
    r"error:|\[error\]|ERROR", re.I)

def gh(path, raw=False):
    r = subprocess.run(["gh", "api", path], capture_output=True, text=True)
    if r.returncode != 0:
        return "" if raw else {"_error": r.stderr.strip()[:200]}
    return r.stdout if raw else json.loads(r.stdout)

def one(arg):
    fork, pr, run, attempt = arg
    j = gh(f"repos/{fork}/actions/runs/{run['id']}/attempts/{attempt}/jobs?per_page=100")
    meta = gh(f"repos/{fork}/actions/runs/{run['id']}/attempts/{attempt}")
    out = {"pr": pr, "fork": fork, "run": run["id"], "attempt": attempt, "final_attempt": run["run_attempt"],
           "final_conclusion": run["conclusion"], "head_sha": run["head_sha"],
           "attempt_conclusion": meta.get("conclusion") if isinstance(meta, dict) else None, "jobs": []}
    for job in (j.get("jobs") or []) if isinstance(j, dict) else []:
        if job["conclusion"] not in ("failure", "timed_out"):
            continue
        rec = {"name": job["name"], "id": job["id"], "conclusion": job["conclusion"],
               "failed_steps": [s["name"] for s in job.get("steps") or [] if s.get("conclusion") == "failure"]}
        ann = gh(f"repos/{fork}/check-runs/{job['id']}/annotations?per_page=30")
        if isinstance(ann, list):
            rec["annotations"] = [{"title": (a.get("title") or "")[:300], "message": (a.get("message") or "")[:500]} for a in ann]
        lines = [ANSI.sub("", l)[29:] for l in gh(f"repos/{fork}/actions/jobs/{job['id']}/logs", raw=True).splitlines()]
        rec["strong"] = [l[:300] for l in lines if STRONG.search(l)][:150]
        rec["tail"] = [l[:300] for l in lines[-12:]]
        out["jobs"].append(rec)
    return out

if __name__ == "__main__":
    todo = []
    for line in Path(sys.argv[1]).read_text().splitlines():
        r = json.loads(line)
        for run in r.get("runs", []):
            if run["name"] == "Build" and (run.get("run_attempt") or 1) > 1:
                for a in range(1, run["run_attempt"]):
                    todo.append((r["fork"], r["pr"], run, a))
    print(len(todo), "earlier attempts", file=sys.stderr)
    with ThreadPoolExecutor(6) as ex, open(sys.argv[2], "w") as f:
        for i, res in enumerate(ex.map(one, todo)):
            f.write(json.dumps(res) + "\n")
            if i % 20 == 0: print(i, file=sys.stderr)
