"""Branch CI bisect: find the commit that broke a branch by re-running only what failed.

The dig (``review/branch_ci.py``) names a likely culprit from the logs and the
files each suspect touched. This proves it, or finds the right one, the way a
maintainer would by hand: check out a commit, run the one thing that broke,
read the result, pick the next commit.

**Only the failed part.** Each failure gets the narrowest command that still
re-runs it. :func:`plan_targets` takes the first answer from this list:

1. A project rule (``branch_ci.bisect.commands``): job and step globs to a
   command, with placeholders filled from the log.
2. On Spark:

   * the failed suites, as ``build/sbt "<project>/testOnly <Suite>"``, with
     the sbt project read off the suite's module ``pom.xml``;
   * the failed PySpark modules, as ``python/run-tests --testnames``;
   * the module that stopped compiling, as ``<project>/Test/compile``;
   * the failed lint step's own script.
3. Anywhere: the pytest node ids in the log, run through ``tests.test_command``.

That gives one target per failure, not per job: nine jobs dead on one compile
error are one compile of one module.

**As few runs as it can.** :func:`bisect_target` works in this order:

1. Reproduce at the bad end. A pass there means "did not reproduce here", and
   that is the answer.
2. Try the dig's culprit and its parent. That costs two runs when the dig was
   right.
3. Binary-search what is left.

A commit whose build fails, or that times out, is *skipped* (``git bisect
skip``), never blamed: its neighbour is tried instead. If only skipped
commits are left, the answer is that range. The last green commit is re-run
only when the answer rests on it.

**Where it runs.** In the test runner's container (``worker/test_runner.py``):

* The image is built from the bad end.
* The build cache is warmed from each commit whose build files differ. The
  warm gets network, because these commits are on the project's own branch
  already, so they are trusted the way a PR's base is.
* Every narrowed run has ``--network=none``.

Nothing is posted. A confirmed culprit replaces the dig's guess on the
incident, the dashboard marks it confirmed, and a "bisected" alert is raised.
"""

from __future__ import annotations

import logging
import re
import shlex
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path
from typing import TYPE_CHECKING

from django.utils import timezone

from franktheunicorn.core.models import BranchCIBisect, BranchCIIncident
from franktheunicorn.review.branch_ci import (
    RootCause,
    causes_from,
    describe,
    in_range_order,
    overall_cause,
    overall_culprit,
    top_suspect,
)
from franktheunicorn.review.ci_failure import (
    CIFailure,
    failed_jvm_suites,
    failed_python_modules,
    failed_tests,
    uses_spark_profile,
)

if TYPE_CHECKING:
    from franktheunicorn.backends.base import ForgeClient
    from franktheunicorn.config.models import (
        BisectCommandConfig,
        BranchCIBisectConfig,
        OperatorConfig,
        ProjectConfig,
    )
    from franktheunicorn.core.models import Project
    from franktheunicorn.worker.test_runner import TestRunner, _DockerClient

logger = logging.getLogger(__name__)

#: The worker command: one incident's bisect (``kwargs["incident_id"]``).
COMMAND = "bisect_branch_ci"

PASS = "pass"
FAIL = "fail"
SKIP = "skip"

#: Best first: what a bisect reports when its targets disagree.
VERDICT_ORDER: tuple[str, ...] = (
    "confirmed",
    "narrowed",
    "predates-range",
    "not-reproduced",
    "inconclusive",
)
#: Verdicts that are an answer worth an alert.
ANSWERS: frozenset[str] = frozenset({"confirmed", "narrowed", "predates-range", "not-reproduced"})

#: What a run's output has to show for a non-zero exit to be "this commit fails".
_SUITE_FAILED = re.compile(
    r"\*\*\* (?:FAILED|ABORTED) \*\*\*|Failed tests:|TestsFailedException"
    r"|Tests: succeeded \d+, failed [1-9]|Failed: Total \d+, Failed [1-9]"
)
_PYTHON_FAILED = re.compile(r"Had test failures in|^(?:FAIL|ERROR): |^FAILED \(", re.MULTILINE)
_PYTEST_FAILED = re.compile(r"^(?:FAILED|ERROR) \S+|\b\d+ failed\b", re.MULTILINE)
_COMPILE_FAILED = re.compile(
    r"Compilation failed|COMPILATION ERROR|Compilation failure|error: could not compile"
    r"|\[error\] \S+\.(?:scala|java):\d+"
)
#: A failed job that died compiling: the build tools' own phrasing (ci_failure's rule).
_COMPILE_JOB = re.compile(
    r"compileIncremental\) Compilation failed|\[ERROR\] COMPILATION ERROR"
    r"|Compilation failure|error: could not compile"
)
#: A source path in a compiler's error line: sbt ``[error] /x/Foo.scala:12:3:``,
#: Maven ``[ERROR] /x/Foo.java:[12,3]``.
_COMPILE_PATH = re.compile(
    r"\[(?:error|ERROR)\]\s+(?:\[\w+\]\s+)?(/?[\w.$/-]+\.(?:scala|java)):\[?\d+"
)
_PYTEST_NODE = re.compile(r"^(?:FAILED|ERROR) (\S+?\.py(?:::\S+)?)(?: - .*)?$", re.MULTILINE)
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_PLACEHOLDER = re.compile(r"\{(suites|suite_names|python_tests|tests|pytest_nodes)\}")

#: Spark's lint steps whose script runs offline from the warmed cache.
_SPARK_LINT_STEPS: tuple[tuple[str, str], ...] = (
    ("Scala linter", "./dev/lint-scala"),
    ("Java linter", "./dev/lint-java"),
    ("Python linter", "./dev/lint-python"),
    ("Scala structured logging check", "python3 ./dev/structured_logging_style.py"),
)
_SPARK_LINT_JOB = "*Linters, licenses, and dependencies*"

