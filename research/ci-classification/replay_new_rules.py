"""Replay the PR's new rule layer (rules_for + test layer) over the fork job data, as
GitHubClient.get_commit_check_failures now builds it: annotations per job, the
Report test results check as a reporter entry naming the run's failed suites,
cancelled jobs included. (Ported after the merge with main's reporter reading; the
numbers in out/ are from the earlier per-shard version.)"""
import json, os, sys
import django
os.environ.setdefault("DJANGO_SETTINGS_MODULE", sys.argv[1])
django.setup()
from collections import Counter, defaultdict
from franktheunicorn.config.models import ProjectConfig
from franktheunicorn.review import ci_failure as cf
from franktheunicorn.scoring.ci_analysis import excerpt_log
from franktheunicorn.backends.github import _render_annotations, _suite_of
from pathlib import Path

W = "/home/claude/work/data"
SPARK = ProjectConfig(owner="apache", repo="spark")
rules = cf.rules_for(SPARK)
prs = [json.loads(l) for l in Path(f"{W}/fork.jsonl").read_text().splitlines()]
ex = {e["job_id"]: e for e in map(json.loads, Path(f"{W}/fork_test_excerpts.jsonl").read_text().splitlines())}
def files(n):
    try: return [f["filename"] for f in json.loads(Path(f"{W}/files/{n}.json").read_text())]
    except Exception: return []
# pass 1 builds failures; pass 2 uses other PRs' tests as "failing elsewhere"
built = []
for r in prs:
    for run in r["runs"]:
        if run["name"] != "Build" or run["conclusion"] not in ("failure", "cancelled", "timed_out") or not run.get("jobs"): continue
        entries = []
        for j in run["jobs"]:
            if j["conclusion"] not in ("failure", "timed_out", "cancelled"): continue
            raw = "\n".join((j.get("log_err") or []) + (j.get("log_tail") or []))
            if j["id"] in ex:
                e = ex[j["id"]]; raw = "\n".join(e["strong"] + e["tail"])
            reporter = j["name"] == "Report test results"
            notes = [a for a in (j.get("annotations") or []) if isinstance(a, dict)]
            entries.append({"check": "Build", "job": j["name"], "step": (j.get("failed_steps") or [""])[0],
                            "conclusion": j["conclusion"], "log": excerpt_log(raw) if raw and not reporter else "",
                            "annotations": _render_annotations(notes, reporter=reporter),
                            "tests": list(dict.fromkeys(filter(None, map(_suite_of, notes)))) if reporter else [],
                            "reporter": reporter,
                            "linked_run": f"{r['fork']}#{run['id']}", "url": "", "title": "", "summary": ""})
        for e in entries:
            built.append((r, run, cf.CIFailure.from_dict(e)))
tests_by_pr = defaultdict(set)
for r, run, f in built:
    for t in cf.failure_tests(f):
        tests_by_pr[(r["pr"], r["author"])].add(t)
out = []
for r, run, f in built:
    elsewhere = defaultdict(list)
    for (n, a), ts in tests_by_pr.items():
        if n != r["pr"] and a != r["author"]:
            for t in ts: elsewhere[t].append(n)
    fd = cf.classify_by_rules(f, rules, base_branch="master", spark=True, changed_files=files(r["pr"]),
                              failing_elsewhere=elsewhere) or cf.fallback_finding(f, spark=True)
    out.append({"pr": r["pr"], "run": run["id"], "job": f.job, "conclusion": f.conclusion, "step": f.step,
                "rule": fd.rule or fd.source, "category": fd.category, "cause": fd.cause, "tests": fd.tests, "summary": fd.summary[:160]})
Path("/home/claude/work/out/replay2.json").write_text(json.dumps(out, indent=1))
print("jobs", len(out), "rule-explained", sum(1 for o in out if o["rule"] not in ("none", "history")))
for conc in ("failure", "cancelled"):
    sub = [o for o in out if o["conclusion"] == conc]
    print(f"--- {conc}: {len(sub)}")
    for k, v in Counter((o["rule"], o["cause"]) for o in sub).most_common(): print(v, k)
