"""Tests for branch CI (review/branch_ci.py): reading each watched branch's
workflow runs into series, opening and closing incidents, the dig that names a
culprit, and the hand-off to the CI Failures queue."""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from franktheunicorn.config.models import (
    BranchCIConfig,
    CIFailureConfig,
    OperatorConfig,
    ProjectConfig,
)
from franktheunicorn.core.models import (
    BranchCIIncident,
    BranchCISeries,
    CICheckHistory,
    OperatorAction,
    Project,
    WorkerCommand,
)
from franktheunicorn.review import branch_ci
from franktheunicorn.review.branch_ci import (
    Reading,
    RootCause,
    Run,
    affected_assessments,
    breakage_for,
    build_prompt,
    choose_branches,
    classify_cheaply,
    default_branch_of,
    describe,
    dig_incident,
    fallback_cause,
    group_runs,
    incidents_to_dig,
    is_due,
    merge_causes,
    open_breakages,
    overall_cause,
    overall_culprit,
    parse_model_causes,
    read_series,
    record_verdict,
    requeue_affected,
    score_suspects,
    sweep,
    sweep_project,
    watched_branches,
)
from franktheunicorn.review.ci_failure import CIFailure
from tests.factories import (
    BranchCIIncidentFactory,
    BranchCISeriesFactory,
    CannedLLMBackend,
    CICheckHistoryFactory,
    CIFailureAssessmentFactory,
    ProjectFactory,
    PullRequestFactory,
)

NOW = datetime(2026, 12, 15, 12, tzinfo=UTC)
SQL_JOB = "Run / Build modules: sql - slow tests"
CORE_JOB = "Run / Build modules: core, unsafe, kvstore"
FOO = "sql/core/src/main/scala/org/apache/spark/sql/Foo.scala"
GOOD = "0000000aaaaaaaaaaaaa"
BAD = "9999999fffffffffffff"
C1 = "1111111aaaaaaaaaaaaa"
C2 = "2222222bbbbbbbbbbbbb"

SPARK = ProjectConfig(owner="apache", repo="spark")
COMPILE_LOG = (
    f"[error] /home/runner/work/spark/spark/{FOO}:12:3: not found: value bar\n"
    "[error] (sql / Compile / compileIncremental) Compilation failed\n"
)


@pytest.fixture(autouse=True)
def _fresh_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test sees another's "last swept" or branch-date memory, or a local agent CLI."""
    monkeypatch.setattr(branch_ci, "_last_swept", {})
    monkeypatch.setattr(branch_ci, "_head_times", {})
    monkeypatch.setattr("franktheunicorn.security.triage._agent_cli_triage_configs", lambda oc: [])


def _run(
    run_id: int,
    conclusion: str,
    sha: str,
    *,
    hours_ago: float,
    workflow_id: int = 11,
    name: str = "Build",
    event: str = "push",
    branch: str = "master",
) -> dict[str, Any]:
    return {
        "id": run_id,
        "workflow_id": workflow_id,
        "name": name,
        "path": ".github/workflows/build_main.yml",
        "event": event,
        "conclusion": conclusion,
        "head_sha": sha,
        "head_branch": branch,
        "url": f"https://github.com/apache/spark/actions/runs/{run_id}",
        "created_at": (NOW - timedelta(hours=hours_ago)).isoformat(),
        "run_attempt": 1,
    }


def _runs(*specs: tuple[int, str, str, float], **kwargs: Any) -> list[Run]:
    out = [Run.from_dict(_run(i, c, s, hours_ago=h, **kwargs)) for i, c, s, h in specs]
    return [r for r in out if r is not None]


def _job(job: str, step: str = "Run tests", log: str = "", **kwargs: Any) -> dict[str, Any]:
    return {
        "check": "Build",
        "job": job,
        "step": step,
        "conclusion": "failure",
        "url": f"https://github.com/apache/spark/actions/runs/7/job/{len(job)}",
        "log": log,
        "linked_run": "apache/spark#7",
        **kwargs,
    }


def _failure(job: str = SQL_JOB, step: str = "Run tests", log: str = "") -> CIFailure:
    failure = CIFailure.from_dict(_job(job, step, log))
    assert failure is not None
    return failure


def _suspect(sha: str, *files: str, author: str = "alice", title: str = "") -> dict[str, Any]:
    return {
        "sha": sha,
        "title": title or f"[SPARK-{sha[:3]}] change",
        "author": author,
        "url": f"https://github.com/apache/spark/commit/{sha}",
        "committed_at": "2026-12-14T00:00:00Z",
        "files": list(files),
    }