#: Suites per narrowed command, and characters of output kept per step.
_MAX_SUITES = 4
_MAX_TAIL = 1500


# --------------------------------------------------------------------------
# The pure half: targets, outcomes, the search
# --------------------------------------------------------------------------


@dataclass
class Target:
    """One narrowed command: the part of the build that failed, and how to re-run it."""

    key: str
    label: str
    kind: str
    command: str
    jobs: list[str]
    needs_build: bool = False
    fail_pattern: str = ""
    why: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "key": self.key,
            "label": self.label,
            "kind": self.kind,
            "command": self.command,
            "jobs": list(self.jobs),
            "needs_build": self.needs_build,
            "fail_pattern": self.fail_pattern,
            "why": self.why,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> Target:
        jobs = raw.get("jobs")
        return cls(
            key=str(raw.get("key") or ""),
            label=str(raw.get("label") or ""),
            kind=str(raw.get("kind") or ""),
            command=str(raw.get("command") or ""),
            jobs=[str(j) for j in jobs] if isinstance(jobs, list) else [],
            needs_build=bool(raw.get("needs_build")),
            fail_pattern=str(raw.get("fail_pattern") or ""),
            why=str(raw.get("why") or ""),
        )


@dataclass
class Step:
    """One run of a target at one commit."""

    sha: str
    outcome: str
    why: str = ""
    exit_code: int | None = None
    seconds: float = 0.0
    tail: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "sha": self.sha,
            "outcome": self.outcome,
            "why": self.why,
            "exit_code": self.exit_code,
            "seconds": round(self.seconds, 1),
            "tail": self.tail,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> Step:
        code = raw.get("exit_code")
        seconds = raw.get("seconds")
        return cls(
            sha=str(raw.get("sha") or ""),
            outcome=str(raw.get("outcome") or SKIP),
            why=str(raw.get("why") or ""),
            exit_code=code if isinstance(code, int) else None,
            seconds=float(seconds) if isinstance(seconds, int | float) else 0.0,
            tail=str(raw.get("tail") or ""),
        )


@dataclass
class TargetResult:
    """What bisecting one target found."""

    target: Target
    verdict: str = "inconclusive"
    culprit: str = ""
    parent: str = ""
    candidates: list[str] = field(default_factory=list)
    steps: list[Step] = field(default_factory=list)
    note: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            **self.target.to_dict(),
            "verdict": self.verdict,
            "culprit": self.culprit,
            "parent": self.parent,
            "candidates": list(self.candidates),
            "steps": [s.to_dict() for s in self.steps],
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> TargetResult:
        steps = raw.get("steps")
        candidates = raw.get("candidates")
        return cls(
            target=Target.from_dict(raw),
            verdict=str(raw.get("verdict") or "inconclusive"),
            culprit=str(raw.get("culprit") or ""),
            parent=str(raw.get("parent") or ""),
            candidates=[str(c) for c in candidates] if isinstance(candidates, list) else [],
            steps=[Step.from_dict(s) for s in steps if isinstance(s, dict)]
            if isinstance(steps, list)
            else [],
            note=str(raw.get("note") or ""),
        )


def results_from(raw: object) -> list[TargetResult]:
    """``BranchCIBisect.targets`` back into :class:`TargetResult` objects."""
    if not isinstance(raw, list):
        return []
    return [TargetResult.from_dict(item) for item in raw if isinstance(item, dict)]


def _glob(value: str, pattern: str) -> bool:
    return any(fnmatch(value.lower(), p.strip().lower()) for p in pattern.split("|") if p.strip())


def _quote_all(items: Sequence[str]) -> str:
    return " ".join(shlex.quote(item) for item in items)


def fill(template: str, values: Mapping[str, Sequence[str]]) -> str | None:
    """*template* with its placeholders filled and shell-quoted; ``None`` if one is empty.

    Only the documented placeholders are touched, so ``${HOME}`` and an awk
    program's braces pass through. ``{python_tests}`` is one comma-joined
    word, which is what ``python/run-tests --testnames`` takes.
    """
    missing = False

    def sub(match: re.Match[str]) -> str:
        nonlocal missing
        items = list(values.get(match.group(1)) or [])
        if not items:
            missing = True
            return ""
        if match.group(1) == "python_tests":
            return shlex.quote(",".join(items))
        return _quote_all(items)

    filled = _PLACEHOLDER.sub(sub, template)
    return None if missing else filled


def _clean(log: str) -> str:
    return "\n".join(_ANSI.sub("", line) for line in log.splitlines())


def pytest_nodes(log: str) -> list[str]:
    """pytest node ids from its short summary: ``FAILED tests/test_x.py::test_y - ...``."""
    nodes: list[str] = []
    for found in _PYTEST_NODE.finditer(_clean(log)):
        if found.group(1) not in nodes:
            nodes.append(found.group(1))
    return nodes[:8]


def _repo_path(logged: str, files: frozenset[str]) -> str:
    """The repo path a compiler logged as an absolute runner path, or ``""``."""
    parts = logged.strip("/").split("/")
    for i in range(len(parts)):
        candidate = "/".join(parts[i:])
        if candidate in files:
            return candidate
    return ""


def compile_error_paths(log: str, files: frozenset[str]) -> list[str]:
    """Repo paths of the sources a compiler's error lines name, in log order."""
    paths: list[str] = []
    for found in _COMPILE_PATH.finditer(_clean(log)):
        path = _repo_path(found.group(1), files)
        if path and path not in paths:
            paths.append(path)
    return paths


