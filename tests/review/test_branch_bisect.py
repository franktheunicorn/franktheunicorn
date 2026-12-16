"""Tests for the branch-CI bisect (review/branch_bisect.py).

Covered here:

* what "the failed part" is for each kind of failure, and the command that
  re-runs only it;
* how a run's output becomes pass / fail / skip;
* the search: reproduce first, try the dig's culprit first, binary search,
  skips, the run budget;
* the git range;
* the full run against a real git history with a fake container;
* the automatic queueing, the worker command and the alert.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Collection
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from franktheunicorn.config.models import (
    BisectCommandConfig,
    BranchCIBisectConfig,
    BranchCIConfig,
    OperatorConfig,
    ProjectConfig,
    TestExecutionConfig,
)
from franktheunicorn.core.models import Alert, BranchCIBisect, Project, WorkerCommand
from franktheunicorn.review import branch_bisect, branch_ci
from franktheunicorn.review.branch_bisect import (
    FAIL,
    PASS,
    SKIP,
    Budget,
    Step,
    Target,
    TargetResult,
    apply_to_incident,
    artifact_id,
    bisect_candidates,
    bisect_target,
    classify_outcome,
    commit_range,
    compile_error_paths,
    confirm_causes,
    confirmed_results,
    fill,
    guesses_for,
    overall,
    plan_targets,
    pytest_nodes,
    queue_due_bisects,
    results_from,
    run_bisect,
    sbt_project_id,
)
from franktheunicorn.review.branch_ci import RootCause, causes_from
from franktheunicorn.review.ci_failure import (
    CIFailure,
    failed_jvm_suites,
    failed_python_modules,
)
from franktheunicorn.security.queue import (
    PRIORITY_BULK,
    PRIORITY_INTERACTIVE,
    queue_branch_ci_bisect,
)
from tests.factories import (
    BranchCIBisectFactory,
    BranchCIIncidentFactory,
    BranchCISeriesFactory,
    ProjectFactory,
)

SQL_JOB = "Run / Build modules: sql - other tests"
HIVE_JOB = "Run / Build modules: hive - slow tests"
PY_JOB = "Run / Build modules: pyspark-sql, pyspark-resource"
LINT_JOB = "Run / Linters, licenses, and dependencies"
JOIN = "org.apache.spark.sql.JoinSuite"
JOIN_PATH = "sql/core/src/test/scala/org/apache/spark/sql/JoinSuite.scala"
FOO = "sql/core/src/main/scala/org/apache/spark/sql/Foo.scala"
SQL_POM = """<?xml version="1.0"?>
<project>
  <!-- <artifactId>commented-out</artifactId> -->
  <parent>
    <groupId>org.apache.spark</groupId>
    <artifactId>spark-parent_${scala.binary.version}</artifactId>
  </parent>
  <artifactId>spark-sql_${scala.binary.version}</artifactId>
  <dependencies>
    <dependency><artifactId>spark-core_${scala.binary.version}</artifactId></dependency>
  </dependencies>
