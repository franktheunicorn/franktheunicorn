"""Prototype classifier for Spark fork CI failures. Job-level rules -> per-run root causes -> per-PR."""
import json, re, os, subprocess, sys
from collections import Counter, defaultdict
from pathlib import Path

ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]|\[0m|\[3\dm|\[\d+;\d+m|\[3\d;1m")
def clean(s): return ANSI.sub("", s or "")
W = "/home/claude/work/data"
SPARK = "/home/claude/spark"

prs = {json.loads(l)["pr"]: json.loads(l) for l in Path(f"{W}/fork.jsonl").read_text().splitlines()}
excerpts = {e["job_id"]: e for e in map(json.loads, Path(f"{W}/fork_test_excerpts.jsonl").read_text().splitlines())}
files = {}
for n in prs:
    try: files[n] = [f["filename"] for f in json.loads(Path(f"{W}/files/{n}.json").read_text())]
    except Exception: files[n] = []

# --- master/branch baseline: suites seen failing on apache/spark's own runs (last ~3 weeks)
base_suites = defaultdict(set)
for e in map(json.loads, Path(f"{W}/apache_test_excerpts.jsonl").read_text().splitlines()):
    for l in e["strong"]:
        m = re.search(r"\[error\]\s+([\w.$]+Suite\w*)\s*$", l) or re.search(r"Had test failures in ([\w.]+) with", l)
        if m: base_suites[m.group(1).split(".")[-1]].add(e["job_id"])
for r in map(json.loads, Path(f"{W}/apache_runs.jsonl").read_text().splitlines()):
    for j in r["jobs"]:
        if j["name"] == "Report test results":
            for a in j.get("annotations", []):
                m = re.search(r"\(([\w.$]+)\)", a.get("title") or "")
                if m: base_suites[m.group(1).split(".")[-1]].add(r["run_id"])

def suite_file(suite):
    """Locate the test source for a suite / python module in the Spark tree."""
    if suite.startswith("pyspark."):
        p = "python/" + suite.replace(".", "/") + ".py"
        return [p] if os.path.exists(f"{SPARK}/{p}") else []
    r = subprocess.run(["git", "-C", SPARK, "grep", "-l", "-E", rf"(class|object) {re.escape(suite)}\b", "--", "*.scala", "*.java"],
                       capture_output=True, text=True)
    return r.stdout.split()

def module_of(path):
    parts = path.split("/")
    for i, p in enumerate(parts):
        if p == "src": return "/".join(parts[:i])
    return "/".join(parts[:2])

# ---------------- job-level rules --------------------------------------------------------
def job_text(j):
    t = "\n".join(clean(x) for x in (j.get("log_err") or []) + (j.get("log_tail") or []))
    t += "\n" + "\n".join(clean((a.get("title") or "") + " " + (a.get("message") or "")) for a in j.get("annotations") or [])
    e = excerpts.get(j["id"])
    if e: t += "\n" + "\n".join(clean(x) for x in e["strong"] + e["ctx"] + e["tail"])
    return t

SETUP_STEPS = re.compile(r"^(Set up job|Initialize containers|Install (Python|R|Java|Buf).*|Login to GitHub Container Registry|Set up QEMU|Set up Docker Buildx|Start Minikube|Use Node.js|Free up disk space|Download precompiled artifact|Extract precompiled artifact|Install Python and moto)$")
SYNC_STEPS = re.compile(r"Checkout and sync Spark repository|Sync the current branch with the latest in Apache Spark")

def failed_tests(text):
    suites, cases = [], []
    for l in text.splitlines():
        m = re.search(r"^\s*(?:\[error\]\s+)?(org\.apache\.spark\.[\w.$]+Suite\w*)\s*$", l.strip()) or re.search(r"\[error\]\s+(org\.apache\.spark\.[\w.$]+Suite\w*)", l)
        if m: suites.append(m.group(1).split(".")[-1])
        m = re.search(r"Had test failures in ([\w.]+) with", l)
        if m: suites.append(m.group(1))
        m = re.search(r"- (.+?) \*\*\* FAILED \*\*\*", l)
        if m: cases.append(m.group(1)[:120])
        m = re.search(r"^(.+?) \(([\w.$]+)\) (failed|with error)", l.strip())
        if m: suites.append(m.group(2).split(".")[-1]); cases.append(m.group(1)[:120])
        m = re.search(r"^([A-Z]\w+Suite)\.(.+?) (org\.|java\.)", l.strip())
        if m: suites.append(m.group(1)); cases.append(m.group(2)[:120])
    return list(dict.fromkeys(suites)), list(dict.fromkeys(cases))

def classify_job(j):
    name, step = j["name"], (j["failed_steps"] or [""])[0]
    t = job_text(j)
    c = j["conclusion"]
    if c == "cancelled": return ("cancelled", "infra", "")
    if SYNC_STEPS.search(step):
        if re.search(r"CONFLICT \(|Automatic merge failed", t): return ("merge-conflict", "pr", re.search(r"CONFLICT.*", t).group(0)[:150])
        return ("sync-git-error", "infra", "git exit 128 in sync step")
    if re.search(r"Server returned HTTP response code: 429|could not retrieve sbt|CantDownloadModule", t):
        return ("maven-central-429", "infra", "sbt launcher download hit HTTP 429 from Maven Central")
    if re.search(r"git', 'diff', '--name-only'.*0000000000", t): return ("bot-branch-null-base", "infra", "Check changes diffed against 0000000 (push to a new branch)")
    if re.search(r"Unable to download artifact|Artifact not found for name: spark-com", t): return ("artifact-download", "infra", "")
    if re.search(r"lost communication with the server|No space left on device|runner has received a shutdown", t): return ("runner-lost", "infra", "")
    if re.search(r"dpkg was interrupted|failed to solve: process \"/bin/sh -c .*apt|Docker pull failed|buildx failed", t): return ("apt-docker-infra", "infra", "")
    if SETUP_STEPS.match(step): return ("setup-step", "infra", step)
    if step == "Scala linter":
        m = re.search(r"Unformatted files found|on project (spark-[\w-]+?)_2\.13", t)
        if "Unformatted files found" in t:
            proj = re.search(r"on project (spark-[\w-]+?)_2\.13", t)
            return ("scalafmt", "pr", proj.group(1) if proj else "")
        return ("scalastyle", "pr", "")
    if step in ("Java linter",): return ("java-lint", "pr", "")
    if step == "Python linter": return ("python-lint", "pr", "")
    if step == "License test": return ("license", "pr", "")
    if step == "Dependencies test": return ("deps-manifest", "pr", "")
    if step in ("MIMA test", "Spark connect jvm client mima check"):
        if re.search(r"compileIncremental\) Compilation failed", t): return ("compile", "pr", "(seen via MiMa)")
        return ("mima", "pr", "")
    if re.search(r"compileIncremental\) Compilation failed|COMPILATION ERROR|Compilation failure", t):
        test_code = bool(re.search(r"/ Test / compileIncremental\) Compilation failed", t)) and not re.search(r"/ Compile / compileIncremental\) Compilation failed", t)
        if re.search(r"value (threadId|isVirtual|ofVirtual) is not a member of", t): return ("compile-jdk-api", "pr", "uses an API newer than JDK 17 (test code)" if test_code else "uses an API newer than JDK 17")
        if re.search(r"filters for this fatal warning|\[unused-imports\]|cat=unused", t): return ("compile-fatal-warning", "pr", "unused import / fatal warning")
        return ("compile-test" if test_code else "compile", "pr", "")
    if "Documentation generation" in name: return ("docs", "pr", "")
    if step == "Run tests for old client" or "old-client" in name: return ("old-client-compat", "pr?", "")
    if "Maven" in name and step.startswith("Build with Maven"): return ("maven-only", "pr?", "")
    if re.search(r"timed out after \d+ seconds", t): return ("test-timeout", "test", re.search(r"Test \S+ timed out after \d+ seconds", t).group(0) if re.search(r"Test \S+ timed out after \d+ seconds", t) else "")
    if "Kubernetes" in name or "Minikube" in name or "OIDC" in name: return ("k8s-integration", "test", "")
    suites, cases = failed_tests(t)
    if suites or cases: return ("test", "test", ",".join(suites[:4]))
    if c == "timed_out": return ("job-timeout", "infra", "")
    return ("unknown", "?", step)

POLICY_SUITES = {"SparkConfigBindingPolicySuite": "config without .withBindingPolicy",
                 "SparkThrowableSuite": "error-conditions.json out of sync / ordering",
                 "SQLQueryTestSuite": "golden file", "ThriftServerQueryTestSuite": "golden file",
                 "ExpressionsSchemaSuite": "golden file", "PlanStabilitySuite": "golden file"}

CROSS = defaultdict(set)   # suite -> PRs it failed in (filled by a first pass)
def classify_test(pr, suites, cases, text):
    out = []
    changed = files.get(pr, [])
    changed_test = [f for f in changed if "/test/" in f or "/tests/" in f]
    changed_mods = {module_of(f) for f in changed if f.endswith((".scala", ".java", ".py"))}
    for s in suites or ["?"]:
        if s == "SparkConfigBindingPolicySuite":
            touched = [f for f in changed if re.search(r"SQLConf\.scala|internal/config/|StaticSQLConf|Conf\.scala$", f)]
            out.append(("test-policy", s, "PR adds/changes a config without .withBindingPolicy" + (f" ({os.path.basename(touched[0])} touched)" if touched else " (no config file in diff!)"))); continue
        if s in POLICY_SUITES:
            out.append(("test-policy", s, POLICY_SUITES[s])); continue
        if s.endswith(".sql") or any(c.endswith(".sql") or ".sql_analyzer_test" in c for c in cases):
            out.append(("test-golden", s, "")); continue
        src = suite_file(s) if s != "?" else []
        new_in_pr = [f for f in changed_test if any(f.endswith(os.path.basename(x)) for x in src)] or [f for f in changed_test if s.split(".")[-1] in f]
        if new_in_pr:
            added = any(f in changed and s.split('.')[-1] in f for f in changed)
            out.append(("test-touched", s, new_in_pr[0])); continue
        others = CROSS.get(s, set()) - {pr}
        if others:
            out.append(("test-cross-pr-flaky", s, f"same suite failed on {len(others)} other PR(s): {sorted(others)[:4]}")); continue
        if s in base_suites:
            out.append(("test-known-flaky", s, f"also failing on apache/spark branches ({len(base_suites[s])}x in 3 weeks)")); continue
        if src and any(module_of(x) in changed_mods for x in src):
            out.append(("test-same-module", s, module_of(src[0]))); continue
        if s in base_suites:
            out.append(("test-known-flaky", s, f"also failing on apache/spark branches ({len(base_suites[s])}x in 3 weeks)")); continue
        out.append(("test-unrelated?", s, module_of(src[0]) if src else ""))
    return out

# ---------------- roll up -------------------------------------------------------------------
def classify_run(pr, run):
    jobs = run.get("jobs") or []
    failed = [j for j in jobs if j["conclusion"] in ("failure", "timed_out")]
    if not failed:
        return [("cancelled-run" if run["conclusion"] == "cancelled" else "no-failed-jobs", "infra", "", [])]
    # Report test results duplicates test-job info; use its annotations as test text for test jobs
    report = [j for j in failed if j["name"] == "Report test results"]
    rtext = "\n".join(job_text(j) for j in report)
    findings = []
    for j in failed:
        if j["name"] == "Report test results": continue
        b, cause, detail = classify_job(j)
        if b == "test":
            t = job_text(j) + "\n" + rtext
            suites, cases = failed_tests(job_text(j))
            if not suites:
                suites, cases = failed_tests(rtext)
            for tb, s, d in classify_test(pr, suites, cases, t):
                findings.append((tb, "test", f"{s} {d}".strip(), [j["name"]]))
        else:
            findings.append((b, cause, detail, [j["name"]]))
    if not findings and report:
        suites, cases = failed_tests(rtext)
        for tb, s, d in classify_test(pr, suites, cases, rtext):
            findings.append((tb, "test", f"{s} {d}".strip(), ["Report test results"]))
    # merge identical root causes
    merged = {}
    for b, cause, d, js in findings:
        k = (b, d if b.startswith("test") or b in ("scalafmt",) else "")
        if k in merged: merged[k][3].extend(js)
        else: merged[k] = [b, cause, d, list(js)]
    # a compile error explains everything downstream (MiMa, docs, Maven, tests)
    vals = list(merged.values())
    if any(v[0].startswith("compile") for v in vals):
        vals = [v for v in vals if v[0].startswith("compile") or v[0] in ("scalafmt", "scalastyle", "python-lint", "java-lint", "license")] 
        # merge compile findings into one
        comp = [v for v in vals if v[0].startswith("compile")]
        rest = [v for v in vals if not v[0].startswith("compile")]
        head = comp[0]; head[3] = sum((c[3] for c in comp), [])
        vals = [head] + rest
    if any(v[0] == "maven-central-429" for v in vals):
        vals = [v for v in vals if v[0] not in ("docs", "mima", "unknown")]
    return [tuple(v) for v in vals]

def first_pass():
    for n, r in prs.items():
        for run in r["runs"]:
            for j in run.get("jobs") or []:
                if j["conclusion"] == "failure":
                    for su in failed_tests(job_text(j))[0]:
                        CROSS[su].add(n)

if __name__ == "__main__":
    first_pass()
    rows = []
    for n, r in sorted(prs.items()):
        for run in r["runs"]:
            if run["name"] != "Build" or run["conclusion"] not in ("failure", "timed_out", "cancelled"):
                continue
            if "jobs" not in run:
                continue
            for b, cause, d, js in classify_run(n, run):
                rows.append({"pr": n, "fork": r["fork"], "run": run["id"], "sha": run["head_sha"], "is_head": run["head_sha"] == r["sha"],
                             "created": run["created_at"], "attempt": run["run_attempt"], "conclusion": run["conclusion"],
                             "bucket": b, "cause": cause, "detail": d, "jobs": js})
    Path("/home/claude/work/out/findings.json").write_text(json.dumps(rows, indent=1))
    c = Counter(x["bucket"] for x in rows if x["conclusion"] != "cancelled")
    print("findings (failed runs):", sum(c.values()))
    for k, v in c.most_common(): print(f"  {v:3} {k}  PRs={len({x['pr'] for x in rows if x['bucket']==k})}")
    c2 = Counter(x["bucket"] for x in rows if x["conclusion"] == "cancelled")
    print("cancelled runs:", c2)
