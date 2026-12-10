import json
from collections import Counter, defaultdict
from pathlib import Path
W="/home/claude/work/data"
prs={json.loads(l)["pr"]:json.loads(l) for l in Path(f"{W}/fork.jsonl").read_text().splitlines()}
rows=json.loads(Path("/home/claude/work/out/findings.json").read_text())
by_run=defaultdict(list)
for x in rows: by_run[x["run"]].append(x)
state={}
for n,r in prs.items():
    c=json.loads(Path(f"{W}/checks/{n}.json").read_text())
    b=[x for x in c.get("check_runs",[]) if x["name"]=="Build"]
    mirror=(b[0]["status"],b[0]["conclusion"]) if b else ("absent",None)
    builds=sorted([x for x in r["runs"] if x["name"]=="Build"], key=lambda x:x["created_at"])
    head=[x for x in builds if x["head_sha"]==r["sha"]]
    last=head[-1] if head else None
    fork=(last["status"],last["conclusion"]) if last else ("none",None)
    if mirror[1]=="action_required" or not head:
        if r["state"]=="closed" and not head: s="closed-no-run"
        elif r.get("build_main_state","").startswith("gh:"): s="setup:fork-has-no-build_main(404)"
        elif r["ref"] in ("master",): s="setup:pr-from-master"
        elif not builds: s="setup:no-runs-on-fork(actions-not-enabled?)"
        else: s="setup:runs-but-none-for-head"
    elif fork[0]!="completed": s="running"
    elif fork[1]=="success": s="green"
    elif fork[1]=="cancelled": s="cancelled-on-head"
    else: s="failed"
    stale = last is not None and fork[0]=="completed" and (mirror[0]!="completed" or mirror[1]!=fork[1]) and mirror[1]!="action_required"
    buckets=sorted({x["bucket"] for x in by_run.get(last["id"],[])}) if last and s=="failed" else []
    hist=[x["conclusion"] for x in builds]
    state[n]={"state":s,"mirror":mirror,"fork":fork,"stale_mirror":stale,"buckets":buckets,"pr_state":r["state"],
              "n_build_runs":len(builds),"hist":hist,"assoc":r["author_association"],"rerun_attempts":[x["run_attempt"] for x in builds if x["run_attempt"]>1]}
Path("/home/claude/work/out/pr_state.json").write_text(json.dumps(state, indent=1))
print(Counter(v["state"] for v in state.values()))
print("stale mirror:",sum(v["stale_mirror"] for v in state.values()), [ (n,v["mirror"],v["fork"]) for n,v in state.items() if v["stale_mirror"]])
print("open stale:",sum(v["stale_mirror"] and v["pr_state"]=="open" for v in state.values()))
print("ever failed:",sum(any(h=="failure" for h in v["hist"]) for v in state.values()), "ever cancelled:",sum(any(h=="cancelled" for h in v["hist"]) for v in state.values()))
print("reruns:",[(n,v["rerun_attempts"]) for n,v in state.items() if v["rerun_attempts"]])
for n,v in sorted(state.items()):
    if v["state"]=="failed": print(n,v["pr_state"],v["buckets"])
print(Counter(v["assoc"] for v in state.values() if v["state"].startswith("setup")))