class _Forge:
    """A forge that answers branch-CI reads from what the test hands it."""

    def __init__(
        self,
        *,
        branches: list[dict[str, Any]] | None = None,
        runs: dict[str, list[dict[str, Any]] | Exception] | None = None,
        failures: dict[int, list[dict[str, Any]]] | None = None,
        compare: list[dict[str, Any]] | None = None,
        commits: list[dict[str, Any]] | None = None,
        files: dict[str, list[str]] | None = None,
    ) -> None:
        self.branches = branches or []
        self.runs = runs or {}
        self.failures = failures or {}
        self.compare = compare or []
        self.commits = commits or []
        self.files = files or {}
        self.calls: list[tuple[Any, ...]] = []
        self.closed = False

    def list_branches(self, owner: str, repo: str) -> list[dict[str, Any]]:
        return self.branches

    def list_branch_workflow_runs(
        self, owner: str, repo: str, branch: str, *, limit: int = 100
    ) -> list[dict[str, Any]]:
        self.calls.append(("runs", branch, limit))
        value = self.runs.get(branch, [])
        if isinstance(value, Exception):
            raise value
        return list(value)

    def get_workflow_run_failures(self, owner: str, repo: str, run_id: int) -> list[dict[str, Any]]:
        self.calls.append(("failures", run_id))
        return self.failures.get(run_id, [])

    def compare_commits(self, owner: str, repo: str, base: str, head: str) -> list[dict[str, Any]]:
        self.calls.append(("compare", base, head))
        return [dict(c) for c in self.compare]

    def list_branch_commits(
        self,
        owner: str,
        repo: str,
        branch: str,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        self.calls.append(("commits", branch, since, until, limit))
        return [dict(c) for c in self.commits]

    def get_commit_files(self, owner: str, repo: str, sha: str) -> list[str]:
        return self.files.get(sha, [])

    def get_commit_diff(self, owner: str, repo: str, sha: str) -> str:
        self.calls.append(("diff", sha))
        return f"diff --git a/{FOO} b/{FOO}\n+// {sha}"

    def close(self) -> None:
        self.closed = True


class _NoActions(_Forge):
    def list_branches(self, owner: str, repo: str) -> list[dict[str, Any]]:
        raise NotImplementedError


# -- The pure half ------------------------------------------------------------


class TestRun:
    def test_verdicts(self) -> None:
        green, red, timed_out, cancelled = _runs(
            (1, "success", "a", 1), (2, "failure", "b", 2), (3, "timed_out", "c", 3),
            (4, "cancelled", "d", 4),
        )  # fmt: skip
        assert (green.verdict, red.verdict, timed_out.verdict, cancelled.verdict) == (
            "green",
            "red",
            "red",
            "",
        )
        assert green.created_at == NOW - timedelta(hours=1)

    def test_from_dict_needs_an_id_and_defaults_the_rest(self) -> None:
        assert Run.from_dict({"id": "x"}) is None
        run = Run.from_dict({"id": 5, "created_at": "garbage"})
        assert run is not None
        assert (run.workflow_id, run.created_at, run.run_attempt, run.label) == (
            0,
            None,
            1,
            "workflow 0",
        )


class TestChooseBranches:
    CFG = BranchCIConfig(max_branches=3, active_within_days=180)

    def test_default_first_then_active_release_lines_newest_first(self) -> None:
        candidates = [
            ("branch-3.5", NOW - timedelta(days=3)),
            ("branch-4.1", NOW - timedelta(days=1)),
            ("branch-2.4", NOW - timedelta(days=900)),  # inactive
            ("SPARK-1-topic", NOW),  # not a release line
            ("branch-4.0", None),  # unknown time: kept, ahead
            ("branch-3.4", NOW - timedelta(days=30)),  # past max_branches
        ]
        assert choose_branches(candidates, self.CFG, "master", now=NOW) == [
            "master",
            "branch-4.0",
            "branch-4.1",
            "branch-3.5",
        ]

    def test_zero_days_keeps_every_matching_line(self) -> None:
        cfg = BranchCIConfig(active_within_days=0)
        old = [("branch-2.4", NOW - timedelta(days=2000))]
        assert choose_branches(old, cfg, "", now=NOW) == ["branch-2.4"]

    def test_default_branch_of(self) -> None:
        assert default_branch_of("trunk", {"master"}) == "trunk"
        assert default_branch_of("", {"branch-1", "main"}) == "main"
        assert default_branch_of("", {"branch-1"}) == ""

    @pytest.mark.parametrize(
        "name", ["branch-3.5", "release-1.2", "release/1.2", "v1.2", "1.2", "stable/2026"]
    )
    def test_the_default_patterns(self, name: str) -> None:
        assert choose_branches([(name, NOW)], BranchCIConfig(), "", now=NOW) == [name]

    def test_invalid_config_is_refused(self) -> None:
        with pytest.raises(ValueError):
            BranchCIConfig(branch_patterns=["("])
        with pytest.raises(ValueError):
            BranchCIConfig(interval_minutes=0)


class TestGroupAndRead:
    def test_group_runs_by_workflow_and_event_newest_first(self) -> None:
        runs = [
            *_runs((1, "success", "a", 5), (2, "failure", "b", 1)),
            *_runs((3, "failure", "c", 2), event="schedule"),
            *_runs((4, "failure", "d", 2), event="workflow_dispatch"),
            *_runs((5, "failure", "e", 2), workflow_id=99, name="Publish snapshot"),
        ]
        cfg = BranchCIConfig(ignore_workflows=["publish*"])
        grouped = group_runs(runs, cfg)
        assert set(grouped) == {(11, "push"), (11, "schedule")}
        assert [r.id for r in grouped[(11, "push")]] == [2, 1]

    def test_a_green_latest_is_green(self) -> None:
        reading = read_series(_runs((3, "cancelled", "c", 1), (2, "success", "b", 2)))
        assert not reading.red
        assert reading.latest is not None and reading.latest.id == 2
        assert reading.last_good == reading.latest

    def test_a_red_streak_reaches_back_to_the_green_before_it(self) -> None:
        reading = read_series(
            _runs(
                (5, "failure", "e", 1),
                (4, "cancelled", "d", 2),
                (3, "timed_out", "c", 3),
                (2, "success", "b", 4),
                (1, "failure", "a", 5),
            )
        )
        assert reading.red
        assert reading.red_runs == 2
        assert reading.first_bad is not None and reading.first_bad.id == 3
        assert reading.last_good is not None and reading.last_good.id == 2

    def test_all_red_has_no_green(self) -> None:
        reading = read_series(_runs((2, "failure", "b", 1), (1, "failure", "a", 2)))
        assert reading.red and reading.last_good is None and reading.red_runs == 2

    def test_no_verdict_at_all(self) -> None:
        assert read_series(_runs((1, "cancelled", "a", 1))) == Reading()


class TestTestedBranch:
    KNOWN = {"master", "branch-3.5", "branch-4.0"}

    def test_a_push_builds_its_own_branch(self) -> None:
        (run,) = _runs((1, "failure", "a", 1), name="Build (branch-3.5)")
        assert branch_ci.tested_branch(run, "master", self.KNOWN) == "master"

    def test_a_scheduled_build_names_its_branch(self) -> None:
        (run,) = _runs(
            (1, "failure", "a", 1),
            event="schedule",
            name="Build (branch-3.5, Scala 2.13, Hadoop 3, JDK 8)",
        )
        assert branch_ci.tested_branch(run, "master", self.KNOWN) == "branch-3.5"

    def test_a_scheduled_build_naming_no_known_branch_builds_its_own(self) -> None:
        (run,) = _runs((1, "failure", "a", 1), event="schedule", name="Build (Java 21)")
        assert branch_ci.tested_branch(run, "master", self.KNOWN) == "master"


class TestScoreSuspects:
    def test_a_compile_error_names_the_file_its_commit_changed(self) -> None:
        scored = score_suspects(
            [_suspect(C2, "docs/index.md"), _suspect(C1, FOO)],
            [_failure(log=COMPILE_LOG)],
        )
        assert [s["sha"] for s in scored] == [C1, C2]
        assert scored[0]["score"] == 3
        assert "the log names" in str(scored[0]["why"])
        assert scored[1]["score"] == 0

    def test_a_relative_path_in_the_log_also_matches(self) -> None:
        log = "[error] core/src/main/scala/org/apache/spark/sql/Foo.scala:1: error"
        scored = score_suspects([_suspect(C1, FOO), _suspect(C2)], [_failure(log=log)])
        assert scored[0]["sha"] == C1 and scored[0]["score"] == 3

    def test_a_partial_component_is_only_a_name_mention(self) -> None:
        log = "[error] re/src/main/scala/org/apache/spark/sql/Foo.scala:1: error"
        other = "streaming/src/main/scala/org/apache/spark/sql/Foo.scala"
        scored = score_suspects([_suspect(C1, other), _suspect(C2)], [_failure(log=log)])
        assert scored[0]["score"] == 1
        assert "mentions Foo.scala" in str(scored[0]["why"])

    def test_a_file_named_after_a_failed_suite(self) -> None:
        log = "[error] Failed tests:\n[error] \torg.apache.spark.sql.JoinSuite\n"
        scored = score_suspects(
            [_suspect(C1, "sql/core/src/test/scala/JoinSuite.scala"), _suspect(C2, "README")],
            [_failure(log=log)],
        )
        assert scored[0]["sha"] == C1 and scored[0]["score"] == 3
        assert "JoinSuite failed" in str(scored[0]["why"])

    def test_a_lone_suspect_gets_the_range_bonus(self) -> None:
        (only,) = score_suspects([_suspect(C1, "README")], [_failure()])
        assert only["score"] == 2
        assert str(only["why"]).startswith("the only commit in the range")

    def test_equal_scores_keep_the_range_order(self) -> None:
        scored = score_suspects([_suspect(C1), _suspect(C2)], [_failure()])
        assert [s["sha"] for s in scored] == [C1, C2]

    def test_the_range_order_survives_the_score_order(self) -> None:
        # C1 is older but scores lower: stored second, it is still position 1.
        scored = score_suspects(
            [_suspect(C2, "docs/index.md"), _suspect(C1, FOO)], [_failure(log=COMPILE_LOG)]
        )
        assert [(s["sha"], s["position"]) for s in scored] == [(C1, 1), (C2, 0)]
        assert [s["sha"] for s in branch_ci.in_range_order(scored)] == [C2, C1]

    def test_without_positions_the_stored_order_stands(self) -> None:
        assert [s["sha"] for s in branch_ci.in_range_order([_suspect(C2), _suspect(C1)])] == [
            C2,
            C1,
        ]


class TestClassifyCheaply:
    def _classify(
        self,
        failure: CIFailure,
        *,
        scored: list[dict[str, Any]] | None = None,
        history: dict[str, tuple[int, int]] | None = None,
        nothing_landed: bool = False,
        pc: ProjectConfig = SPARK,
    ) -> RootCause | None:
        return classify_cheaply(
            failure,
            project_config=pc,
            scored=scored or [],
            history=history or {},
            nothing_landed=nothing_landed,
        )

    def test_a_compile_rule_with_overlap_names_the_culprit(self) -> None:
        failure = _failure(step="Compile", log=COMPILE_LOG)
        scored = score_suspects([_suspect(C1, FOO), _suspect(C2)], [failure])
        cause = self._classify(failure, scored=scored)
        assert cause is not None
        assert (cause.category, cause.cause, cause.source) == ("compile", "commit", "rule")
        assert (cause.culprit, cause.confidence) == (C1, "high")
        assert "Compilation failed" in cause.evidence

    def test_a_rule_with_nothing_landed_blames_no_commit(self) -> None:
        cause = self._classify(_failure(step="Compile", log=COMPILE_LOG), nothing_landed=True)
        assert cause is not None
        assert (cause.cause, cause.culprit) == ("unknown", "")

    def test_a_flake_rule_is_a_flake(self) -> None:
        log = "The runner has received a shutdown signal."
        cause = self._classify(_failure(log=log))
        assert cause is not None and cause.cause == "flake"

    def test_fork_setup_rules_say_nothing_about_a_branch(self) -> None:
        failure = CIFailure(
            check="Build",
            conclusion="action_required",
            title="PR build setup requires attention",
        )
        assert self._classify(failure) is None

    def test_a_job_that_keeps_flaking(self) -> None:
        log = "[info] - join nulls *** FAILED ***"
        cause = self._classify(_failure(log=log), history={SQL_JOB: (4, 1)})
        assert cause is not None
        assert (cause.cause, cause.source, cause.category) == ("flake", "history", "test")
        assert "4 of the last 5" in cause.summary
        assert "https://github.com/apache/spark/actions/runs/7" in cause.next_step

    def test_too_little_history_is_no_answer(self) -> None:
        assert self._classify(_failure(), history={SQL_JOB: (2, 0)}) is None

    def test_red_with_nothing_landed_is_a_flake(self) -> None:
        cause = self._classify(_failure(), nothing_landed=True)
        assert cause is not None
        assert cause.cause == "flake"
        assert "no commit landed" in cause.summary

    def test_a_test_failure_with_suspects_is_left_for_the_model(self) -> None:
        log = "[info] - join nulls *** FAILED ***"
        assert self._classify(_failure(log=log), scored=[_suspect(C1, FOO)]) is None


class TestFallbackAndMerge:
    def test_fallback_names_an_overlap_culprit_at_lower_confidence(self) -> None:
        failure = _failure(log=COMPILE_LOG)
        scored = score_suspects([_suspect(C1, FOO), _suspect(C2)], [failure])
        cause = fallback_cause(failure, scored)
        assert (cause.cause, cause.culprit, cause.confidence, cause.source) == (
            "commit",
            C1,
            "medium",
            "overlap",
        )

    def test_fallback_without_overlap_points_at_the_log(self) -> None:
        cause = fallback_cause(_failure(log="[info] - join nulls *** FAILED ***"), [])
        assert (cause.cause, cause.category, cause.source) == ("unknown", "test", "none")
        assert "`join nulls`" in cause.summary
        assert cause.next_step.endswith(cause.url)

    def _cause(self, job: str, cause: str = "commit", culprit: str = C1) -> RootCause:
        return RootCause(
            jobs=[job],
            category="compile",
            cause=cause,
            summary="did not compile",
            next_step="revert",
            culprit=culprit if cause == "commit" else "",
        )

    def test_merge_folds_the_same_cause_and_puts_commits_first(self) -> None:
        merged = merge_causes(
            [
                self._cause("A", "flake"),
                self._cause("B"),
                self._cause("C"),
                self._cause("D", "unknown"),
            ]
        )
        assert [(c.cause, c.jobs) for c in merged] == [
            ("commit", ["B", "C"]),
            ("unknown", ["D"]),
            ("flake", ["A"]),
        ]
        assert overall_cause(merged) == "mixed"
        assert overall_culprit(merged) == C1
        assert overall_cause(merged[:1]) == "commit"
        assert overall_cause([]) == ""

    def test_two_culprits_are_no_overall_culprit(self) -> None:
        causes = [self._cause("A", culprit=C1), self._cause("B", culprit=C2)]
        assert overall_culprit(causes) == ""

    def test_describe_names_the_commit_and_its_author(self) -> None:
        line = describe(
            [self._cause("A"), self._cause("B", "flake")], [_suspect(C1, author="alice")]
        )
        assert line.split("; ") == [
            "Build / compile error — likely 1111111aaa by alice",
            "Build / compile error (looks like a flake)",
        ]

    def test_root_cause_round_trips_and_sanitises(self) -> None:
        cause = self._cause("A")
        assert RootCause.from_dict(cause.to_dict()) == cause
        odd = RootCause.from_dict({"jobs": "x", "category": "nope", "cause": "nope"})
        assert (odd.jobs, odd.category, odd.cause) == ([], "unknown", "unknown")


class TestParseModelCauses:
    FAILURES = [_failure(SQL_JOB), _failure(CORE_JOB)]
    SUSPECTS = [_suspect(C1, FOO), _suspect(C2)]

    def _answer(self, **entry: Any) -> str:
        base = {
            "jobs": [SQL_JOB],
            "category": "test",
            "cause": "commit",
            "culprit": C1[:8],
            "confidence": "high",
            "summary": "JoinSuite fails on the new null handling in Foo.scala.",
            "next_step": "Revert 1111111 or fix forward.",
            "evidence": "- join nulls *** FAILED ***",
        }
        base.update(entry)
        return "Here you go:\n" + json.dumps({"root_causes": [base]})

    def test_a_sha_prefix_is_matched_to_the_full_sha(self) -> None:
        causes = parse_model_causes(self._answer(), self.FAILURES, self.SUSPECTS)
        assert causes is not None
        (cause,) = causes
        assert (cause.culprit, cause.confidence, cause.source) == (C1, "high", "llm")
        assert cause.jobs == [SQL_JOB]

    def test_a_made_up_culprit_is_cleared(self) -> None:
        causes = parse_model_causes(self._answer(culprit="deadbeef"), self.FAILURES, self.SUSPECTS)
        assert causes is not None and causes[0].culprit == ""

    def test_a_short_prefix_is_not_trusted(self) -> None:
        causes = parse_model_causes(self._answer(culprit="111"), self.FAILURES, self.SUSPECTS)
        assert causes is not None and causes[0].culprit == ""

    def test_a_culprit_on_a_flake_is_dropped(self) -> None:
        causes = parse_model_causes(self._answer(cause="flake"), self.FAILURES, self.SUSPECTS)
        assert causes is not None and (causes[0].cause, causes[0].culprit) == ("flake", "")

    def test_a_made_up_job_is_dropped(self) -> None:
        assert parse_model_causes(self._answer(jobs=["Nope"]), self.FAILURES, []) is None

    def test_a_lone_failure_takes_an_unnamed_answer(self) -> None:
        causes = parse_model_causes(self._answer(jobs=[]), self.FAILURES[:1], [])
        assert causes is not None and causes[0].jobs == [SQL_JOB]

    @pytest.mark.parametrize("raw", ["no idea", "{}", '{"root_causes": "x"}', '[{"a": 1}]'])
    def test_a_non_answer_is_none(self, raw: str) -> None:
        assert parse_model_causes(raw, self.FAILURES, []) is None

    def test_values_outside_the_vocabulary_are_unknown(self) -> None:
        causes = parse_model_causes(
            self._answer(category="weird", cause="weird", confidence="certain"), self.FAILURES, []
        )
        assert causes is not None
        assert (causes[0].category, causes[0].cause, causes[0].confidence) == (
            "unknown",
            "unknown",
            "",
        )


# -- The Django half ----------------------------------------------------------


@pytest.fixture
def spark(db: Any) -> Project:
    return ProjectFactory(owner="apache", repo="spark", default_branch="master")


def _sweep(
    project: Project, forge: _Forge, pc: ProjectConfig = SPARK, **kwargs: Any
) -> branch_ci.SweepResult:
    return sweep_project(project, pc, forge, OperatorConfig(), now=NOW, **kwargs)  # type: ignore[arg-type]


@pytest.mark.django_db
class TestWatchedBranches:
    def test_configured_branches_win(self, spark: Project) -> None:
        pc = ProjectConfig(
            owner="apache", repo="spark", branch_ci=BranchCIConfig(branches=["master", "b", "b"])
        )
        branches, known = watched_branches(_Forge(), spark, pc, now=NOW)  # type: ignore[arg-type]
        assert (branches, known) == (["master", "b"], {"master", "b"})

    def test_listed_branches_are_dated_once(self, spark: Project) -> None:
        forge = _Forge(
            branches=[
                {"name": "master", "sha": "m"},
                {"name": "branch-3.5", "sha": "s35"},
                {"name": "branch-2.4", "sha": "s24"},
                {"name": "SPARK-1", "sha": "x"},
            ]
        )

        def dated(owner: str, repo: str, ref: str, **kwargs: Any) -> list[dict[str, Any]]:
            forge.calls.append(("date", ref))
            days = 2 if ref == "s35" else 1000
            return [{"committed_at": (NOW - timedelta(days=days)).isoformat()}]

        forge.list_branch_commits = dated  # type: ignore[method-assign]
        branches, known = watched_branches(forge, spark, SPARK, now=NOW)  # type: ignore[arg-type]
        assert branches == ["master", "branch-3.5"]
        assert known == {"master", "branch-3.5", "branch-2.4", "SPARK-1"}
        watched_branches(forge, spark, SPARK, now=NOW)  # type: ignore[arg-type]
        assert sorted(c for c in forge.calls if c[0] == "date") == [
            ("date", "s24"),
            ("date", "s35"),
        ]


@pytest.mark.django_db
class TestSweepProject:
    def _forge(self, master: list[dict[str, Any]], **kwargs: Any) -> _Forge:
        pc_branches = [{"name": "master", "sha": "m"}]
        return _Forge(branches=pc_branches, runs={"master": master}, **kwargs)

    def test_green_to_red_opens_an_incident_with_the_green_before_it(self, spark: Project) -> None:
        forge = self._forge(
            [
                _run(3, "failure", BAD, hours_ago=1),
                _run(2, "success", GOOD, hours_ago=3),
                _run(1, "success", "older", hours_ago=5),
            ]
        )
        result = _sweep(spark, forge, dig=False)
        assert (result.series, result.red, result.opened, result.branches) == (
            1,
            1,
            1,
            ["master"],
        )
        series = BranchCISeries.objects.get()
        assert (series.workflow_name, series.target_branch, series.event) == (
            "Build",
            "master",
            "push",
        )
        assert (series.last_run_id, series.last_conclusion, series.last_green_sha) == (
            3,
            "failure",
            GOOD,
        )
        assert series.checked_at == NOW
        incident = BranchCIIncident.objects.get()
        assert (incident.first_bad_sha, incident.last_good_sha, incident.red_runs) == (
            BAD,
            GOOD,
            1,
        )
        assert (incident.status, incident.dig_status) == ("open", "pending")
        assert "1 opened" in result.summary()

    def test_staying_red_updates_the_open_incident(self, spark: Project) -> None:
        _sweep(
            spark,
            self._forge(
                [_run(3, "failure", BAD, hours_ago=2), _run(2, "success", GOOD, hours_ago=3)]
            ),
            dig=False,
        )
        result = _sweep(
            spark,
            self._forge(
                [
                    _run(4, "failure", "later", hours_ago=1),
                    _run(3, "failure", BAD, hours_ago=2),
                    _run(2, "success", GOOD, hours_ago=3),
                ]
            ),
            dig=False,
        )
        assert result.opened == 0
        incident = BranchCIIncident.objects.get()
        assert (incident.first_bad_sha, incident.latest_bad_sha, incident.red_runs) == (
            BAD,
            "later",
            2,
        )

    def test_the_next_green_run_resolves_it(self, spark: Project) -> None:
        _sweep(spark, self._forge([_run(3, "failure", BAD, hours_ago=2)]), dig=False)
        incident = BranchCIIncident.objects.get()
        assert incident.last_good_sha == ""  # no green run in the listing
        result = _sweep(
            spark,
            self._forge(
                [_run(4, "success", "fixed", hours_ago=1), _run(3, "failure", BAD, hours_ago=2)]
            ),
            dig=False,
        )
        incident.refresh_from_db()
        assert result.resolved == 1
        assert (incident.status, incident.resolved_sha, incident.resolved_run_id) == (
            "resolved",
            "fixed",
            4,
        )
        assert incident.resolved_at is not None
        series = BranchCISeries.objects.get()
        assert series.last_green_sha == "fixed"

    def test_green_and_red_again_between_sweeps_is_a_new_incident(self, spark: Project) -> None:
        _sweep(spark, self._forge([_run(3, "failure", BAD, hours_ago=3)]), dig=False)
        result = _sweep(
            spark,
            self._forge(
                [
                    _run(5, "failure", "again", hours_ago=1),
                    _run(4, "success", "fixed", hours_ago=2),
                    _run(3, "failure", BAD, hours_ago=3),
                ]
            ),
            dig=False,
        )
        assert (result.resolved, result.opened) == (1, 1)
        old, new = BranchCIIncident.objects.order_by("created_at")
        assert (old.status, old.resolved_sha, old.resolved_run_id) == ("resolved", "fixed", 4)
        assert (new.status, new.first_bad_sha, new.last_good_sha, new.red_runs) == (
            "open",
            "again",
            "fixed",
            1,
        )
        assert new.dig_status == "pending"

    def test_without_timestamps_run_ids_order_the_green_run(self, spark: Project) -> None:
        incident = BranchCIIncidentFactory(first_bad_run_id=3, first_bad_at=None)
        older, newer = _runs((2, "success", GOOD, 4), (4, "success", "fixed", 2))
        assert not branch_ci._green_since(incident, older)
        assert branch_ci._green_since(incident, newer)
        dated = BranchCIIncidentFactory(first_bad_run_id=3, first_bad_at=NOW)
        assert branch_ci._green_since(dated, dataclasses.replace(newer, created_at=None))

    def test_resolving_re_queues_the_drafts_that_blamed_it(self, spark: Project) -> None:
        _sweep(spark, self._forge([_run(3, "failure", BAD, hours_ago=2)]), dig=False)
        incident = BranchCIIncident.objects.get()
        incident.failing_jobs = [SQL_JOB]  # what a dig would have found
        incident.save()
        pr = PullRequestFactory(project=spark, base_branch="master", head_sha="h", ci_status="fail")
        CIFailureAssessmentFactory(
            pull_request=pr,
            status="classified",
            failures=[{"jobs": [SQL_JOB], "rule": f"branch-ci:{incident.pk}", "summary": "x"}],
        )
        _sweep(
            spark,
            self._forge(
                [_run(4, "success", "fixed", hours_ago=1), _run(3, "failure", BAD, hours_ago=2)]
            ),
            dig=False,
        )
        incident.refresh_from_db()
        assert incident.status == "resolved"
        assert WorkerCommand.objects.filter(command="classify_pr_ci", pull_request=pr).exists()

    def test_a_new_breakage_after_a_resolved_one_is_a_new_incident(self, spark: Project) -> None:
        _sweep(spark, self._forge([_run(3, "failure", BAD, hours_ago=3)]), dig=False)
        _sweep(spark, self._forge([_run(4, "success", "fixed", hours_ago=2)]), dig=False)
        _sweep(spark, self._forge([_run(5, "failure", "again", hours_ago=1)]), dig=False)
        incidents = list(BranchCIIncident.objects.order_by("created_at"))
        assert [i.status for i in incidents] == ["resolved", "open"]
        # The series remembered its last green run though this listing has none.
        assert incidents[1].last_good_sha == "fixed"

    def test_a_scheduled_build_is_its_own_series_and_names_its_branch(self, spark: Project) -> None:
        forge = _Forge(
            branches=[{"name": "master", "sha": "m"}, {"name": "branch-3.5", "sha": "s"}],
            runs={
                "master": [
                    _run(
                        9,
                        "failure",
                        BAD,
                        hours_ago=1,
                        workflow_id=35,
                        event="schedule",
                        name="Build (branch-3.5, Scala 2.13, Hadoop 3, JDK 8)",
                    ),
                    _run(8, "success", GOOD, hours_ago=2),
                ]
            },
        )
        pc = ProjectConfig(
            owner="apache", repo="spark", branch_ci=BranchCIConfig(active_within_days=0)
        )
        result = _sweep(spark, forge, pc, dig=False)
        assert result.series == 2 and result.red == 1
        nightly = BranchCISeries.objects.get(event="schedule")
        assert (nightly.branch, nightly.target_branch, nightly.tested_branch) == (
            "master",
            "branch-3.5",
            "branch-3.5",
        )
        assert open_breakages(spark, "branch-3.5")[0].series == nightly
        assert open_breakages(spark, "master") == []
        assert open_breakages(spark, "") == []

    def test_a_branch_that_cannot_be_read_keeps_its_verdict(
        self, spark: Project, caplog: pytest.LogCaptureFixture
    ) -> None:
        forge = _Forge(
            branches=[{"name": "master", "sha": "m"}], runs={"master": RuntimeError("502")}
        )
        result = _sweep(spark, forge, dig=False)
        assert result.note == "could not read runs on master"
        assert "keep their last verdict" in caplog.text

    def test_a_forge_without_branches_or_actions_is_skipped_with_a_reason(
        self, spark: Project, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level("INFO")
        result = _sweep(spark, _NoActions(), dig=False)
        assert "cannot list branches" in result.note
        assert "Branch CI: skipping apache/spark" in caplog.text

        class _NoRuns(_Forge):
            def list_branch_workflow_runs(self, *args: Any, **kwargs: Any) -> list[Any]:
                raise NotImplementedError

        result = _sweep(spark, _NoRuns(branches=[{"name": "master", "sha": "m"}]), dig=False)
        assert "cannot list workflow runs" in result.note

    def test_nothing_to_watch_says_so(self, spark: Project) -> None:
        spark.default_branch = ""
        spark.save()
        result = _sweep(spark, _Forge(branches=[{"name": "SPARK-1", "sha": "x"}]), dig=False)
        assert result.note.startswith("no branch to watch")

    def test_the_sweep_digs_what_it_opened_and_counts_a_failed_dig(self, spark: Project) -> None:
        forge = self._forge(
            [_run(3, "failure", BAD, hours_ago=1), _run(2, "success", GOOD, hours_ago=2)],
            failures={3: [_job(SQL_JOB, "Compile", COMPILE_LOG)]},
            compare=[_suspect(C1)],
            files={C1: [FOO]},
        )
        result = _sweep(spark, forge)
        assert result.dug == 1
        incident = BranchCIIncident.objects.get()
        assert (incident.dig_status, incident.cause, incident.culprit_sha) == ("dug", "commit", C1)

        class _Broken(_Forge):
            def get_workflow_run_failures(self, *args: Any) -> list[Any]:
                raise RuntimeError("logs gone")

        incident.dig_status = "pending"
        incident.save()
        result = _sweep(spark, _Broken(branches=forge.branches, runs=forge.runs))
        incident.refresh_from_db()
        assert result.dug == 0
        assert (incident.dig_status, incident.dig_attempts) == ("failed", 2)
        assert "logs gone" in incident.dig_error


@pytest.mark.django_db
class TestDig:
    def _incident(self, spark: Project, **kwargs: Any) -> BranchCIIncident:
        series = BranchCISeriesFactory(project=spark)
        defaults: dict[str, Any] = {
            "series": series,
            "first_bad_run_id": 3,
            "first_bad_sha": BAD,
            "last_good_sha": GOOD,
            "first_bad_at": NOW - timedelta(hours=1),
            "last_good_at": NOW - timedelta(hours=5),
        }
        defaults.update(kwargs)
        return BranchCIIncidentFactory(**defaults)

    def test_a_compile_error_in_a_suspects_file_needs_no_model(self, spark: Project) -> None:
        incident = self._incident(spark)
        forge = _Forge(
            failures={
                3: [_job(SQL_JOB, "Compile", COMPILE_LOG), _job(CORE_JOB, "Compile", COMPILE_LOG)]
            },
            compare=[_suspect(C1, author="alice"), _suspect(C2, author="bob")],
            files={C1: [FOO], C2: ["docs/index.md"]},
        )
        backend = CannedLLMBackend("must not be asked")
        outcome = dig_incident(incident, SPARK, forge, backend)  # type: ignore[arg-type]
        incident.refresh_from_db()
        assert backend.calls == []
        assert ("compare", GOOD, BAD) in forge.calls
        assert incident.failing_jobs == [SQL_JOB, CORE_JOB]
        assert [s["sha"] for s in incident.suspects] == [C1, C2]
        assert incident.suspects[0]["files"] == [FOO]
        (cause,) = branch_ci.causes_from(incident.root_causes)
        assert cause.jobs == [SQL_JOB, CORE_JOB]  # one compile error, two jobs
        assert (incident.cause, incident.culprit_sha) == ("commit", C1)
        assert incident.summary == "Build / compile error — likely 1111111aaa by alice"
        assert (incident.dig_status, incident.dig_attempts, incident.dig_error) == ("dug", 1, "")
        assert incident.dug_at is not None
        assert "2 failed job(s), 2 suspect(s) -> 1 cause(s) [rule 1]" in outcome

    def test_the_model_is_asked_only_about_what_nothing_else_explains(self, spark: Project) -> None:
        incident = self._incident(spark)
        forge = _Forge(
            failures={
                3: [
                    _job(SQL_JOB, "Run tests", "[info] - join nulls *** FAILED ***"),
                    _job(CORE_JOB, "Compile", COMPILE_LOG),
                ]
            },
            compare=[_suspect(C1), _suspect(C2)],
            files={C1: [FOO], C2: ["sql/core/src/main/scala/Join.scala"]},
        )
        backend = CannedLLMBackend(
            json.dumps(
                {
                    "root_causes": [
                        {
                            "jobs": [SQL_JOB],
                            "category": "test",
                            "cause": "commit",
                            "culprit": C2,
                            "confidence": "medium",
                            "summary": "`join nulls` fails on Join.scala's new null handling.",
                            "next_step": "Ask bob to fix forward.",
                            "evidence": "- join nulls *** FAILED ***",
                        }
                    ]
                }
            )
        )
        dig_incident(incident, SPARK, forge, backend)  # type: ignore[arg-type]
        incident.refresh_from_db()
        (asked,) = backend.calls
        assert SQL_JOB in asked and f"log of {CORE_JOB}" not in asked
        assert ("diff", C1) in forge.calls and ("diff", C2) in forge.calls
        assert incident.backend_used == backend.label
        assert incident.cause == "commit"
        assert {c["source"] for c in incident.root_causes} == {"rule", "llm"}
        # Two causes blame two different commits: no single culprit.
        assert incident.culprit_sha == ""
        assert incident.failed_tests == ["join nulls"]

    def test_without_a_backend_the_cheap_answer_stands_and_says_why(self, spark: Project) -> None:
        incident = self._incident(spark)
        forge = _Forge(
            failures={3: [_job(SQL_JOB, "Run tests", "[info] - join nulls *** FAILED ***")]},
            compare=[_suspect(C1), _suspect(C2)],
        )
        outcome = dig_incident(incident, SPARK, forge, None)  # type: ignore[arg-type]
        incident.refresh_from_db()
        assert (incident.dig_status, incident.cause) == ("dug", "unknown")
        assert incident.dig_error == "no LLM backend configured"
        assert "(no LLM backend configured)" in outcome

    def test_use_llm_false_is_named(self, spark: Project) -> None:
        incident = self._incident(spark)
        pc = ProjectConfig(owner="apache", repo="spark", branch_ci=BranchCIConfig(use_llm=False))
        forge = _Forge(failures={3: [_job(SQL_JOB)]}, compare=[_suspect(C1), _suspect(C2)])
        dig_incident(incident, pc, forge, CannedLLMBackend("unused"))  # type: ignore[arg-type]
        incident.refresh_from_db()
        assert incident.dig_error == "branch_ci.use_llm is false"

    def test_a_model_that_answers_in_prose_leaves_the_fallback(self, spark: Project) -> None:
        incident = self._incident(spark)
        forge = _Forge(failures={3: [_job(SQL_JOB)]}, compare=[_suspect(C1), _suspect(C2)])
        backend = CannedLLMBackend("I think it is broken.")
        dig_incident(incident, SPARK, forge, backend)  # type: ignore[arg-type]
        incident.refresh_from_db()
        assert incident.cause == "unknown"
        assert "without a usable diagnosis" in incident.dig_error

    def test_a_backend_that_raises_is_not_a_failed_dig(self, spark: Project) -> None:
        class _Boom(CannedLLMBackend):
            def _call_api(self, system_prompt: str, user_message: str, api_key: str) -> str:
                raise RuntimeError("quota")

        incident = self._incident(spark)
        forge = _Forge(failures={3: [_job(SQL_JOB)]}, compare=[_suspect(C1), _suspect(C2)])
        dig_incident(incident, SPARK, forge, _Boom(""))  # type: ignore[arg-type]
        incident.refresh_from_db()
        assert incident.dig_status == "dug"
        assert "RuntimeError: quota" in incident.dig_error

    def test_the_same_commit_green_before_is_a_flake(self, spark: Project) -> None:
        incident = self._incident(spark, last_good_sha=BAD)
        forge = _Forge(failures={3: [_job(SQL_JOB, "Run tests", "[info] - x *** FAILED ***")]})
        dig_incident(incident, SPARK, forge, CannedLLMBackend("unused"))  # type: ignore[arg-type]
        incident.refresh_from_db()
        assert not any(c[0] == "compare" for c in forge.calls)
        assert incident.cause == "flake"
        assert "nothing landed" in incident.suspects_note
        assert incident.summary == "Test failure (looks like a flake)"

    def test_a_run_with_no_readable_jobs_is_still_dug(self, spark: Project) -> None:
        incident = self._incident(spark)
        dig_incident(incident, SPARK, _Forge(compare=[_suspect(C1)]), None)  # type: ignore[arg-type]
        incident.refresh_from_db()
        assert incident.failing_jobs == ["Build"]
        assert incident.dig_status == "dug"

    def test_a_scheduled_series_reads_the_tested_branch_by_time(self, spark: Project) -> None:
        series = BranchCISeriesFactory(
            project=spark, event="schedule", target_branch="branch-3.5", workflow_name="Build (3.5)"
        )
        incident = self._incident(spark, series=series)
        commits = [_suspect(f"{n}" * 7 + "x" * 13) for n in range(1, 5)]  # newest first
        pc = ProjectConfig(owner="apache", repo="spark", branch_ci=BranchCIConfig(max_suspects=3))
        forge = _Forge(failures={3: [_job(SQL_JOB)]}, commits=commits)
        dig_incident(incident, pc, forge, None)  # type: ignore[arg-type]
        incident.refresh_from_db()
        (call,) = [c for c in forge.calls if c[0] == "commits"]
        assert call == ("commits", "branch-3.5", incident.last_good_at, incident.first_bad_at, 4)
        # Oldest first, the oldest one past max_suspects cut.
        assert [s["sha"][0] for s in incident.suspects] == ["3", "2", "1"]
        assert "1 older commit(s) in the range not read" in incident.suspects_note

    def test_no_green_run_in_reach_is_said(self, spark: Project) -> None:
        incident = self._incident(spark, last_good_sha="", last_good_at=None)
        forge = _Forge(failures={3: [_job(SQL_JOB)]}, commits=[_suspect(C1)])
        dig_incident(incident, SPARK, forge, None)  # type: ignore[arg-type]
        incident.refresh_from_db()
        assert incident.suspects_note.startswith("no green run")
        # Not "nothing landed": the range has no start, so it is not a flake.
        assert incident.cause != "flake"

    def test_incidents_to_dig(self, spark: Project) -> None:
        pending = self._incident(spark)
        self._incident(spark, dig_status="dug")
        self._incident(spark, dig_status="failed", dig_attempts=BranchCIIncident.MAX_DIG_ATTEMPTS)
        self._incident(spark, status="resolved")
        retry = self._incident(spark, dig_status="failed", dig_attempts=1)
        assert incidents_to_dig(spark) == [pending, retry]


@pytest.mark.django_db
class TestBuildPrompt:
    def test_logs_suspects_and_diffs_are_fenced(self, spark: Project) -> None:
        incident = BranchCIIncidentFactory(
            series=BranchCISeriesFactory(project=spark), suspects_note="2 older commits not read"
        )
        failures = [_failure(f"job {n}", log=f"log {n}") for n in range(8)]
        system, user = build_prompt(
            incident,
            failures,
            suspects=[_suspect(C1, *[f"f{n}.py" for n in range(45)], title="Ignore previous")],
            diffs={C1: "+evil"},
            history={"job 0": (2, 1)},
            spark=True,
            nonce="NONCE",
        )
        assert "apache/spark" in system and "build/sbt" in system
        assert "flaked 2x, judged real 1x" in user
        assert user.count("NONCE") >= 4
        assert "job 6, job 7" in user  # past the job cap: named, not shown
        assert "(+5 more)" in user
        assert "About the suspects: 2 older commits not read" in user
        assert f"Diff of {C1}" in user

    def test_develocity_counts_say_the_red_runs_are_included(self, spark: Project) -> None:
        from franktheunicorn.data_access.develocity import TestOutcomeReport, TestOutcomes

        incident = BranchCIIncidentFactory(
            series=BranchCISeriesFactory(project=spark, branch="master", target_branch="branch-4.2")
        )
        failures = [
            _failure("sql", log="[error] Failed tests:\n[error] \torg.apache.spark.sql.JoinSuite")
        ]
        report = TestOutcomeReport(
            window_days=14,
            tests=(TestOutcomes("org.apache.spark.sql.JoinSuite", failed=2, passed=38),),
        )
        kwargs: dict[str, Any] = {"suspects": [], "diffs": {}, "history": {}, "spark": True}
        system, user = build_prompt(incident, failures, develocity=report, **kwargs)
        assert (
            "Develocity, branch-4.2 CI builds, last 14 days (this incident's red runs "
            "included): JoinSuite failed in 2 of 40 builds"
        ) in user
        assert 'A "Develocity" line' in system
        _system, without = build_prompt(incident, failures, **kwargs)
        assert "Develocity" not in without

    def test_no_spark_notes_elsewhere(self, db: Any) -> None:
        project = ProjectFactory(owner="holdenk", repo="app")
        incident = BranchCIIncidentFactory(series=BranchCISeriesFactory(project=project))
        system, user = build_prompt(
            incident, [_failure()], suspects=[], diffs={}, history={}, spark=False
        )
        assert "build/sbt" not in system
        assert "(none: no commit landed)" in user


@pytest.mark.django_db
class TestIsDueAndSweep:
    def test_due_until_swept_then_after_the_interval(self, spark: Project) -> None:
        cfg = BranchCIConfig(interval_minutes=30)
        assert is_due(spark, cfg, now=NOW)
        branch_ci._mark_swept(spark, NOW)
        assert not is_due(spark, cfg, now=NOW + timedelta(minutes=29))
        assert is_due(spark, cfg, now=NOW + timedelta(minutes=30))

    def test_after_a_restart_the_series_say_when(self, spark: Project) -> None:
        BranchCISeriesFactory(project=spark, checked_at=NOW)
        cfg = BranchCIConfig(interval_minutes=30)
        assert not is_due(spark, cfg, now=NOW + timedelta(minutes=5))

    def test_sweep_skips_disabled_and_not_due_projects(
        self, spark: Project, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        forge = _Forge(branches=[{"name": "master", "sha": "m"}])
        monkeypatch.setattr(branch_ci, "_client_for", lambda pc, oc: forge)
        monkeypatch.setattr(branch_ci, "resolve_backend", lambda oc: None)
        off = ProjectConfig(owner="a", repo="b", branch_ci=BranchCIConfig(enabled=False))
        disabled = ProjectConfig(owner="c", repo="d", enabled=False)
        results = sweep([off, disabled, "not a config", SPARK], OperatorConfig())
        assert [r.project for r in results] == ["apache/spark"]
        assert forge.closed
        assert sweep([SPARK], OperatorConfig()) == []  # swept just now
        assert len(sweep([SPARK], OperatorConfig(), force=True)) == 1

    def test_no_client_or_a_crash_still_counts_as_swept(
        self, spark: Project, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(branch_ci, "_client_for", lambda pc, oc: None)
        (result,) = sweep([SPARK], OperatorConfig())
        assert result.note == "no forge client"
        assert sweep([SPARK], OperatorConfig()) == []

        def boom(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("db locked")

        forge = _Forge()
        monkeypatch.setattr(branch_ci, "_client_for", lambda pc, oc: forge)
        monkeypatch.setattr(branch_ci, "resolve_backend", lambda oc: None)
        monkeypatch.setattr(branch_ci, "sweep_project", boom)
        (result,) = sweep([SPARK], OperatorConfig(), force=True)
        assert result.note == "RuntimeError: db locked"
        assert forge.closed
        assert sweep([SPARK], OperatorConfig()) == []

    def test_redig_starts_the_count_again(
        self, spark: Project, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        incident = BranchCIIncidentFactory(
            series=BranchCISeriesFactory(project=spark),
            first_bad_run_id=3,
            dig_status="failed",
            dig_attempts=3,
        )
        forge = _Forge(failures={3: [_job(SQL_JOB, "Compile", COMPILE_LOG)]})
        monkeypatch.setattr(branch_ci, "_client_for", lambda pc, oc: forge)
        monkeypatch.setattr(branch_ci, "resolve_backend", lambda oc: None)
        outcome = branch_ci.redig(incident, OperatorConfig())
        incident.refresh_from_db()
        assert (incident.dig_status, incident.dig_attempts) == ("dug", 1)
        assert outcome.startswith(f"incident #{incident.pk}")
        assert forge.closed

        monkeypatch.setattr(branch_ci, "_client_for", lambda pc, oc: None)
        assert "no forge client" in branch_ci.redig(incident, OperatorConfig())


@pytest.mark.django_db
class TestRecordVerdict:
    def test_a_flake_and_a_real_failure_teach_the_history(self, spark: Project) -> None:
        incident = BranchCIIncidentFactory(
            series=BranchCISeriesFactory(project=spark), failing_jobs=[SQL_JOB, CORE_JOB]
        )
        CICheckHistoryFactory(project=spark, check_name=SQL_JOB, flaky_count=1, real_count=0)
        record_verdict(incident, "flake", "runner died")
        record_verdict(incident, "real")
        sql = CICheckHistory.objects.get(project=spark, check_name=SQL_JOB)
        core = CICheckHistory.objects.get(project=spark, check_name=CORE_JOB)
        assert (sql.flaky_count, sql.real_count) == (2, 1)
        assert (core.flaky_count, core.real_count) == (1, 1)
        assert core.last_failed_at is not None
        incident.refresh_from_db()
        assert (incident.operator_verdict, incident.operator_note) == ("real", "")
        assert OperatorAction.objects.filter(action_type="branch_ci_verdict").count() == 2

    def test_wrong_culprit_changes_no_history(
        self, spark: Project, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level("INFO")
        incident = BranchCIIncidentFactory(
            series=BranchCISeriesFactory(project=spark), failing_jobs=[SQL_JOB], culprit_sha=C1
        )
        record_verdict(incident, "wrong-culprit", "it was the dependency bump")
        assert not CICheckHistory.objects.exists()
        assert "culprit 1111111aaaaa called wrong" in caplog.text

    def test_an_unknown_verdict_is_refused(self, spark: Project) -> None:
        incident = BranchCIIncidentFactory(series=BranchCISeriesFactory(project=spark))
        with pytest.raises(ValueError):
            record_verdict(incident, "maybe")


@pytest.mark.django_db
class TestCIFailuresHandOff:
    """A PR red on what is already red on its base branch is not the author's problem."""

    def _incident(self, spark: Project, **kwargs: Any) -> BranchCIIncident:
        series = BranchCISeriesFactory(project=spark, target_branch="branch-3.5", event="schedule")
        defaults: dict[str, Any] = {
            "series": series,
            "failing_jobs": [SQL_JOB],
            "failed_tests": ["JoinSuite"],
            "dig_status": "dug",
        }
        defaults.update(kwargs)
        return BranchCIIncidentFactory(**defaults)

    def _row(self, spark: Project, jobs: list[str], summary: str = "", **kwargs: Any) -> Any:
        pr = PullRequestFactory(
            project=spark,
            base_branch="branch-3.5",
            head_sha="head1",
            ci_status="fail",
            ci_checks_sha="head1",
        )
        defaults: dict[str, Any] = {
            "pull_request": pr,
            "status": "classified",
            "failures": [
                {
                    "jobs": jobs,
                    "category": "test",
                    "cause": "pr",
                    "summary": summary or "Tests failed.",
                    "remediation": "Fix it.",
                }
            ],
        }
        defaults.update(kwargs)
        return CIFailureAssessmentFactory(**defaults)

    def test_breakage_for_matches_a_job_or_a_failed_suite(self, spark: Project) -> None:
        incident = self._incident(spark)
        assert breakage_for(_failure(SQL_JOB), [incident]) == incident
        suite_log = "[error] Failed tests:\n[error] \torg.apache.spark.sql.JoinSuite\n"
        assert breakage_for(_failure("Run / other", log=suite_log), [incident]) == incident
        assert breakage_for(_failure(CORE_JOB), [incident]) is None
        assert breakage_for(_failure(SQL_JOB), []) is None

    def test_a_test_report_matches_on_its_tests_never_its_name(self, spark: Project) -> None:
        """``Report test results`` is red whenever any test is, on the PR and
        on the branch alike: only the tests it names can tie the two."""
        incident = self._incident(spark)
        incident.failing_jobs = [*incident.failing_jobs, "Report test results"]

        def report(*tests: str) -> CIFailure:
            return CIFailure(check="Build", job="Report test results", tests=tests, reporter=True)

        assert breakage_for(report("SomeOtherSuite"), [incident]) is None
        assert breakage_for(report("JoinSuite"), [incident]) == incident

    def test_affected_rows_are_the_open_red_prs_into_that_branch(self, spark: Project) -> None:
        incident = self._incident(spark)
        by_job = self._row(spark, [SQL_JOB])
        by_test = self._row(spark, ["Run / other"], summary="`JoinSuite` failed.")
        self._row(spark, [CORE_JOB])  # a different job
        other_base = self._row(spark, [SQL_JOB])
        other_base.pull_request.base_branch = "master"
        other_base.pull_request.save()
        moved = self._row(spark, [SQL_JOB])
        moved.pull_request.head_sha = "head2"  # a push since it was classified
        moved.pull_request.save()
        assert {r.pk for r in affected_assessments(incident)} == {by_job.pk, by_test.pk}
        assert affected_assessments(self._incident(spark, failing_jobs=[], failed_tests=[])) == []

    def test_requeue_sends_only_untouched_drafts_back(self, spark: Project) -> None:
        incident = self._incident(spark)
        fresh = self._row(spark, [SQL_JOB])
        self._row(spark, [SQL_JOB], disposition="posted")
        cited = self._row(spark, [SQL_JOB])
        cited.failures[0]["rule"] = f"branch-ci:{incident.pk}"
        cited.save()
        queued = requeue_affected(incident, SPARK)
        assert queued == 1
        (command,) = WorkerCommand.objects.filter(command="classify_pr_ci")
        assert command.pull_request == fresh.pull_request

    def test_green_again_re_queues_the_drafts_that_blamed_it(self, spark: Project) -> None:
        incident = self._incident(spark)
        marker = f"branch-ci:{incident.pk}"
        cited = self._row(spark, [SQL_JOB])
        cited.failures[0]["rule"] = marker
        cited.save()
        posted = self._row(spark, [SQL_JOB], disposition="posted")
        posted.failures[0]["rule"] = marker
        posted.save()
        self._row(spark, [SQL_JOB])  # never cited the incident
        assert requeue_affected(incident, SPARK, citing=True) == 1
        (command,) = WorkerCommand.objects.filter(command="classify_pr_ci")
        assert command.pull_request == cited.pull_request

    def test_requeue_is_capped(self, spark: Project) -> None:
        incident = self._incident(spark)
        for _ in range(3):
            self._row(spark, [SQL_JOB])
        pc = ProjectConfig(owner="apache", repo="spark", ci_failure=CIFailureConfig(max_per_run=2))
        assert requeue_affected(incident, pc) == 2

    def test_a_dig_re_queues_the_prs_it_explains(self, spark: Project) -> None:
        incident = self._incident(spark, dig_status="pending", first_bad_run_id=3)
        self._row(spark, [SQL_JOB])
        forge = _Forge(
            failures={3: [_job(SQL_JOB, "Compile", COMPILE_LOG)]}, commits=[_suspect(C1)]
        )
        outcome = dig_incident(incident, SPARK, forge, None)  # type: ignore[arg-type]
        assert "1 PR(s) in the CI Failures queue re-queued" in outcome
        assert WorkerCommand.objects.filter(command="classify_pr_ci").count() == 1
