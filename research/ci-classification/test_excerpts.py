"""Given a jsonl of runs (fetch_runs.py or fetch_forks.py output), fetch log excerpts for
failed test-shard jobs ('Build modules'). Writes OUT.jsonl lines {repo, job_id, excerpt}.
Usage: test_excerpts.py IN.jsonl OUT.jsonl"""
import json, re, subprocess, sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
KEEP = re.compile(r"\*\*\* FAILED \*\*\*|Failed tests:|^\[error\]\s+[\w.$]+Suite|Had test failures|"
                  r"^(FAIL|ERROR): |Error: |Exception in thread|No space left|OutOfMemory|"
                  r"received return code|Killed|exceeded|timed out|Tests: succeeded|"
                  r"\*\*\* ABORTED \*\*\*|Traceback|AssertionError|Error Message|Caused by:|"
                  r"^\s*at org\.apache\.spark", re.I)
STRONG = re.compile(r"\*\*\* FAILED \*\*\*|\*\*\* ABORTED \*\*\*|Failed tests:|^\[error\]\s+[\w.$]+Suite|"
    r"Had test failures|^(FAIL|ERROR): |received return code|No space left|OutOfMemory|exit code 137|"
    r"^##\[error\]|Killed\s*$|Test run finished|Tests: succeeded|Tests: Failed|timed out after|Elapsed time:.*FAIL", re.I)
CTX = re.compile(r"\*\*\* FAILED \*\*\*|^(FAIL|ERROR): |\*\*\* ABORTED \*\*\*")
def jobs(path):
    for line in Path(path).read_text().splitlines():
        r = json.loads(line)
        repo = r.get("repo") or r.get("fork")
        runs = r.get("runs") or [r]
        for run in runs:
            for j in run.get("jobs") or []:
                if "Build modules" in j["name"] and j["conclusion"] == "failure":
                    yield repo, j["id"], j["name"]
def one(a):
    repo, jid, name = a
    p = subprocess.run(["gh", "api", f"repos/{repo}/actions/jobs/{jid}/logs"], capture_output=True, text=True)
    lines = [ANSI.sub("", l)[29:] for l in p.stdout.splitlines()]
    strong = [l[:300] for l in lines if STRONG.search(l)][:250]
    ctx = []
    for i, l in enumerate(lines):
        if CTX.search(l):
            ctx.append(" | ".join(x.strip()[:200] for x in lines[i:i + 4]))
    return {"repo": repo, "job_id": jid, "name": name, "strong": strong, "ctx": ctx[:40],
            "tail": [l[:300] for l in lines[-15:]], "n_lines": len(lines)}
if __name__ == "__main__":
    todo = list(jobs(sys.argv[1]))
    print(len(todo), "jobs", file=sys.stderr)
    with ThreadPoolExecutor(8) as ex, open(sys.argv[2], "w") as f:
        for i, res in enumerate(ex.map(one, todo)):
            f.write(json.dumps(res) + "\n")
            if i % 50 == 0: print(i, file=sys.stderr)