def artifact_id(pom: str) -> str:
    """A ``pom.xml``'s own ``artifactId``: the first one outside ``<parent>``."""
    text = re.sub(r"<!--.*?-->", "", pom, flags=re.DOTALL)
    text = re.sub(r"<parent>.*?</parent>", "", text, flags=re.DOTALL)
    found = re.search(r"<artifactId>\s*([^<\s]+)\s*</artifactId>", text)
    return found.group(1) if found else ""


def sbt_project_id(artifact: str) -> str:
    """Spark's sbt project for a Maven artifact: ``spark-sql_${scala.binary.version}`` is ``sql``.

    SparkBuild reads the Maven build (sbt-pom-reader), and its project ids are
    the artifact ids without ``spark-`` and the Scala suffix.
    """
    name = re.sub(r"_(?:\$\{scala\.binary\.version\}|2\.\d+)$", "", artifact)
    return name.removeprefix("spark-")


def _module_dir(path: str) -> str:
    return path.split("/src/", 1)[0] if "/src/" in path else ""


class _Tree:
    """What the planner may ask of the bad end's tree: its files, and a file's text."""

    def __init__(self, files: Sequence[str], read_file: Callable[[str], str | None]) -> None:
        self.files = frozenset(files)
        self._read = read_file
        self._projects: dict[str, str] = {}

    def sbt_project(self, path: str) -> str:
        module = _module_dir(path)
        if not module:
            return ""
        if module not in self._projects:
            pom = self._read(f"{module}/pom.xml") or ""
            self._projects[module] = sbt_project_id(artifact_id(pom)) if pom else ""
        return self._projects[module]

    def locate_suite(self, name: str) -> str:
        """The source file of a JVM suite, or ``""`` when there is none or more than one."""
        # org.apache.spark.sql.JoinSuite -> org/apache/spark/sql/JoinSuite; Foo$Bar lives in Foo.
        stem = name.replace(".", "/").split("$", 1)[0]
        endings = (f"/{stem}.scala", f"/{stem}.java")
        found = sorted(f for f in self.files if f.endswith(endings) and "/src/test/" in f)
        return found[0] if len(found) == 1 else ""


def _spark_suite_target(
    failure: CIFailure, suites: Sequence[str], tree: _Tree, cfg: BranchCIBisectConfig
) -> Target:
    by_project: dict[str, list[str]] = {}
    for suite in suites[:_MAX_SUITES]:
        path = tree.locate_suite(suite)
        project = tree.sbt_project(path) if path else ""
        # A qualified name is exact; a bare one is a glob anchored at a package dot.
        pattern = suite if "." in suite else f"*.{suite}"
        by_project.setdefault(project, []).append(pattern)
    tasks = [
        f"{project + '/' if project else ''}testOnly {' '.join(patterns)}"
        for project, patterns in sorted(by_project.items())
    ]
    names = [s.rsplit(".", 1)[-1] for s in suites[:_MAX_SUITES]]
    where = ", ".join(p for p in sorted(by_project) if p) or "every sbt project"
    return Target(
        key="",
        label=f"{', '.join(names)} ({where})",
        kind="suite",
        command=f"{cfg.sbt_command} {_quote_all(tasks)}",
        jobs=[failure.name],
        fail_pattern=_SUITE_FAILED.pattern,
        why=f"`{failure.name}` failed in {', '.join(names)}; only that runs",
    )


def _spark_compile_target(failure: CIFailure, tree: _Tree, cfg: BranchCIBisectConfig) -> Target:
    paths = compile_error_paths(failure.log, tree.files)
    projects: list[str] = []
    for path in paths:
        project = tree.sbt_project(path)
        if project and project not in projects:
            projects.append(project)
    tasks = [f"{p}/Test/compile" for p in projects] or ["Test/compile"]
    return Target(
        key="",
        label=f"compile {', '.join(projects) or 'everything'}",
        kind="compile",
        command=f"{cfg.sbt_command} {_quote_all(tasks)}",
        jobs=[failure.name],
        fail_pattern=_COMPILE_FAILED.pattern,
        why=(
            f"`{failure.name}` stopped compiling"
            + (f" in {', '.join(paths[:3])}" if paths else "")
            + "; only that compiles"
        ),
    )


def _spark_target(
    failure: CIFailure, category: str, tree: _Tree, cfg: BranchCIBisectConfig
) -> Target | None:
    if category == "compile" or _COMPILE_JOB.search(failure.log):
        return _spark_compile_target(failure, tree, cfg)
    suites = failed_jvm_suites(failure.log)
    if suites:
        return _spark_suite_target(failure, suites, tree, cfg)
    modules = failed_python_modules(failure.log)
    if modules:
        return Target(
            key="",
            label=", ".join(modules[:_MAX_SUITES]),
            kind="python",
            command=(
                "python/run-tests --python-executables=python3 --testnames "
                + shlex.quote(",".join(modules[:_MAX_SUITES]))
            ),
            jobs=[failure.name],
            needs_build=True,
            fail_pattern=_PYTHON_FAILED.pattern,
            why=f"`{failure.name}` had failures in {', '.join(modules[:3])}; only those run",
        )
    if _glob(failure.name, _SPARK_LINT_JOB) or _glob(failure.check, _SPARK_LINT_JOB):
        for step, script in _SPARK_LINT_STEPS:
            if failure.step and _glob(failure.step, step):
                return Target(
                    key="",
                    label=step,
                    kind="lint",
                    command=script,
                    jobs=[failure.name],
                    why=f"`{failure.name}` failed at *{failure.step}*; `{script}` is that step",
                )
    return None


