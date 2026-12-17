"""Tests for CI-failure analysis (scoring/ci_analysis.py) and the signals it
feeds into merge_readiness.flake_confidence / classify_ci."""

from __future__ import annotations

from typing import Any

import pytest

from franktheunicorn.scoring.ci_analysis import (
    _clip_output,
    analyze_pr_ci,
    base_failing_checks,
    excerpt_log,
)
from franktheunicorn.scoring.merge_readiness import (
    CI_FLAKY,
    CI_RED,
    CICheck,
    classify_ci,
    current_ci_analysis,
    flake_confidence,
)
from tests.factories import ProjectFactory, PullRequestFactory


def _fail(name: str) -> dict[str, str]:
    return {"name": name, "status": "completed", "conclusion": "failure"}


def _pass(name: str) -> dict[str, str]:
    return {"name": name, "status": "completed", "conclusion": "success"}


class _FakeClient:
    def __init__(
        self, base_checks: list[dict[str, str]], outputs: dict[str, str] | None = None
    ) -> None:
        self._base_checks = base_checks
        self._outputs = outputs or {}
        self.raise_checks = False

    def get_commit_checks(self, owner: str, repo: str, sha: str) -> list[dict[str, str]]:
        if self.raise_checks:
            raise RuntimeError("boom")
        return self._base_checks

    def get_commit_check_outputs(self, owner: str, repo: str, sha: str) -> dict[str, str]:
        return self._outputs


# -- flake_confidence: the two new signals ---------------------------------


class TestFlakeConfidenceSignals:
    def test_base_failing_is_strong_flake_prior(self) -> None:
        conf, why = flake_confidence(CICheck(name="pyspark"), base_failing={"pyspark"})
        assert conf >= 0.85
        assert "base branch" in why

    def test_base_failing_blends_with_history(self) -> None:
        # Operator has repeatedly said this is real; it should pull the
        # base-failing prior down rather than be ignored.
        conf, _ = flake_confidence(
            CICheck(name="pyspark"),
            base_failing={"pyspark"},
            history={"pyspark": (0, 8)},
        )
        assert conf < 0.85

    def test_llm_real_pr_verdict_overrides_to_low(self) -> None:
        conf, why = flake_confidence(
            CICheck(name="pyspark"),
            base_failing={"pyspark"},  # even with base-failing, the LLM wins
            analysis={"pyspark": {"verdict": "real-pr", "reason": "touches changed code"}},
        )
        assert conf < 0.1
        assert "touches changed code" in why

    def test_llm_flake_verdict_overrides_to_high(self) -> None:
        conf, _ = flake_confidence(
            CICheck(name="x"),
            analysis={"x": {"verdict": "flake", "reason": "network blip"}},
        )
        assert conf >= 0.9


class TestClassifyCIWithSignals:
    def test_base_failing_makes_a_lone_failure_flaky(self) -> None:
        # One check fails, and it is also failing on base → flaky, not red.
        a = classify_ci([_pass("a"), _fail("flaky-check")], base_failing={"flaky-check"})
        assert a.status == CI_FLAKY

    def test_real_pr_verdict_keeps_it_red(self) -> None:
        a = classify_ci(
            [_fail("build")],
            analysis={"build": {"verdict": "real-pr", "reason": "compile error in changed file"}},
        )
        assert a.status == CI_RED


# -- base_failing_checks ----------------------------------------------------


class TestBaseFailingChecks:
    def test_returns_failing_names(self) -> None:
        client = _FakeClient([_fail("pyspark"), _pass("lint")])
        assert base_failing_checks(client, "apache", "spark", "abc") == {"pyspark"}

    def test_empty_base_sha(self) -> None:
        client = _FakeClient([_fail("pyspark")])
        assert base_failing_checks(client, "apache", "spark", "") == set()

    def test_fetch_failure_is_empty(self) -> None:
        client = _FakeClient([_fail("pyspark")])
        client.raise_checks = True
        assert base_failing_checks(client, "apache", "spark", "abc") == set()


# -- job-log excerpting ------------------------------------------------------


