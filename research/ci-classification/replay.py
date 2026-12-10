"""Replay franktheunicorn's existing rule layer (ci_failure.classify_by_rules + fallback_finding)
over the fork job data, building CIFailure the way GitHubClient.get_commit_check_failures would."""
import json, os, sys, re
import django
os.environ.setdefault("DJANGO_SETTINGS_MODULE", sys.argv[1])
django.setup()
from franktheunicorn.review import ci_failure as cf
from franktheunicorn.scoring.ci_analysis import excerpt_log
from collections import Counter
from pathlib import Path
sys.path.insert(0, "/home/claude/work/scripts")
W = "/home/claude/work/data"
prs = [json.loads(l) for l in Path(f"{W}/fork.jsonl").read_text().splitlines()]
ex = {e["job_id"]: e for e in map(json.loads, Path(f"{W}/fork_test_excerpts.jsonl").read_text().splitlines())}
rules = list(cf._SPARK_RULES) + list(cf._GENERIC_RULES)
out = []
for r in prs:
    for run in r["runs"]:
        if run["name"] != "Build" or run["conclusion"] != "failure" or "jobs" not in run: continue
        for j in run["jobs"]:
            if j["conclusion"] not in ("failure", "timed_out") or j["name"] == "Report test results": continue
            raw = "\n".join((j.get("log_err") or []) + (j.get("log_tail") or []))
            if j["id"] in ex:  # test job: approximate the real log with our excerpt (keeps timestamps off already)
                e = ex[j["id"]]; raw = "\n".join(["2026-01-01T00:00:00.0000000Z " + x for x in e["strong"] + e["tail"]])
            f = cf.CIFailure(check="Build", job=j["name"], step=(j["failed_steps"] or [""])[0], conclusion=j["conclusion"],
                             log=excerpt_log(raw), linked_run=f"{r['fork']}#{run['id']}")
            fd = cf.classify_by_rules(f, rules, base_branch="master", spark=True) or cf.fallback_finding(f, spark=True)
            out.append({"pr": r["pr"], "run": run["id"], "job": j["name"], "step": f.step, "rule": fd.rule or fd.source, "category": fd.category, "cause": fd.cause, "summary": fd.summary[:140]})
Path("/home/claude/work/out/replay.json").write_text(json.dumps(out, indent=1))
c = Counter((o["rule"], o["category"], o["cause"]) for o in out)
for k, v in c.most_common(): print(v, k)