def _rule_target(failure: CIFailure, rule: BisectCommandConfig) -> Target | None:
    if rule.job and not (_glob(failure.name, rule.job) or _glob(failure.check, rule.job)):
        return None
    if rule.step and not _glob(failure.step, rule.step):
        return None
    suites = failed_jvm_suites(failure.log)
    values: dict[str, Sequence[str]] = {
        "suites": suites,
        "suite_names": [s.rsplit(".", 1)[-1] for s in suites],
        "python_tests": failed_python_modules(failure.log),
        "tests": failed_tests(failure.log),
        "pytest_nodes": pytest_nodes(failure.log),
    }
    command = fill(rule.command, values)
    if command is None:
        return None
    return Target(
        key="",
        label=command if len(command) <= 80 else command[:77] + "...",
        kind="rule",
        command=command,
        jobs=[failure.name],
        needs_build=rule.needs_build,
        fail_pattern=rule.fail_pattern,
        why=f"`{failure.name}` matches the project's branch_ci.bisect.commands rule",
    )


def _generic_target(failure: CIFailure, test_command: str) -> Target | None:
    nodes = pytest_nodes(failure.log)
    if not nodes or "{tests}" not in test_command:
        return None
    return Target(
        key="",
        label=", ".join(n.rsplit("/", 1)[-1] for n in nodes[:_MAX_SUITES]),
        kind="pytest",
        command=test_command.replace("{tests}", _quote_all(nodes[:_MAX_SUITES])),
        jobs=[failure.name],
        needs_build=True,
        fail_pattern=_PYTEST_FAILED.pattern,
        why=f"`{failure.name}` failed in {len(nodes)} pytest test(s); only those run",
    )


def plan_targets(
    failures: Sequence[CIFailure],
    causes: Sequence[RootCause],
    *,
    cfg: BranchCIBisectConfig,
    spark: bool,
    test_command: str,
    files: Sequence[str],
    read_file: Callable[[str], str | None],
) -> tuple[list[Target], list[str]]:
    """The narrowed commands for an incident, most likely cause first, and what has none.

    A cause the dig called a flake is not bisected: there is no commit to
    find. Failures whose commands come out the same are one target naming
    every job.
    """
    tree = _Tree(files, read_file)
    by_name = {f.name: f for f in failures}
    targets: dict[str, Target] = {}
    notes: list[str] = []
    ordered: list[tuple[CIFailure, str]] = []
    for cause in causes:
        if cause.cause == "flake":
            notes.extend(f"`{job}` looks like a flake" for job in cause.jobs)
            continue
        for job in cause.jobs:
            failure = by_name.get(job)
            if failure is not None and all(f is not failure for f, _ in ordered):
                ordered.append((failure, cause.category))
    flaky = {job for c in causes if c.cause == "flake" for job in c.jobs}
    # A failure no cause names (the dig saw fewer jobs) is still a failure.
    ordered.extend(
        (f, "") for f in failures if f.name not in flaky and all(f is not g for g, _ in ordered)
    )
    for failure, category in ordered:
        target: Target | None = None
        for rule in cfg.commands:
            target = _rule_target(failure, rule)
            if target is not None:
                break
        if target is None and spark:
            target = _spark_target(failure, category, tree, cfg)
        if target is None:
            target = _generic_target(failure, test_command)
        if target is None:
            notes.append(
                f"no narrower command known for `{failure.name}` (a branch_ci.bisect.commands "
                "rule for it would give one)"
            )
            continue
        target.key = target.command
        kept = targets.get(target.key)
        if kept is None:
            targets[target.key] = target
        elif failure.name not in kept.jobs:
            kept.jobs.append(failure.name)
    return list(targets.values())[: cfg.max_targets], notes


def classify_outcome(result: Mapping[str, object], target: Target) -> tuple[str, str]:
    """``(outcome, why)`` for one container run of *target*.

    "fail" means the narrowed command failed *the way it failed in CI*: for a
    suite, a suite failure in the output, not a missing launcher. Whatever
    else went wrong (a timeout, a prepare step that failed, code that did not
    compile under a test target, an exit with no failure in its output) is
    "skip": this commit says nothing either way.
    """
    code = result.get("exit_code")
    if result.get("timed_out"):
        return SKIP, "timed out"
    if result.get("build_failed"):
        return SKIP, "the build step failed, so nothing was tested"
    if code == 0:
        return PASS, "passed"
    text = f"{result.get('stdout') or ''}\n{result.get('stderr') or ''}"
    if target.fail_pattern:
        if re.search(target.fail_pattern, text, re.MULTILINE):
            return FAIL, f"failed (exit {code})"
        if target.kind != "compile" and _COMPILE_FAILED.search(text):
            return SKIP, "did not compile, so the test never ran"
        return SKIP, f"exited {code} without the failure showing in the output"
    return FAIL, f"failed (exit {code})"


@dataclass
class Budget:
    """Container runs left, shared by every target of one bisect."""

    limit: int
    used: int = 0

    @property
    def left(self) -> int:
        return self.limit - self.used


Probe = Callable[[Target, str], Step]