class TestExcerptLog:
    def test_the_cleanup_after_the_failed_step_is_not_the_excerpt(self) -> None:
        """A PySpark job's tail is container removal and ``git config``; the old
        excerpt quoted exactly that and nothing else."""
        log = "\n".join(
            [
                "Had test failures in pyspark.ml.tests.test_tuning with python3.12; see logs.",
                "##[error]Process completed with exit code 1.",
                *[f"Stop and remove container: {i}" for i in range(200)],
            ]
        )
        out = excerpt_log(log)
        assert "Had test failures in pyspark.ml.tests.test_tuning" in out
        assert "Stop and remove container" not in out

    def test_jvm_chatter_and_passing_cases_are_dropped(self) -> None:
        log = "\n".join(
            [
                "11:21:15.392 WARN org.apache.spark.Foo: will throw runtime exception",
                "\x1b[0m[\x1b[0m\x1b[0minfo\x1b[0m] \x1b[0m\x1b[0m\x1b[32m- passes (66 milliseconds)\x1b[0m",
                "[info] - breaks *** FAILED *** (3 milliseconds)",
            ]
        )
        assert excerpt_log(log) == "[info] - breaks *** FAILED *** (3 milliseconds)"

    def test_what_names_the_failure_outranks_a_wall_of_error_looking_lines(self) -> None:
        lines = [
            "[info] - join nulls *** FAILED ***",
            "  3 did not equal 2 (JoinSuite.scala:42)",
            *[f"java.lang.IllegalStateException: expected by the test {i}" for i in range(400)],
            *[f"filler {i}" for i in range(40)],
        ]
        out = excerpt_log("\n".join(lines))
        assert len(out) <= 8_000
        assert out.startswith("[info] - join nulls *** FAILED ***\n  3 did not equal 2")
        assert "\n[...]\n" in out  # says where lines were skipped
        assert out.endswith("filler 39")

    def test_a_suite_list_survives_whole(self) -> None:
        suites = [f"[error] \torg.apache.spark.sql.Suite{i}" for i in range(10)]
        lines = [
            *[f"java.lang.RuntimeException: noise {i}" for i in range(300)],
            "[error] Failed tests:",
            *suites,
            *[f"tail {i}" for i in range(60)],
        ]
        out = excerpt_log("\n".join(lines))
        assert "[error] Failed tests:\n" + "\n".join(suites) in out

    def test_keeps_error_context_and_tail_drops_the_rest(self) -> None:
        lines = [f"noise {i}" for i in range(500)]
        lines[100] = "Traceback (most recent call last):"
        out = excerpt_log("\n".join(lines))
        assert "Traceback" in out
        assert "noise 97" in out and "noise 104" in out  # context either side
        assert "noise 50\n" not in out  # far from any error
        assert out.endswith("noise 499")  # the tail survives

    def test_strips_actions_timestamps(self) -> None:
        out = excerpt_log("2026-11-01T12:34:56.1234567Z error: boom")
        assert out == "error: boom"

    def test_capped_from_the_front(self) -> None:
        out = excerpt_log("\n".join(f"error {i}" for i in range(5000)))
        assert len(out) <= 8_000
        assert out.endswith("error 4999")


class TestClipOutput:
    def test_short_text_unchanged(self) -> None:
        assert _clip_output("title\nsummary") == "title\nsummary"

    def test_long_text_keeps_head_and_end(self) -> None:
        text = "HEAD" + "x" * 50_000 + "THE-FAILURE"
        out = _clip_output(text)
        assert len(out) < 10_100
        assert out.startswith("HEAD")
        assert out.endswith("THE-FAILURE")


# -- analyze_pr_ci (Layer 1 + Layer 2) --------------------------------------