</project>
"""
SBT_LOG = (
    "[info] JoinSuite:\n"
    "[info] - broadcast join *** FAILED *** (12 milliseconds)\n"
    "[error] Failed tests:\n"
    f"[error] \t{JOIN}\n"
    "[error] (sql / Test / test) sbt.TestsFailedException: Tests unsuccessful\n"
)
COMPILE_LOG = (
    f"[error] /home/runner/work/spark/spark/{FOO}:12:3: not found: value bar\n"
    "[error] (sql / Compile / compileIncremental) Compilation failed\n"
)
PY_LOG = "Had test failures in pyspark.sql.tests.test_dataframe with python3; see logs.\n"
FILES = [JOIN_PATH, FOO, "sql/core/pom.xml", "core/pom.xml"]
TREE = {"sql/core/pom.xml": SQL_POM}
SPARK_CFG = BranchCIBisectConfig()


def _read(path: str) -> str | None:
    return TREE.get(path)


def _plan(
    failures: list[CIFailure],
    causes: list[RootCause] | None = None,
    *,
    cfg: BranchCIBisectConfig = SPARK_CFG,
    spark: bool = True,
    test_command: str = "python -m pytest {tests} --tb=short -q",
    files: list[str] | None = None,
) -> tuple[list[Target], list[str]]:
    return plan_targets(
        failures,
        causes or [],
        cfg=cfg,
        spark=spark,
        test_command=test_command,
        files=FILES if files is None else files,
        read_file=_read,
    )


def _cause(
    jobs: list[str], *, cause: str = "commit", category: str = "test", **kw: Any
) -> RootCause:
    return RootCause(jobs=jobs, category=category, cause=cause, summary="s", next_step="n", **kw)


# --------------------------------------------------------------------------
# Reading the log
# --------------------------------------------------------------------------


class TestLogParsing:
    def test_jvm_suites_prefer_the_qualified_name(self) -> None:
        assert failed_jvm_suites(SBT_LOG) == [JOIN]

    def test_jvm_suites_from_an_abort_and_from_a_header_when_no_summary(self) -> None:
        log = (
            "[info] org.apache.spark.sql.hive.HiveSuite *** ABORTED *** (3 seconds)\n"
            "[info] DatasetSuite:\n"
            "[info] - map *** FAILED ***\n"
        )
        assert failed_jvm_suites(log) == ["org.apache.spark.sql.hive.HiveSuite", "DatasetSuite"]

    def test_python_modules(self) -> None:
        assert failed_python_modules(PY_LOG + PY_LOG) == ["pyspark.sql.tests.test_dataframe"]

    def test_pytest_nodes_from_the_short_summary(self) -> None:
        log = (
            "FAILED tests/test_a.py::TestA::test_b - AssertionError: x\n"
            "ERROR tests/test_c.py\n"
            "FAILED tests/test_a.py::TestA::test_b - again\n"
        )
        assert pytest_nodes(log) == ["tests/test_a.py::TestA::test_b", "tests/test_c.py"]

    def test_compile_paths_are_made_repo_relative(self) -> None:
        log = COMPILE_LOG + "[ERROR] /x/y/core/src/Gone.java:[3,1] cannot find symbol\n"
        assert compile_error_paths(log, frozenset(FILES)) == [FOO]

    def test_pom_artifact_skips_parent_and_comments(self) -> None:
        assert artifact_id(SQL_POM) == "spark-sql_${scala.binary.version}"
        assert artifact_id("<project></project>") == ""

    @pytest.mark.parametrize(
        ("artifact", "project"),
        [
            ("spark-sql_${scala.binary.version}", "sql"),
            ("spark-hive-thriftserver_2.13", "hive-thriftserver"),
            ("spark-connect-client-jvm_${scala.binary.version}", "connect-client-jvm"),
            ("spark-network-common_2.13", "network-common"),
        ],
    )
    def test_sbt_project_ids(self, artifact: str, project: str) -> None:
        assert sbt_project_id(artifact) == project


class TestFill:
    def test_quotes_and_joins(self) -> None:
        out = fill(
            "build/sbt {suites}; run --testnames {python_tests}; echo ${HOME} {x}",
            {"suites": ["a.B", "c$D"], "python_tests": ["m.one", "m.two"]},
        )
        assert out == "build/sbt a.B 'c$D'; run --testnames m.one,m.two; echo ${HOME} {x}"

    def test_an_empty_placeholder_passes_the_rule_over(self) -> None:
        assert fill("pytest {pytest_nodes}", {"pytest_nodes": []}) is None


# --------------------------------------------------------------------------
# Planning: the failed part, and how to re-run it
# --------------------------------------------------------------------------


class TestPlanTargets:
    def test_a_failed_suite_runs_alone_in_its_sbt_project(self) -> None:
        failure = CIFailure(check="Build", job=SQL_JOB, log=SBT_LOG)
        targets, notes = _plan([failure], [_cause([SQL_JOB])])
        assert notes == []
        [target] = targets
        assert target.kind == "suite"
        assert target.command == (f"build/sbt -Phive -Phive-thriftserver 'sql/testOnly {JOIN}'")
        assert target.label == "JoinSuite (sql)"
        assert target.jobs == [SQL_JOB]
        assert not target.needs_build

    def test_a_bare_suite_name_in_an_unknown_module_runs_across_projects(self) -> None:
        log = "[info] WeirdSuite:\n[info] - x *** FAILED ***\n"
        [target], _ = _plan([CIFailure(check="Build", job=SQL_JOB, log=log)])
        assert target.command.endswith("'testOnly *.WeirdSuite'")
        assert "every sbt project" in target.label

    def test_one_compile_error_in_nine_jobs_is_one_compile_of_one_module(self) -> None:
        jobs = [f"Run / Build modules: m{i}" for i in range(9)]
        failures = [CIFailure(check="Build", job=j, log=COMPILE_LOG) for j in jobs]
        [target], _ = _plan(failures, [_cause(jobs, category="compile")])
        assert target.kind == "compile"
        assert target.command == "build/sbt -Phive -Phive-thriftserver sql/Test/compile"
        assert target.jobs == jobs

    def test_a_compile_error_naming_no_known_module_compiles_everything(self) -> None:
        log = "[error] (x / Compile / compileIncremental) Compilation failed\n"
        [target], _ = _plan([CIFailure(check="Build", job=SQL_JOB, log=log)])
        assert target.command.endswith(" Test/compile")
        assert target.label == "compile everything"

    def test_a_pyspark_module_runs_after_the_build(self) -> None:
        [target], _ = _plan([CIFailure(check="Build", job=PY_JOB, log=PY_LOG)])
        assert target.kind == "python"
        assert target.needs_build
        assert target.command == (
            "python/run-tests --python-executables=python3 "
            "--testnames pyspark.sql.tests.test_dataframe"
        )

    def test_a_lint_step_runs_its_script(self) -> None:
        failure = CIFailure(check="Build", job=LINT_JOB, step="Scala linter", log="x")
        [target], _ = _plan([failure])
        assert (target.kind, target.command) == ("lint", "./dev/lint-scala")

    def test_a_flake_is_not_bisected(self) -> None:
        failure = CIFailure(check="Build", job=SQL_JOB, log=SBT_LOG)
        targets, notes = _plan([failure], [_cause([SQL_JOB], cause="flake")])
        assert targets == []
        assert notes == [f"`{SQL_JOB}` looks like a flake"]

    def test_a_failure_no_cause_names_is_still_planned(self) -> None:
        sql = CIFailure(check="Build", job=SQL_JOB, log=SBT_LOG)
        py = CIFailure(check="Build", job=PY_JOB, log=PY_LOG)
        targets, _ = _plan([sql, py], [_cause([PY_JOB])])
        assert [t.kind for t in targets] == ["python", "suite"]

    def test_a_project_rule_comes_first_and_an_empty_one_is_passed_over(self) -> None:
        cfg = BranchCIBisectConfig(
            commands=[
                BisectCommandConfig(job="*sql*", command="pytest {pytest_nodes}"),
                BisectCommandConfig(
                    job="*sql*",
                    command="./dev/run-one {suite_names}",
                    fail_pattern="BOOM",
                    needs_build=True,
                ),
            ]
        )
        [target], _ = _plan([CIFailure(check="Build", job=SQL_JOB, log=SBT_LOG)], cfg=cfg)
        assert target.kind == "rule"
        assert target.command == "./dev/run-one JoinSuite"
        assert target.fail_pattern == "BOOM"
        assert target.needs_build

    def test_a_rule_matches_on_step(self) -> None:
        cfg = BranchCIBisectConfig(
            commands=[BisectCommandConfig(step="Run tests", command="make check")]
        )
        hit = CIFailure(check="Build", job=SQL_JOB, step="Run tests", log="")
        miss = CIFailure(check="Build", job=HIVE_JOB, step="Build", log="")
        targets, notes = _plan([hit, miss], cfg=cfg, spark=False)
        assert [t.command for t in targets] == ["make check"]
        assert "no narrower command known" in notes[0]

    def test_anywhere_pytest_nodes_go_through_the_test_command(self) -> None:
        log = "FAILED tests/test_a.py::test_b - assert 1 == 2\n"
        [target], _ = _plan([CIFailure(check="CI", job="tests", log=log)], spark=False)
        assert target.kind == "pytest"
        assert target.command == "python -m pytest tests/test_a.py::test_b --tb=short -q"

    def test_a_test_command_without_a_slot_gives_nothing(self) -> None:
        log = "FAILED tests/test_a.py::test_b\n"
        targets, notes = _plan(
            [CIFailure(check="CI", job="tests", log=log)], spark=False, test_command="make test"
        )
        assert targets == []
        assert notes

    def test_targets_are_capped(self) -> None:
        failures = [
            CIFailure(check="Build", job=SQL_JOB, log=SBT_LOG),
            CIFailure(check="Build", job=PY_JOB, log=PY_LOG),
            CIFailure(check="Build", job=LINT_JOB, step="Java linter", log=""),
        ]
        targets, _ = _plan(failures, cfg=BranchCIBisectConfig(max_targets=2))
        assert len(targets) == 2


# --------------------------------------------------------------------------
# One run's outcome
# --------------------------------------------------------------------------


SUITE = Target(
    key="k",
    label="JoinSuite (sql)",
    kind="suite",
    command="build/sbt 'sql/testOnly x'",
    jobs=[SQL_JOB],
    fail_pattern=branch_bisect._SUITE_FAILED.pattern,
)


class TestClassifyOutcome:
    def test_pass(self) -> None:
        assert classify_outcome({"exit_code": 0}, SUITE) == (PASS, "passed")

    def test_a_timeout_or_a_failed_build_is_a_skip(self) -> None:
        assert classify_outcome({"exit_code": -1, "timed_out": True}, SUITE)[0] == SKIP
        assert classify_outcome({"exit_code": 1, "build_failed": True}, SUITE)[0] == SKIP

    def test_the_failure_showing_is_a_fail(self) -> None:
        assert classify_outcome({"exit_code": 1, "stdout": SBT_LOG}, SUITE)[0] == FAIL

    def test_not_compiling_under_a_test_target_is_a_skip(self) -> None:
        outcome, why = classify_outcome({"exit_code": 1, "stderr": COMPILE_LOG}, SUITE)
        assert (outcome, why) == (SKIP, "did not compile, so the test never ran")

    def test_an_exit_without_the_failure_is_a_skip(self) -> None:
        outcome, why = classify_outcome({"exit_code": 2, "stdout": "launcher missing"}, SUITE)
        assert outcome == SKIP
        assert "without the failure" in why

    def test_without_a_pattern_any_nonzero_exit_fails(self) -> None:
        lint = Target(key="l", label="lint", kind="lint", command="./dev/lint-scala", jobs=[])
        assert classify_outcome({"exit_code": 1}, lint)[0] == FAIL


# --------------------------------------------------------------------------
# The search
# --------------------------------------------------------------------------

CHAIN = [f"c{i:02d}" for i in range(16)]


def _probe(
    failing: Collection[str], calls: list[str], skipping: Collection[str] = ()
) -> Callable[[Target, str], Step]:
    def probe(target: Target, sha: str) -> Step:
        calls.append(sha)
        if sha in skipping:
            return Step(sha=sha, outcome=SKIP, why="the build step failed")
        return Step(sha=sha, outcome=FAIL if sha in failing else PASS)

    return probe


def _search(
    culprit: int,
    *,
    guesses: list[str] | None = None,
    skipping: Collection[str] = (),
    budget: int = 20,
    good_fails: bool = False,
    good: str = "good",
) -> tuple[TargetResult, list[str]]:
    calls: list[str] = []
    failing = set(CHAIN[culprit:]) | ({good} if good_fails else set())
    result = bisect_target(
        SUITE,
        CHAIN,
        good,
        probe=_probe(failing, calls, skipping),
        budget=Budget(budget),
        guesses=guesses or [],
    )
    return result, calls


class TestBisectTarget:
    def test_it_reproduces_first_and_stops_when_the_failure_does_not(self) -> None:
        calls: list[str] = []
        result = bisect_target(SUITE, CHAIN, "good", probe=_probe(set(), calls), budget=Budget(10))
        assert result.verdict == "not-reproduced"
        assert calls == [CHAIN[-1]]

    def test_it_cannot_say_when_the_bad_end_will_not_run(self) -> None:
        result, calls = _search(9, skipping={CHAIN[-1]})
        assert result.verdict == "inconclusive"
        assert "build step failed" in result.note
        assert calls == [CHAIN[-1]]

    def test_a_right_guess_costs_three_runs(self) -> None:
        result, calls = _search(9, guesses=[CHAIN[9]])
        assert (result.verdict, result.culprit, result.parent) == ("confirmed", CHAIN[9], CHAIN[8])
        assert calls == [CHAIN[-1], CHAIN[9], CHAIN[8]]

    def test_a_guess_at_the_bad_end_runs_only_its_parent(self) -> None:
        result, calls = _search(15, guesses=[CHAIN[15]])
        assert result.verdict == "confirmed"
        assert calls == [CHAIN[-1], CHAIN[14]]

    def test_a_wrong_guess_still_finds_it(self) -> None:
        result, calls = _search(9, guesses=[CHAIN[3], "not-in-range"])
        assert (result.verdict, result.culprit) == ("confirmed", CHAIN[9])
        assert calls[:2] == [CHAIN[-1], CHAIN[3]]

    def test_a_guess_whose_parent_also_fails_falls_through_to_the_search(self) -> None:
        result, _ = _search(5, guesses=[CHAIN[9]])
        assert (result.verdict, result.culprit, result.parent) == ("confirmed", CHAIN[5], CHAIN[4])

    @pytest.mark.parametrize("culprit", range(1, 16))
    def test_binary_search_finds_any_culprit_in_log_runs(self, culprit: int) -> None:
        result, calls = _search(culprit)
        assert (result.verdict, result.culprit, result.parent) == (
            "confirmed",
            CHAIN[culprit],
            CHAIN[culprit - 1],
        )
        assert len(calls) <= 1 + 4  # reproduce + log2(16)

    def test_the_oldest_commit_is_confirmed_against_the_last_green_one(self) -> None:
        result, calls = _search(0)
        assert (result.verdict, result.culprit, result.parent) == ("confirmed", CHAIN[0], "good")
        assert calls[-1] == "good"

    def test_failing_at_the_last_green_commit_too_predates_the_range(self) -> None:
        result, _ = _search(0, good_fails=True)
        assert result.verdict == "predates-range"
        assert result.culprit == ""

    def test_with_no_green_start_the_oldest_commit_is_only_narrowed_to(self) -> None:
        result, _ = _search(0, good="")
        assert (result.verdict, result.candidates) == ("narrowed", [CHAIN[0]])

    def test_a_skipped_midpoint_tries_its_neighbour(self) -> None:
        result, calls = _search(9, skipping={CHAIN[7]})
        assert (result.verdict, result.culprit) == ("confirmed", CHAIN[9])
        assert CHAIN[7] in calls

    def test_only_skipped_commits_left_narrows_to_the_range(self) -> None:
        result, _ = _search(9, skipping=set(CHAIN[6:9]))
        assert result.verdict == "narrowed"
        assert result.candidates == CHAIN[6:10]
        assert "could not be built or run" in result.note

    def test_a_skipped_parent_of_the_oldest_commit_narrows(self) -> None:
        result, _ = _search(0, skipping={"good"})
        assert (result.verdict, result.candidates) == ("narrowed", [CHAIN[0]])
        assert "could not be run here" in result.note

    def test_running_out_of_runs_narrows(self) -> None:
        result, calls = _search(9, budget=3)
        assert result.verdict == "narrowed"
        assert len(calls) == 3
        assert "max_runs (3) ran out" in result.note

    def test_no_runs_at_all(self) -> None:
        result, calls = _search(9, budget=0)
        assert (result.verdict, calls) == ("inconclusive", [])

    def test_an_empty_range(self) -> None:
        result = bisect_target(SUITE, [], "good", probe=_probe(set(), []), budget=Budget(3))
        assert result.verdict == "inconclusive"

    def test_the_budget_is_shared_across_targets(self) -> None:
        budget = Budget(6)
        calls: list[str] = []
        probe = _probe(set(CHAIN[9:]), calls)
        bisect_target(SUITE, CHAIN, "good", probe=probe, budget=budget)
        second = bisect_target(SUITE, CHAIN, "good", probe=probe, budget=budget)
        assert budget.used == 6
        assert second.verdict == "narrowed"


class TestCombining:
    def _result(self, verdict: str, culprit: str = "") -> TargetResult:
        return TargetResult(target=SUITE, verdict=verdict, culprit=culprit, parent="p")

    def test_overall_takes_the_best_answer_and_the_first_confirmed_culprit(self) -> None:
        results = [self._result("not-reproduced"), self._result("confirmed", "abc")]
        assert overall(results) == ("confirmed", "abc")
        assert overall([]) == ("inconclusive", "")

    def test_confirm_causes_writes_the_culprit_onto_the_jobs_cause(self) -> None:
        causes = [
            _cause([SQL_JOB], culprit="guess", confidence="medium", evidence="log line"),
            _cause([HIVE_JOB], cause="flake"),
            _cause(["other"], cause="unknown"),
        ]
        [sql, flake, other] = confirm_causes(causes, [self._result("confirmed", "abc1234567")])
        assert (sql.culprit, sql.confidence, sql.cause) == ("abc1234567", "confirmed", "commit")
        assert sql.evidence.startswith("Bisect: `build/sbt 'sql/testOnly x'` passes at p")
        assert "confirmed by a bisect" in sql.next_step
        assert flake.culprit == "" and other.culprit == ""
        # The dig's own copy is untouched.
        assert causes[0].confidence == "medium"

    def test_guesses_come_likeliest_first_without_repeats(self) -> None:
        causes = [_cause([SQL_JOB], culprit="dig"), _cause(["other"], culprit="elsewhere")]
        suspects = [{"sha": "top", "score": 3}, {"sha": "next", "score": 1}]
        assert guesses_for(SUITE, causes, "dig", suspects, ["earlier"]) == [
            "earlier",
            "dig",
            "top",
        ]

    def test_results_round_trip(self) -> None:
        result = TargetResult(
            target=SUITE,
            verdict="narrowed",
            candidates=["a", "b"],
            steps=[Step(sha="a", outcome=FAIL, exit_code=1, seconds=2.5, tail="t")],
            note="n",
        )
        [back] = results_from([result.to_dict(), "junk"])
        assert back == result
        assert results_from(None) == []


# --------------------------------------------------------------------------
# A real git history
# --------------------------------------------------------------------------

_ENV = {
    "GIT_AUTHOR_NAME": "Test Author",
    "GIT_AUTHOR_EMAIL": "author@example.com",
    "GIT_COMMITTER_NAME": "Test Author",
    "GIT_COMMITTER_EMAIL": "author@example.com",
}


def _git(repo: Path, *args: str, when: datetime | None = None) -> str:
    env = {**os.environ, **_ENV}
    if when is not None:
        env["GIT_COMMITTER_DATE"] = env["GIT_AUTHOR_DATE"] = when.isoformat()
    proc = subprocess.run(
        ["git", *args], cwd=repo, env=env, check=True, capture_output=True, text=True
    )
    return proc.stdout.strip()


def _commit(repo: Path, name: str, when: datetime) -> str:
    (repo / f"{name}.txt").write_text(name)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"[SPARK-1] {name}", when=when)
    return _git(repo, "rev-parse", "HEAD")


START = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "spark"
    (path / "sql/core/src/test/scala/org/apache/spark/sql").mkdir(parents=True)
    (path / "sql/core/pom.xml").write_text(SQL_POM)
    (path / JOIN_PATH).write_text("class JoinSuite")
    _git(path.parent, "init", "-q", "-b", "master", str(path))
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "base", when=START)
    return path


def _history(repo: Path, n: int) -> list[str]:
    return [_commit(repo, f"c{i}", START + timedelta(hours=i + 1)) for i in range(n)]


@pytest.mark.django_db
class TestCommitRange:
    def test_a_push_series_is_last_green_to_first_red(self, repo: Path) -> None:
        shas = _history(repo, 5)
        incident = BranchCIIncidentFactory(last_good_sha=shas[0], first_bad_sha=shas[4])
        good, chain, note = commit_range(repo, incident, SPARK_CFG)
        assert (good, chain, note) == (shas[0], shas[1:], "")

    def test_the_same_commit_green_before_is_nothing_to_bisect(self, repo: Path) -> None:
        [sha] = _history(repo, 1)
        incident = BranchCIIncidentFactory(last_good_sha=sha, first_bad_sha=sha)
        _, chain, note = commit_range(repo, incident, SPARK_CFG)
        assert chain == []
        assert "nothing landed" in note

    def test_a_scheduled_series_finds_the_tested_branch_head_at_the_green_run(
        self, repo: Path
    ) -> None:
        shas = _history(repo, 6)
        series = BranchCISeriesFactory(
            branch="master", target_branch="branch-3.5", event="schedule"
        )
        incident = BranchCIIncidentFactory(
            series=series,
            first_bad_sha="master-head",
            last_good_sha="master-head-before",
            last_good_at=START + timedelta(hours=2, minutes=30),
            suspects=[{"sha": s} for s in shas[3:]],
        )
        good, chain, _ = commit_range(repo, incident, SPARK_CFG)
        assert good == shas[1]
        assert chain == shas[2:]

    def test_a_scheduled_series_reads_the_range_order_not_the_score_order(self, repo: Path) -> None:
        # Stored as the dig left them: the likeliest first. The bad end is
        # still the newest commit, which the score put first.
        a, b, c = _history(repo, 3)
        series = BranchCISeriesFactory(
            branch="master", target_branch="branch-3.5", event="schedule"
        )
        incident = BranchCIIncidentFactory(
            series=series,
            first_bad_sha="master-head",
            last_good_at=START + timedelta(minutes=30),
            suspects=[
                {"sha": c, "position": 2, "score": 3},
                {"sha": a, "position": 0, "score": 0},
                {"sha": b, "position": 1, "score": 0},
            ],
        )
        good, chain, _ = commit_range(repo, incident, SPARK_CFG)
        assert chain == [a, b, c]
        assert good == _git(repo, "rev-parse", f"{a}^")

    def test_score_ordered_suspects_without_a_green_run(self, repo: Path) -> None:
        shas = _history(repo, 4)
        incident = BranchCIIncidentFactory(
            last_good_sha="",
            first_bad_sha=shas[3],
            suspects=[
                {"sha": shas[3], "position": 1, "score": 3},
                {"sha": shas[2], "position": 0, "score": 0},
            ],
        )
        good, chain, _ = commit_range(repo, incident, SPARK_CFG)
        assert (good, chain) == (shas[1], shas[2:])

    def test_no_green_run_starts_from_the_oldest_suspects_parent(self, repo: Path) -> None:
        shas = _history(repo, 4)
        incident = BranchCIIncidentFactory(
            last_good_sha="", first_bad_sha=shas[3], suspects=[{"sha": s} for s in shas[2:]]
        )
        good, chain, note = commit_range(repo, incident, SPARK_CFG)
        assert (good, chain) == (shas[1], shas[2:])
        assert "no green run" in note

    def test_a_long_range_is_cut_to_the_newest(self, repo: Path) -> None:
        shas = _history(repo, 8)
        incident = BranchCIIncidentFactory(last_good_sha=shas[0], first_bad_sha=shas[7])
        good, chain, note = commit_range(repo, incident, BranchCIBisectConfig(max_range=3))
        assert (good, chain) == (shas[4], shas[5:])
        assert "only the newest 3" in note

    def test_a_bad_commit_not_in_the_clone(self, repo: Path) -> None:
        incident = BranchCIIncidentFactory(last_good_sha="", first_bad_sha="f" * 40)
        _, chain, note = commit_range(repo, incident, SPARK_CFG)
        assert chain == []
        assert "not in the clone" in note

    def test_git_cannot_list_it_so_the_suspects_are_the_range(self, repo: Path) -> None:
        shas = _history(repo, 3)
        incident = BranchCIIncidentFactory(
            last_good_sha="0" * 40,
            first_bad_sha=shas[2],
            # Score order; the range is still oldest first.
            suspects=[
                {"sha": shas[2], "position": 1, "score": 3},
                {"sha": shas[1], "position": 0, "score": 0},
            ],
        )
        with patch.object(branch_bisect, "_have", side_effect=lambda _r, sha: sha in shas):
            _good, chain, note = commit_range(repo, incident, SPARK_CFG)
        assert chain == shas[1:]
        assert "suspects are used" in note


# --------------------------------------------------------------------------
# The whole run, in a fake container
# --------------------------------------------------------------------------


class _FakeRunner:
    """Stands in for TestRunner: "fails" JoinSuite at every commit in *failing*."""

    def __init__(self, failing: Collection[str], *, docker: bool = True) -> None:
        self.failing = set(failing)
        self.docker = docker
        self.calls: list[tuple[str, str, list[str]]] = []
        self.warmed: list[str] = []

    def _get_docker(self) -> object | None:
        return object() if self.docker else None

    def warm_build_cache(
        self, _docker: object, _image: str, _repo: Path, sha: str, _pc: Any
    ) -> None:
        self.warmed.append(sha)

    def run_command(
        self,
        _docker: object,
        image: str,
        workspace: Path,
        command: str,
        _pc: Any,
        *,
        prepare: Collection[str] = (),
    ) -> dict[str, object]:
        sha = _git(workspace, "rev-parse", "HEAD")
        self.calls.append((sha, command, list(prepare)))
        if sha in self.failing:
            return {"exit_code": 1, "stdout": SBT_LOG, "stderr": "", "timed_out": False}
        return {"exit_code": 0, "stdout": "[info] All tests passed.", "stderr": ""}


class _Client:
    def __init__(self, failures: list[dict[str, object]] | None = None) -> None:
        self.failures = (
            failures
            if failures is not None
            else [{"check": "Build", "job": SQL_JOB, "step": "Run tests", "log": SBT_LOG}]
        )
        self.closed = False

    def get_workflow_run_failures(self, owner: str, repo: str, run_id: int) -> list[Any]:
        return self.failures

    def close(self) -> None:
        self.closed = True


def _spark_config(**tests: Any) -> ProjectConfig:
    test_cfg = {"enabled": True, "container_image": "frank-test:latest", **tests}
    return ProjectConfig(
        owner="apache",
        repo="spark",
        tests=TestExecutionConfig(**test_cfg),
        branch_ci=BranchCIConfig(
            bisect=BranchCIBisectConfig(setup_command="cp $HOME/sbt-launch-*.jar build/")
        ),
    )


@pytest.fixture
def spark(db: Any) -> Project:
    return ProjectFactory(owner="apache", repo="spark")


def _incident_over(spark: Project, shas: list[str], **kwargs: Any) -> Any:
    series = BranchCISeriesFactory(project=spark)
    defaults: dict[str, Any] = {
        "series": series,
        "last_good_sha": shas[0],
        "first_bad_sha": shas[-1],
        "dig_status": "dug",
        "failing_jobs": [SQL_JOB],
        "suspects": [{"sha": s, "title": "t", "author": "a"} for s in shas[1:]],
        "root_causes": [
            _cause([SQL_JOB], culprit=shas[2], confidence="low", source="overlap").to_dict()
        ],
        "cause": "commit",
        "culprit_sha": shas[2],
        "summary": "Test failure — likely",
    }
    defaults.update(kwargs)
    return BranchCIIncidentFactory(**defaults)


class TestRunBisect:
    def test_it_confirms_the_culprit_running_only_the_failed_suite(
        self, spark: Project, repo: Path
    ) -> None:
        shas = _history(repo, 9)
        incident = _incident_over(spark, shas)
        runner = _FakeRunner(failing=shas[5:])
        out = run_bisect(
            incident,
            _spark_config(),
            client=_Client(),  # type: ignore[arg-type]
            repo_path=repo,
            trigger="auto",
            runner=runner,  # type: ignore[arg-type]
        )
        bisect = BranchCIBisect.objects.get(incident=incident)
        assert (bisect.status, bisect.verdict, bisect.culprit_sha) == ("done", "confirmed", shas[5])
        assert bisect.culprit_title == "[SPARK-1] c5"
        assert bisect.culprit_author == "Test Author"
        assert bisect.trigger == "auto"
        assert (bisect.good_sha, bisect.bad_sha, bisect.range_size) == (shas[0], shas[8], 8)
        assert bisect.runs_used == len(runner.calls) <= 5
        # Only the failed suite, after the setup step; no full build for it.
        commands = {command for _sha, command, _prep in runner.calls}
        assert commands == {f"build/sbt -Phive -Phive-thriftserver 'sql/testOnly {JOIN}'"}
        assert all(p == ["cp $HOME/sbt-launch-*.jar build/"] for _s, _c, p in runner.calls)
        # Reproduce first; the dig's wrong guess (shas[2]) second.
        assert [sha for sha, _c, _p in runner.calls][:2] == [shas[8], shas[2]]
        assert runner.warmed == []  # no build_command, no cache to warm
        [result] = results_from(bisect.targets)
        assert (result.verdict, result.parent) == ("confirmed", shas[4])
        assert "confirmed" in out and shas[5][:10] in out
        incident.refresh_from_db()
        assert incident.culprit_sha == shas[5]
        [cause] = causes_from(incident.root_causes)
        assert (cause.culprit, cause.confidence) == (shas[5], "confirmed")
        assert "confirmed" in incident.summary

    def test_with_a_build_command_each_commit_is_warmed_and_python_builds_first(
        self, spark: Project, repo: Path
    ) -> None:
        shas = _history(repo, 3)
        incident = _incident_over(spark, shas, failing_jobs=[PY_JOB], root_causes=[])
        runner = _FakeRunner(failing=shas[2:])
        run_bisect(
            incident,
            _spark_config(build_command="build/sbt package", warm_key_files=["pom.xml"]),
            client=_Client([{"check": "Build", "job": PY_JOB, "log": PY_LOG}]),  # type: ignore[arg-type]
            repo_path=repo,
            runner=runner,  # type: ignore[arg-type]
        )
        assert runner.warmed == [sha for sha, _c, _p in runner.calls]
        assert all(p[-1] == "build/sbt package" for _s, _c, p in runner.calls)

    @pytest.mark.parametrize(
        ("change", "needle"),
        [
            ("tests_off", "tests.enabled is false"),
            ("no_repo", "no clone"),
            ("no_docker", "Docker is not available"),
            ("no_failures", "could not read the first red run"),
            ("no_target", "nothing narrower than the whole build"),
            ("no_range", "nothing landed"),
        ],
    )
    def test_a_gate_is_a_skipped_row_saying_why(
        self, spark: Project, repo: Path, change: str, needle: str
    ) -> None:
        shas = _history(repo, 3)
        incident = _incident_over(spark, shas)
        config = _spark_config()
        client: _Client | None = _Client()
        repo_path: Path | None = repo
        runner = _FakeRunner(failing=shas)
        match change:
            case "tests_off":
                config = ProjectConfig(owner="apache", repo="spark")
            case "no_repo":
                repo_path = None
            case "no_docker":
                runner = _FakeRunner(failing=shas, docker=False)
            case "no_failures":
                client = None
            case "no_target":
                client = _Client([{"check": "Build", "job": "Docs", "log": "jekyll broke"}])
            case "no_range":
                incident.last_good_sha = incident.first_bad_sha = shas[2]
                incident.save()
        out = run_bisect(
            incident,
            config,
            client=client,  # type: ignore[arg-type]
            repo_path=repo_path,
            runner=runner,  # type: ignore[arg-type]
        )
        bisect = BranchCIBisect.objects.get(incident=incident)
        assert bisect.status == "skipped"
        assert needle in bisect.note
        assert needle in out
        assert runner.calls == []

    def test_an_image_that_will_not_build_fails_the_row(self, spark: Project, repo: Path) -> None:
        shas = _history(repo, 3)
        incident = _incident_over(spark, shas)
        with patch(
            "franktheunicorn.worker.test_image.resolve_image", side_effect=RuntimeError("no")
        ):
            out = run_bisect(
                incident,
                _spark_config(),
                client=_Client(),  # type: ignore[arg-type]
                repo_path=repo,
                runner=_FakeRunner(failing=shas),  # type: ignore[arg-type]
            )
        bisect = BranchCIBisect.objects.get(incident=incident)
        assert bisect.status == "failed"
        assert "could not build the test image" in out

    def test_a_crash_part_way_marks_the_row_failed(self, spark: Project, repo: Path) -> None:
        shas = _history(repo, 3)
        incident = _incident_over(spark, shas)
        with (
            patch.object(branch_bisect, "commit_range", side_effect=OSError("git died")),
            pytest.raises(OSError),
        ):
            run_bisect(
                incident,
                _spark_config(),
                client=_Client(),  # type: ignore[arg-type]
                repo_path=repo,
                runner=_FakeRunner(failing=shas),  # type: ignore[arg-type]
            )
        bisect = BranchCIBisect.objects.get(incident=incident)
        assert (bisect.status, bisect.note) == ("failed", "OSError: git died")
        assert bisect.finished_at is not None

    def test_a_failure_that_does_not_reproduce_leaves_the_incident_alone(
        self, spark: Project, repo: Path
    ) -> None:
        shas = _history(repo, 3)
        incident = _incident_over(spark, shas)
        run_bisect(
            incident,
            _spark_config(),
            client=_Client(),  # type: ignore[arg-type]
            repo_path=repo,
            runner=_FakeRunner(failing=()),  # type: ignore[arg-type]
        )
        bisect = BranchCIBisect.objects.get(incident=incident)
        assert (bisect.verdict, bisect.culprit_sha, bisect.runs_used) == ("not-reproduced", "", 1)
        incident.refresh_from_db()
        assert incident.culprit_sha == shas[2]


class TestSandboxProbe:
    def _sandbox(self, runner: Any, repo: Path, **tests: Any) -> Any:
        return branch_bisect._Sandbox(runner, object(), "img", repo, _spark_config(**tests))  # type: ignore[arg-type]

    def test_a_warm_that_fails_is_a_skip(self, repo: Path) -> None:
        [sha] = _history(repo, 1)
        runner = _FakeRunner(failing=())
        runner.warm_build_cache = lambda *a: (_ for _ in ()).throw(RuntimeError("offline"))  # type: ignore[method-assign]
        step = self._sandbox(
            runner, repo, build_command="build/sbt package", warm_key_files=["pom.xml"]
        ).probe(SUITE, sha)
        assert (step.outcome, step.why) == (SKIP, "the build cache could not be warmed: offline")

    def test_a_container_error_is_a_skip(self, repo: Path) -> None:
        [sha] = _history(repo, 1)
        runner = _FakeRunner(failing=())
        runner.run_command = lambda *a, **k: (_ for _ in ()).throw(OSError("daemon gone"))  # type: ignore[method-assign]
        step = self._sandbox(runner, repo).probe(SUITE, sha)
        assert (step.outcome, step.why) == (SKIP, "OSError: daemon gone")

    def test_a_step_keeps_the_end_of_the_output(self, repo: Path) -> None:
        [sha] = _history(repo, 1)
        step = self._sandbox(_FakeRunner(failing={sha}), repo).probe(SUITE, sha)
        assert step.outcome == FAIL
        assert step.exit_code == 1
        assert "TestsFailedException" in step.tail


# --------------------------------------------------------------------------
# The incident, the queue, the worker, the alert
# --------------------------------------------------------------------------


def _confirmed_target(culprit: str, jobs: list[str] | None = None) -> dict[str, object]:
    return TargetResult(
        target=Target(
            key="k", label="JoinSuite (sql)", kind="suite", command="c", jobs=jobs or [SQL_JOB]
        ),
        verdict="confirmed",
        culprit=culprit,
        parent="p",
    ).to_dict()


@pytest.mark.django_db
class TestIncident:
    def test_apply_writes_the_culprit_and_the_summary(self) -> None:
        incident = BranchCIIncidentFactory(
            root_causes=[_cause([SQL_JOB], culprit="guess").to_dict()],
            suspects=[{"sha": "real123456", "author": "bob"}],
        )
        assert apply_to_incident(incident, results_from([_confirmed_target("real123456")]))
        incident.refresh_from_db()
        assert incident.culprit_sha == "real123456"
        assert "confirmed real123456 by bob" in incident.summary

    def test_apply_without_a_confirmed_culprit_changes_nothing(self) -> None:
        incident = BranchCIIncidentFactory(root_causes=[_cause([SQL_JOB]).to_dict()])
        result = TargetResult(target=SUITE, verdict="narrowed")
        assert not apply_to_incident(incident, [result])
        assert not apply_to_incident(
            BranchCIIncidentFactory(), results_from([_confirmed_target("x")])
        )

    def test_a_redig_keeps_the_confirmed_culprit(self) -> None:
        incident = BranchCIIncidentFactory(dig_status="dug")
        BranchCIBisectFactory(
            incident=incident, verdict="confirmed", targets=[_confirmed_target("real")]
        )
        BranchCIBisectFactory(incident=incident, status="running", targets=[])
        [result] = confirmed_results(incident)
        assert result.culprit == "real"
        dug = [_cause([SQL_JOB], culprit="llm-guess", confidence="medium")]
        [kept] = confirm_causes(dug, [result])
        assert (kept.culprit, kept.confidence) == ("real", "confirmed")
        assert confirmed_results(BranchCIIncidentFactory()) == []

    def test_dig_incident_keeps_the_confirmed_culprit(self) -> None:
        incident = BranchCIIncidentFactory(
            failing_jobs=[SQL_JOB], last_good_sha="", first_bad_at=None
        )
        BranchCIBisectFactory(
            incident=incident, verdict="confirmed", targets=[_confirmed_target("real1234")]
        )

        class _Forge:
            def get_workflow_run_failures(self, *_a: Any) -> list[Any]:
                return [{"check": "Build", "job": SQL_JOB, "log": SBT_LOG}]

            def list_branch_commits(self, *_a: Any, **_k: Any) -> list[Any]:
                return []

        branch_ci.dig_incident(incident, ProjectConfig(owner="o", repo="r"), _Forge(), None)  # type: ignore[arg-type]
        incident.refresh_from_db()
        assert incident.culprit_sha == "real1234"
        [cause] = causes_from(incident.root_causes)
        assert cause.confidence == "confirmed"


def _candidate(project: Project, **kwargs: Any) -> Any:
    defaults: dict[str, Any] = {
        "series": BranchCISeriesFactory(project=project),
        "dig_status": "dug",
        "suspects": [{"sha": "c1"}],
        "root_causes": [_cause([SQL_JOB]).to_dict()],
    }
    defaults.update(kwargs)
    return BranchCIIncidentFactory(**defaults)


@pytest.mark.django_db
class TestQueueing:
    @pytest.fixture(autouse=True)
    def _fresh_announcements(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(branch_bisect, "_announced", set())

    def test_candidates(self, spark: Project) -> None:
        first = _candidate(spark)
        _candidate(spark, dig_status="pending")
        _candidate(spark, status="resolved")
        _candidate(spark, suspects=[])
        _candidate(spark, root_causes=[_cause([SQL_JOB], cause="flake").to_dict()])
        BranchCIBisectFactory(incident=_candidate(spark))
        assert bisect_candidates(spark) == [first]

    def test_one_bulk_bisect_at_a_time_per_project(self, spark: Project) -> None:
        first = _candidate(spark)
        _candidate(spark)
        assert queue_due_bisects(spark, _spark_config()) == 1
        cmd = WorkerCommand.objects.get(command="bisect_branch_ci")
        assert cmd.kwargs == {"incident_id": first.pk, "trigger": "auto"}
        assert cmd.priority == PRIORITY_BULK
        assert queue_due_bisects(spark, _spark_config()) == 0

    def test_without_the_test_runner_it_says_so_once(
        self, spark: Project, caplog: pytest.LogCaptureFixture
    ) -> None:
        _candidate(spark)
        caplog.set_level("INFO", logger="franktheunicorn.review.branch_bisect")
        config = ProjectConfig(owner="apache", repo="spark")
        assert queue_due_bisects(spark, config) == 0
        assert queue_due_bisects(spark, config) == 0
        assert caplog.text.count("tests.enabled is false") == 1
        assert not WorkerCommand.objects.exists()

    def test_disabled_or_nothing_to_do(self, spark: Project) -> None:
        _candidate(spark)
        off = _spark_config()
        off.branch_ci.bisect.enabled = False
        assert queue_due_bisects(spark, off) == 0
        assert queue_due_bisects(ProjectFactory(), _spark_config()) == 0

    def test_the_queue_refuses_a_second_bisect_of_one_incident(self, spark: Project) -> None:
        incident = _candidate(spark)
        assert queue_branch_ci_bisect(incident.pk)
        assert not queue_branch_ci_bisect(incident.pk, priority=PRIORITY_BULK)
        cmd = WorkerCommand.objects.get()
        assert (cmd.priority, cmd.kwargs["trigger"]) == (PRIORITY_INTERACTIVE, "operator")

    def test_the_sweep_queues_after_the_digs(self, spark: Project) -> None:
        pc = _spark_config()
        with (
            patch.object(branch_ci, "_client_for", return_value=_Client()),
            patch.object(
                branch_ci, "sweep_project", return_value=branch_ci.SweepResult(project="x")
            ),
            patch.object(branch_bisect, "queue_due_bisects") as queued,
        ):
            branch_ci.sweep([pc], OperatorConfig(), force=True)
        queued.assert_called_once()

    def test_a_queueing_error_does_not_fail_the_sweep(self, spark: Project) -> None:
        with patch.object(branch_bisect, "queue_due_bisects", side_effect=RuntimeError("x")):
            branch_ci._queue_bisects(spark, _spark_config())


@pytest.mark.django_db
class TestWorkerCommand:
    def test_it_runs_the_bisect_then_the_alerts(self, spark: Project) -> None:
        from franktheunicorn.worker import commands

        incident = _candidate(spark)
        cmd = WorkerCommand.objects.create(
            command="bisect_branch_ci", kwargs={"incident_id": incident.pk, "trigger": "auto"}
        )
        with (
            patch.object(commands, "_ensure_fresh_repo", return_value=Path("/repo")),
            patch.object(branch_bisect, "bisect_incident", return_value="bisect: confirmed") as run,
            patch("franktheunicorn.alerts.service.run_branch_ci_alerts", return_value=1),
        ):
            commands._bisect_branch_ci(cmd, OperatorConfig())
        assert cmd.log == "bisect: confirmed\nemailed 1 alert(s)"
        assert run.call_args.kwargs == {"repo_path": Path("/repo"), "trigger": "auto"}

    def test_it_needs_an_incident(self) -> None:
        from franktheunicorn.worker import commands

        with pytest.raises(ValueError, match="incident_id"):
            commands._bisect_branch_ci(
                WorkerCommand(command="bisect_branch_ci", kwargs={}), OperatorConfig()
            )

    def test_bisect_incident_closes_its_client(self, spark: Project) -> None:
        incident = _candidate(spark)
        client = _Client()
        with (
            patch.object(branch_ci, "_client_for", return_value=client),
            patch.object(branch_bisect, "run_bisect", return_value="done") as run,
        ):
            assert (
                branch_bisect.bisect_incident(incident, OperatorConfig(), repo_path=None) == "done"
            )
        assert client.closed
        assert run.call_args.kwargs["trigger"] == "operator"


@pytest.mark.django_db
class TestBisectAlert:
    def _operator(self) -> OperatorConfig:
        return OperatorConfig.model_validate({"alerts": {"enabled": True}})

    def _setup(self, spark: Project, **bisect: Any) -> Any:
        incident = _candidate(spark, alerted=True)
        defaults: dict[str, Any] = {
            "incident": incident,
            "verdict": "confirmed",
            "culprit_sha": "abc1234567890",
            "culprit_title": "[SPARK-9] Rework joins",
            "culprit_author": "bob",
            "range_size": 8,
            "runs_used": 3,
            "targets": [
                {
                    **_confirmed_target("abc1234567890"),
                    "steps": [{"sha": "abc1234567890", "outcome": "fail"}],
                }
            ],
        }
        defaults.update(bisect)
        return BranchCIBisectFactory(**defaults)

    def test_a_confirmed_culprit_is_alerted_once(self, spark: Project) -> None:
        from franktheunicorn.alerts.service import sweep_branch_ci_alerts

        self._setup(spark)
        [alert] = sweep_branch_ci_alerts([_spark_config()], self._operator())
        assert alert.alert_type == "branch-ci-bisected"
        assert "bisect confirmed abc1234567" in alert.title
        assert '"[SPARK-9] Rework joins"' in alert.title and "by bob" in alert.title
        assert alert.url.endswith("/commit/abc1234567890")
        assert "3 run(s) over 8 commit(s)" in alert.reasons[0]
        assert any("steps: abc1234567 fail" in r for r in alert.reasons)
        assert sweep_branch_ci_alerts([_spark_config()], self._operator()) == []

    @pytest.mark.parametrize(
        ("verdict", "needle"),
        [
            ("narrowed", "narrowed"),
            ("not-reproduced", "did not reproduce"),
            ("predates-range", "before its range"),
        ],
    )
    def test_other_answers_are_alerted_too(self, spark: Project, verdict: str, needle: str) -> None:
        from franktheunicorn.alerts.service import sweep_branch_ci_alerts

        target = {
            **_confirmed_target(""),
            "verdict": verdict,
            "candidates": [f"c{i}" for i in range(10)],
        }
        self._setup(spark, verdict=verdict, culprit_sha="", targets=[target])
        [alert] = sweep_branch_ci_alerts([_spark_config()], self._operator())
        assert needle in alert.title
        assert not alert.url.endswith("/commit/")
        if verdict == "narrowed":
            assert any("(+2 more)" in r for r in alert.reasons)

    def _bisect_alerts(self, config: ProjectConfig) -> list[Alert]:
        from franktheunicorn.alerts.service import sweep_branch_ci_alerts

        sweep_branch_ci_alerts([config], self._operator())
        return list(Alert.objects.filter(alert_type="branch-ci-bisected"))

    def test_no_alert_without_an_answer(self, spark: Project) -> None:
        self._setup(spark, verdict="inconclusive")
        assert self._bisect_alerts(_spark_config()) == []

    def test_no_alert_with_notify_off(self, spark: Project) -> None:
        self._setup(spark)
        quiet = _spark_config()
        quiet.branch_ci.bisect.notify = False
        assert self._bisect_alerts(quiet) == []

    def test_no_alert_before_the_breakage_was_alerted(self, spark: Project) -> None:
        self._setup(spark, incident=_candidate(spark, alerted=False))
        waiting = _spark_config()
        waiting.branch_ci.min_failed_runs = 2  # the breakage alert is held back
        assert self._bisect_alerts(waiting) == []
        # Once the breakage alerts, the bisect's answer follows it.
        assert len(self._bisect_alerts(_spark_config())) == 1