def bisect_target(
    target: Target,
    chain: Sequence[str],
    good: str,
    *,
    probe: Probe,
    budget: Budget,
    guesses: Sequence[str] = (),
) -> TargetResult:
    """Find the first commit of *chain* at which *target* fails.

    *chain* is the range, oldest first, ending at the first red commit; *good*
    is the commit before it, which CI saw green (it is re-run here only when
    the answer rests on it). *guesses* are culprits worth trying before the
    binary search: the dig's, or another target's confirmed one.
    """
    result = TargetResult(target=target)
    if not chain:
        result.note = "no commit in the range to test"
        return result
    known: dict[str, str] = {}

    def run(sha: str) -> str | None:
        if sha in known:
            return known[sha]
        if budget.left <= 0:
            return None
        step = probe(target, sha)
        budget.used += 1
        known[sha] = step.outcome
        result.steps.append(step)
        return step.outcome

    bad = chain[-1]
    first = run(bad)
    if first is None:
        result.note = f"no runs left (branch_ci.bisect.max_runs is {budget.limit})"
        return result
    if first == PASS:
        result.verdict = "not-reproduced"
        result.note = (
            f"`{target.label}` passes at {bad[:10]}, the first red commit: the failure did not "
            "reproduce here. Either it is a flake, or it needs something CI's runner has and "
            "this container does not, or it needs more of the build than this one part"
        )
        return result
    if first == SKIP:
        result.note = (
            f"could not run `{target.label}` at the first red commit {bad[:10]}: "
            f"{result.steps[-1].why}"
        )
        return result

    index = {sha: i for i, sha in enumerate(chain)}
    lo, hi = -1, len(chain) - 1
    for guess in guesses:
        i = index.get(guess)
        if i is None or not lo < i <= hi:
            continue
        outcome = FAIL if i == hi else run(chain[i])
        if outcome is None:
            break
        if outcome == PASS:
            lo = i
            continue
        if outcome == FAIL:
            hi = i
            if i > 0:
                parent = run(chain[i - 1])
                if parent == PASS:
                    lo = i - 1
                elif parent == FAIL:
                    hi = i - 1
            break

    skipped: set[int] = set()
    while hi - lo > 1:
        open_ = [k for k in range(lo + 1, hi) if k not in skipped]
        if not open_:
            break
        mid = (lo + hi) // 2
        k = min(open_, key=lambda j: (abs(j - mid), j))
        outcome = run(chain[k])
        if outcome is None:
            break
        if outcome == PASS:
            lo = k
        elif outcome == FAIL:
            hi = k
        else:
            skipped.add(k)

    if hi - lo > 1:
        result.verdict = "narrowed"
        result.candidates = list(chain[lo + 1 : hi + 1])
        stuck = all(k in skipped for k in range(lo + 1, hi))
        result.note = f"one of {len(result.candidates)} commits: " + (
            "the others between them could not be built or run here"
            if stuck
            else f"branch_ci.bisect.max_runs ({budget.limit}) ran out"
        )
        return result

    culprit = chain[hi]
    result.culprit = culprit
    if lo >= 0:
        result.verdict = "confirmed"
        result.parent = chain[lo]
        result.note = (
            f"`{target.label}` passes at {chain[lo][:10]} and fails at {culprit[:10]}, "
            "the commit after it"
        )
        return result
    if not good:
        result.verdict = "narrowed"
        result.candidates = [culprit]
        result.note = (
            f"{culprit[:10]} is the oldest commit read and it fails; nothing older is "
            "known to pass to compare it with"
        )
        return result
    outcome = run(good)
    if outcome == PASS:
        result.verdict = "confirmed"
        result.parent = good
        result.note = (
            f"`{target.label}` passes at {good[:10]}, the last green commit, and fails at "
            f"{culprit[:10]}, the commit after it"
        )
    elif outcome == FAIL:
        result.verdict = "predates-range"
        result.culprit = ""
        result.note = (
            f"`{target.label}` fails at {good[:10]} too, the last commit CI saw green: here it "
            "fails before this range, so this container differs from CI's runner, or the "
            "failure needs more than this one part to show"
        )
    else:
        result.verdict = "narrowed"
        result.candidates = [culprit]
        result.note = f"{culprit[:10]} fails here; its parent {good[:10]} " + (
            "could not be run here" if outcome == SKIP else "was not re-run (no runs left)"
        )
    return result


def overall(results: Sequence[TargetResult]) -> tuple[str, str]:
    """``(verdict, culprit)`` for a bisect: its best answer, and the first confirmed culprit."""
    if not results:
        return "inconclusive", ""
    rank = {v: i for i, v in enumerate(VERDICT_ORDER)}
    best = min(results, key=lambda r: rank.get(r.verdict, len(rank)))
    culprit = next((r.culprit for r in results if r.verdict == "confirmed" and r.culprit), "")
    return best.verdict, culprit


def confirm_causes(causes: Sequence[RootCause], results: Sequence[TargetResult]) -> list[RootCause]:
    """The dig's causes with each confirmed culprit written onto the cause of its jobs."""
    updated = [RootCause.from_dict(c.to_dict()) for c in causes]
    for result in results:
        if result.verdict != "confirmed" or not result.culprit:
            continue
        jobs = set(result.target.jobs)
        for cause in updated:
            if cause.cause == "flake" or not jobs & set(cause.jobs):
                continue
            proof = (
                f"Bisect: `{result.target.command}` passes at {result.parent[:10]} and fails "
                f"at {result.culprit[:10]}."
            )
            if cause.culprit != result.culprit:
                cause.next_step = (
                    f"{result.culprit[:10]} is confirmed by a bisect: revert it, or fix forward."
                )
            cause.cause = "commit"
            cause.culprit = result.culprit
            cause.confidence = "confirmed"
            if not cause.evidence.startswith("Bisect:"):
                cause.evidence = f"{proof}\n{cause.evidence}".strip()
    return updated


def guesses_for(
    target: Target,
    causes: Sequence[RootCause],
    incident_culprit: str,
    suspects: Sequence[Mapping[str, object]],
    confirmed: Sequence[str],
) -> list[str]:
    """Culprits worth one run each before the binary search, likeliest first."""
    jobs = set(target.jobs)
    order = list(confirmed)
    order += [c.culprit for c in causes if c.culprit and jobs & set(c.jobs)]
    order.append(incident_culprit)
    top = top_suspect(suspects)
    if top is not None:
        order.append(str(top.get("sha") or ""))
    unique: list[str] = []
    for sha in order:
        if sha and sha not in unique:
            unique.append(sha)
    return unique