@pytest.mark.django_db
class TestAnalyzePrCI:
    def _pr(self, checks: list[dict[str, str]], head: str = "head1") -> Any:
        project = ProjectFactory(owner="apache", repo="spark")
        return PullRequestFactory(
            project=project,
            head_sha=head,
            base_sha="base1",
            ci_checks=checks,
            ci_checks_sha=head,
        )

    def test_no_failing_checks_clears_analysis(self) -> None:
        pr = self._pr([_pass("a")])
        out = analyze_pr_ci(pr, _FakeClient([]))
        assert out == {}
        assert pr.ci_analysis == {}

    def test_base_comparison_marks_pre_existing(self) -> None:
        pr = self._pr([_fail("pyspark"), _fail("sql")])
        client = _FakeClient([_fail("pyspark")])  # only pyspark fails on base
        out = analyze_pr_ci(pr, client)
        assert out["sha"] == "head1"
        assert out["base_failing"] == ["pyspark"]
        assert out["verdicts"]["pyspark"]["verdict"] == "real-pre-existing"
        assert out["verdicts"]["pyspark"]["source"] == "base"
        # "sql" is not failing on base and the LLM layer is off → no verdict.
        assert "sql" not in out["verdicts"]

    def test_current_ci_analysis_round_trips(self) -> None:
        pr = self._pr([_fail("pyspark")])
        analyze_pr_ci(pr, _FakeClient([_fail("pyspark")]))
        base, verdicts = current_ci_analysis(pr)
        assert base == {"pyspark"}
        assert verdicts["pyspark"]["verdict"] == "real-pre-existing"

    def test_current_ci_analysis_sha_guard(self) -> None:
        pr = self._pr([_fail("pyspark")])
        analyze_pr_ci(pr, _FakeClient([_fail("pyspark")]))
        pr.head_sha = "moved"  # analysis was for head1
        base, verdicts = current_ci_analysis(pr)
        assert base == set()
        assert verdicts == {}

    def test_llm_layer_adds_verdict_for_unexplained_check(self) -> None:
        pr = self._pr([_fail("sql")])

        class _Backend:
            def metered_call(self, *a: Any, **k: Any) -> str:
                return '{"verdict": "real-pr", "reason": "compile error in the changed file"}'

        # get_backend is imported lazily inside analyze_pr_ci from this module.
        from unittest.mock import patch

        from franktheunicorn.config.models import LLMBackendConfig

        with patch("franktheunicorn.review.backends.get_backend", return_value=_Backend()):
            out = analyze_pr_ci(
                pr,
                _FakeClient([], outputs={"sql": "error: type mismatch"}),
                backend_config=LLMBackendConfig(provider="openai", model="qwen3-8b"),
                use_llm=True,
                diff="+ changed code",
            )
        assert out["verdicts"]["sql"]["verdict"] == "real-pr"
        assert out["verdicts"]["sql"]["source"] == "llm"


@pytest.mark.django_db
class TestAnalyzePrCIReusesVerdicts:
    """A refresh is not a CI change: the same red run is not asked about twice."""

    def _pr(self, url: str = "https://github.com/o/r/runs/1") -> Any:
        project = ProjectFactory(owner="apache", repo="spark")
        return PullRequestFactory(
            project=project,
            head_sha="head1",
            base_sha="base1",
            ci_checks=[{**_fail("Build"), "url": url}],
            ci_checks_sha="head1",
        )

    def _run(self, pr: Any, *, refresh: bool = False) -> tuple[dict[str, Any], int, int]:
        from unittest.mock import patch

        from franktheunicorn.config.models import LLMBackendConfig

        calls = {"llm": 0, "diff": 0}

        class _Backend:
            def metered_call(self, *a: Any, **k: Any) -> str:
                calls["llm"] += 1
                return '{"verdict": "flake", "reason": "runner died"}'

        def _diff() -> str:
            calls["diff"] += 1
            return "+ code"

        with patch("franktheunicorn.review.backends.get_backend", return_value=_Backend()):
            out = analyze_pr_ci(
                pr,
                _FakeClient([]),
                backend_config=LLMBackendConfig(provider="openai", model="m"),
                use_llm=True,
                diff=_diff,
                refresh=refresh,
            )
        return out, calls["llm"], calls["diff"]

    def test_same_head_and_run_reuses_the_verdict(self) -> None:
        pr = self._pr()
        first, llm1, diff1 = self._run(pr)
        assert (llm1, diff1) == (1, 1)
        assert first["verdicts"]["Build"]["url"] == "https://github.com/o/r/runs/1"
        second, llm2, diff2 = self._run(pr)
        assert (llm2, diff2) == (0, 0)
        assert second["verdicts"]["Build"]["verdict"] == "flake"

    def test_a_rerun_of_the_check_is_asked_again(self) -> None:
        pr = self._pr()
        self._run(pr)
        pr.ci_checks = [{**_fail("Build"), "url": "https://github.com/o/r/runs/2"}]
        _out, llm, _diff = self._run(pr)
        assert llm == 1

    def test_a_new_head_is_asked_again(self) -> None:
        pr = self._pr()
        self._run(pr)
        pr.head_sha = "head2"
        pr.ci_checks_sha = "head2"
        _out, llm, _diff = self._run(pr)
        assert llm == 1

    def test_a_verdict_stored_without_a_run_url_is_asked_once_more(self) -> None:
        pr = self._pr()
        pr.ci_analysis = {
            "sha": "head1",
            "base_failing": [],
            "verdicts": {"Build": {"verdict": "flake", "reason": "x", "source": "llm"}},
        }
        _out, llm, _diff = self._run(pr)
        assert llm == 1

    def test_refresh_asks_again(self) -> None:
        pr = self._pr()
        self._run(pr)
        _out, llm, _diff = self._run(pr, refresh=True)
        assert llm == 1