# --------------------------------------------------------------------------
# The git half: the range, the tree
# --------------------------------------------------------------------------


def _git(repo_path: Path, *args: str, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], capture_output=True, text=True, cwd=str(repo_path), timeout=timeout
    )


def _have(repo_path: Path, sha: str) -> bool:
    from franktheunicorn.worker.test_workspace import _ensure_ref

    return bool(sha) and _ensure_ref(repo_path, sha)


def _parent(repo_path: Path, sha: str) -> str:
    proc = _git(repo_path, "rev-parse", "--verify", "--quiet", f"{sha}^")
    return proc.stdout.strip() if proc.returncode == 0 else ""


def commit_range(
    repo_path: Path, incident: BranchCIIncident, cfg: BranchCIBisectConfig
) -> tuple[str, list[str], str]:
    """``(good, chain, note)``: the last green commit, the range oldest first, and caveats.

    A push series runs on the code it tested, so the range is exactly the last
    green run's sha to the first red one's. A scheduled one built another
    branch (``tested_branch``), whose head at the last green run is the
    newest commit on the first red one's first-parent line from before it.
    The chain is that line, so a merge commit is one step: "this merge broke
    it". If git cannot say, the dig's suspects are the range.
    """
    series = incident.series
    # Stored in score order (the page shows the likeliest first); the ends of
    # the range are the ends of the range's own order.
    stored = [s for s in incident.suspects if isinstance(s, dict)]
    suspects = [str(s.get("sha") or "") for s in in_range_order(stored) if s.get("sha")]
    notes: list[str] = []
    if series.tested_branch == series.branch:
        good, bad = incident.last_good_sha, incident.first_bad_sha
    else:
        bad = suspects[-1] if suspects else ""
        good = ""
        if bad and incident.last_good_at is not None and _have(repo_path, bad):
            proc = _git(
                repo_path,
                "rev-list",
                "-1",
                "--first-parent",
                f"--before={incident.last_good_at.isoformat()}",
                bad,
            )
            good = proc.stdout.strip() if proc.returncode == 0 else ""
    if not bad:
        return "", [], "no first red commit on the tested branch to bisect from"
    if not _have(repo_path, bad):
        return "", [], f"{bad[:10]} is not in the clone, and fetching it failed"
    if not good and suspects and _have(repo_path, suspects[0]):
        good = _parent(repo_path, suspects[0])
        notes.append("no green run to start from; the oldest suspect's parent stands in")
    chain: list[str] = []
    if good and _have(repo_path, good):
        proc = _git(repo_path, "rev-list", "--first-parent", "--reverse", f"{good}..{bad}")
        if proc.returncode == 0:
            chain = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if not chain:
        if good == bad:
            return good, [], "the same commit was green before: nothing landed to bisect"
        if suspects:
            chain = suspects
            notes.append("git could not list the range; the dig's suspects are used")
    if not chain:
        return good, [], "no commit landed between the last green run and the first red one"
    if len(chain) > cfg.max_range:
        notes.append(
            f"the range has {len(chain)} commits; only the newest {cfg.max_range} are "
            "searched (branch_ci.bisect.max_range)"
        )
        chain = chain[-cfg.max_range :]
        good = _parent(repo_path, chain[0])
    return good, chain, "; ".join(notes)


def list_files(repo_path: Path, sha: str) -> list[str]:
    proc = _git(repo_path, "ls-tree", "-r", "--name-only", sha)
    return proc.stdout.splitlines() if proc.returncode == 0 else []


def show_file(repo_path: Path, sha: str, path: str) -> str | None:
    proc = _git(repo_path, "show", f"{sha}:{path}")
    return proc.stdout if proc.returncode == 0 else None


def commit_line(repo_path: Path, sha: str) -> tuple[str, str]:
    """``(title, author)`` of *sha* in the clone, or blanks."""
    proc = _git(repo_path, "log", "-1", "--format=%s%x00%an", sha)
    if proc.returncode != 0 or "\x00" not in proc.stdout:
        return "", ""
    title, _, author = proc.stdout.strip().partition("\x00")
    return title, author


# --------------------------------------------------------------------------
# The Django half: candidates, the run, the incident
# --------------------------------------------------------------------------


def latest_bisect(incident: BranchCIIncident) -> BranchCIBisect | None:
    return incident.bisects.order_by("-created_at").first()


def confirmed_results(incident: BranchCIIncident) -> list[TargetResult]:
    """The newest finished bisect's confirmed targets, for a re-dig to keep."""
    bisect = incident.bisects.filter(status="done").order_by("-created_at").first()
    if bisect is None:
        return []
    return [r for r in results_from(bisect.targets) if r.verdict == "confirmed"]


def apply_to_incident(incident: BranchCIIncident, results: Sequence[TargetResult]) -> bool:
    """Write confirmed culprits onto the incident's causes. ``True`` if anything changed."""
    if not any(r.verdict == "confirmed" and r.culprit for r in results):
        return False
    causes = confirm_causes(causes_from(incident.root_causes), results)
    if not causes:
        return False
    incident.root_causes = [c.to_dict() for c in causes]
    incident.cause = overall_cause(causes)
    incident.culprit_sha = overall_culprit(causes) or next(
        r.culprit for r in results if r.verdict == "confirmed" and r.culprit
    )
    incident.summary = describe(causes, incident.suspects)
    incident.save(update_fields=["root_causes", "cause", "culprit_sha", "summary", "updated_at"])
    return True


def _bisectable(incident: BranchCIIncident) -> bool:
    causes = causes_from(incident.root_causes)
    if causes and all(c.cause == "flake" for c in causes):
        return False
    return bool(incident.suspects)


def bisect_candidates(project: Project) -> list[BranchCIIncident]:
    """Open, dug incidents of *project* never bisected that have a range and a real failure."""
    rows = (
        BranchCIIncident.objects.filter(project=project, status="open", dig_status="dug")
        .filter(bisects__isnull=True)
        .select_related("series", "project")
        .order_by("created_at")
    )
    return [row for row in rows if _bisectable(row)]


def in_flight(incident_ids: Sequence[int]) -> set[int]:
    """Which of *incident_ids* have a bisect command pending or running."""
    from franktheunicorn.core.models import WorkerCommand

    wanted = set(incident_ids)
    busy: set[int] = set()
    for kwargs in WorkerCommand.objects.filter(
        command=COMMAND, status__in=("pending", "running")
    ).values_list("kwargs", flat=True):
        incident_id = (kwargs or {}).get("incident_id")
        if isinstance(incident_id, int) and incident_id in wanted:
            busy.add(incident_id)
    return busy


_announced: set[int] = set()
_announced_lock = threading.Lock()


def _announce_once(incident: BranchCIIncident, message: str, *args: object) -> None:
    with _announced_lock:
        if incident.pk in _announced:
            return
        _announced.add(incident.pk)
    logger.info(message, *args)


def queue_due_bisects(project: Project, project_config: ProjectConfig) -> int:
    """Queue the automatic bisect of *project*'s next candidate: one in flight at a time.

    One at a time per project because a bisect is up to ``max_runs`` heavy
    container runs, and two at once would halve each other's CPU. The next
    sweep queues the next one.
    """
    from franktheunicorn.security.queue import PRIORITY_BULK, queue_branch_ci_bisect

    cfg = project_config.branch_ci.bisect
    if not cfg.enabled:
        return 0
    candidates = bisect_candidates(project)
    if not candidates:
        return 0
    if not project_config.tests.enabled:
        for incident in candidates:
            _announce_once(
                incident,
                "Branch CI: not bisecting incident #%d (%s) — tests.enabled is false for %s; "
                "the bisect re-runs the failed part in the test runner's container",
                incident.pk,
                incident.series,
                project.full_name,
            )
        return 0
    open_ids = list(
        BranchCIIncident.objects.filter(project=project, status="open").values_list("pk", flat=True)
    )
    if in_flight(open_ids):
        return 0
    incident = candidates[0]
    queued = queue_branch_ci_bisect(incident.pk, priority=PRIORITY_BULK, trigger="auto")
    if queued:
        logger.info("Branch CI: bisect of incident #%d (%s) queued", incident.pk, incident.series)
    return int(queued)


def _save_progress(bisect: BranchCIBisect, results: Sequence[TargetResult]) -> None:
    bisect.targets = [r.to_dict() for r in results]
    bisect.save(update_fields=["targets", "runs_used", "updated_at"])


def _finish(bisect: BranchCIBisect, status: str, note: str) -> str:
    bisect.status = status
    bisect.note = note[:1000]
    bisect.finished_at = timezone.now()
    bisect.save()
    return note


@dataclass
class _Sandbox:
    """Runs one target at one commit in the test runner's container."""

    runner: TestRunner
    docker: _DockerClient
    image: str
    repo_path: Path
    project_config: ProjectConfig

    def probe(self, target: Target, sha: str) -> Step:
        from franktheunicorn.worker.test_workspace import pr_branch_workspace

        tests = self.project_config.tests
        cfg = self.project_config.branch_ci.bisect
        started = time.monotonic()
        try:
            if tests.build_command:
                # Trusted code (it is on the branch), so the warm may have
                # network; a no-op while the build files are unchanged.
                self.runner.warm_build_cache(
                    self.docker,
                    self.image,
                    self.repo_path,
                    sha,
                    self.project_config,
                )
        except Exception as exc:
            return Step(
                sha=sha,
                outcome=SKIP,
                why=f"the build cache could not be warmed: {exc}"[:300],
                seconds=time.monotonic() - started,
            )
        prepare = [cfg.setup_command]
        if target.needs_build and tests.build_command:
            prepare.append(tests.build_command)
        try:
            with pr_branch_workspace(self.repo_path, sha) as workspace:
                result = self.runner.run_command(
                    self.docker,
                    self.image,
                    workspace,
                    target.command,
                    self.project_config,
                    prepare=prepare,
                )
        except Exception as exc:
            return Step(
                sha=sha,
                outcome=SKIP,
                why=f"{type(exc).__name__}: {exc}"[:300],
                seconds=time.monotonic() - started,
            )
        outcome, why = classify_outcome(dict(result), target)
        output = f"{result.get('stdout') or ''}\n{result.get('stderr') or ''}".strip()
        return Step(
            sha=sha,
            outcome=outcome,
            why=why,
            exit_code=result.get("exit_code"),
            seconds=time.monotonic() - started,
            tail=_clean(output)[-_MAX_TAIL:],
        )


def run_bisect(
    incident: BranchCIIncident,
    project_config: ProjectConfig,
    *,
    client: ForgeClient | None,
    repo_path: Path | None,
    trigger: str = "operator",
    runner: TestRunner | None = None,
) -> str:
    """Bisect *incident* on the failed part, recording a :class:`BranchCIBisect`.

    Returns one line saying what it found or why it did not run. A gate that
    stops it (no test runner, no Docker, no clone, no range, nothing narrower
    than the whole build) is a ``skipped`` row whose note says what to set,
    and the incident page shows it. A crash part-way marks the row ``failed``
    with the error, rather than leaving it "running" for ever, and re-raises.
    """
    bisect = BranchCIBisect.objects.create(
        incident=incident,
        trigger=trigger,
        max_runs=project_config.branch_ci.bisect.max_runs,
        status="running",
    )
    try:
        return _run_bisect(
            bisect, project_config, client=client, repo_path=repo_path, runner=runner
        )
    except Exception as exc:
        _finish(bisect, "failed", f"{type(exc).__name__}: {exc}")
        raise


def _run_bisect(
    bisect: BranchCIBisect,
    project_config: ProjectConfig,
    *,
    client: ForgeClient | None,
    repo_path: Path | None,
    runner: TestRunner | None,
) -> str:
    from franktheunicorn.worker.test_image import resolve_image
    from franktheunicorn.worker.test_runner import TestRunner
    from franktheunicorn.worker.test_workspace import pr_branch_workspace

    incident = bisect.incident
    project = incident.project
    cfg = project_config.branch_ci.bisect
    tests = project_config.tests
    prefix = f"bisect of incident #{incident.pk} ({incident.series})"

    def skip(note: str, *, warn: bool = False) -> str:
        (logger.warning if warn else logger.info)("Branch CI: %s not run — %s", prefix, note)
        return f"{prefix}: not run — {_finish(bisect, 'skipped', note)}"

    if not tests.enabled:
        return skip(
            f"tests.enabled is false for {project.full_name}: the bisect re-runs the failed "
            "part in the test runner's container, so the project needs a tests: block"
        )
    if repo_path is None or not repo_path.is_dir():
        return skip(f"no clone of {project.full_name} (FRANK_REPOS_DIR)", warn=True)
    runner = runner or TestRunner()
    docker = runner._get_docker()
    if docker is None:
        return skip("Docker is not available to the worker", warn=True)

    good, chain, range_note = commit_range(repo_path, incident, cfg)
    bisect.good_sha = good
    bisect.bad_sha = chain[-1] if chain else ""
    bisect.range_size = len(chain)
    if not chain:
        return skip(range_note)

    raw: list[dict[str, object]] = []
    if client is not None:
        raw = list(
            client.get_workflow_run_failures(project.owner, project.repo, incident.first_bad_run_id)
        )
    failures = [f for f in (CIFailure.from_dict(item) for item in raw) if f is not None]
    if not failures:
        return skip("could not read the first red run's failed jobs and their logs")
    bad = chain[-1]
    causes = causes_from(incident.root_causes)
    targets, plan_notes = plan_targets(
        failures,
        causes,
        cfg=cfg,
        spark=uses_spark_profile(project_config),
        test_command=tests.test_command,
        files=list_files(repo_path, bad),
        read_file=lambda path: show_file(repo_path, bad, path),
    )
    if not targets:
        return skip("nothing narrower than the whole build to run: " + "; ".join(plan_notes))

    results = [TargetResult(target=t, verdict="pending") for t in targets]
    _save_progress(bisect, results)
    try:
        with pr_branch_workspace(repo_path, bad) as workspace:
            image = resolve_image(docker, project.owner, project.repo, tests, workspace)
    except Exception as exc:
        note = f"could not build the test image at {bad[:10]}: {type(exc).__name__}: {exc}"
        logger.warning("Branch CI: %s failed — %s", prefix, note)
        return f"{prefix}: {_finish(bisect, 'failed', note)}"

    sandbox = _Sandbox(runner, docker, image, repo_path, project_config)
    budget = Budget(cfg.max_runs)
    confirmed: list[str] = []
    for i, target in enumerate(targets):
        live = results[i]

        def probe(t: Target, sha: str, live: TargetResult = live) -> Step:
            step = sandbox.probe(t, sha)
            live.steps.append(step)
            bisect.runs_used = budget.used + 1
            _save_progress(bisect, results)
            logger.info(
                "Branch CI: %s — %s at %s: %s (%s, %.0fs)",
                prefix,
                t.label,
                sha[:10],
                step.outcome,
                step.why,
                step.seconds,
            )
            return step

        found = bisect_target(
            target,
            chain,
            good,
            probe=probe,
            budget=budget,
            guesses=guesses_for(target, causes, incident.culprit_sha, incident.suspects, confirmed),
        )
        found.steps = live.steps
        results[i] = found
        bisect.runs_used = budget.used
        _save_progress(bisect, results)
        if found.verdict == "confirmed" and found.culprit:
            confirmed.append(found.culprit)

    verdict, culprit = overall(results)
    bisect.verdict = verdict
    bisect.culprit_sha = culprit
    if culprit:
        title, author = commit_line(repo_path, culprit)
        bisect.culprit_title = title[:300]
        bisect.culprit_author = author[:200]
    notes = [f"{r.target.label}: {r.note}" for r in results if r.note]
    if range_note:
        notes.append(range_note)
    if plan_notes:
        notes.append("not bisected: " + "; ".join(plan_notes))
    _finish(bisect, "done", "; ".join(notes))
    changed = apply_to_incident(incident, results)
    outcome = (
        f"{prefix}: {verdict}"
        + (f" — {culprit[:10]} {bisect.culprit_title}".rstrip() if culprit else "")
        + f" ({budget.used} run(s) over {len(chain)} commit(s), {len(targets)} target(s))"
    )
    if changed:
        outcome += "; the incident now names it"
    logger.info("Branch CI: %s", outcome)
    return outcome


def bisect_incident(
    incident: BranchCIIncident,
    operator_config: OperatorConfig,
    *,
    repo_path: Path | None,
    trigger: str = "operator",
) -> str:
    """The worker command's body: the project's config and forge client, then :func:`run_bisect`."""
    from franktheunicorn.review.branch_ci import _client_for, _project_config_for

    project_config = _project_config_for(incident.project)
    client = _client_for(project_config, operator_config)
    try:
        return run_bisect(
            incident, project_config, client=client, repo_path=repo_path, trigger=trigger
        )
    finally:
        if client is not None:
            client.close()
