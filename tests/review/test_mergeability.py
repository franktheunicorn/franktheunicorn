"""Tests for the mergeability triage that gates full reviews under policy: triage."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from franktheunicorn.config.models import (
    AgentCLIReviewerConfig,
    LLMBackendConfig,
    MergeabilityTriageConfig,
    OperatorConfig,
    ProjectConfig,
)
from franktheunicorn.review import agent_cli
from franktheunicorn.review.backends.base import BaseLLMBackend
from franktheunicorn.review.mergeability import (
    LIKELY_MERGEABLE,
    NEEDS_WORK,
    Triage,
    build_prompt,
    current_triage,
    interest_reason,
    parse_triage,
    record_triage,
    run_triage,
    triage_backend_configs,
)
from tests.factories import PullRequestFactory


def _op(backends: list[str]) -> OperatorConfig:
    return OperatorConfig(
        github_username="holdenk",
        mock_mode=True,
        llm_backends=[LLMBackendConfig(provider="openai", model="qwen")],
        agent_cli_reviewers=[
            AgentCLIReviewerConfig(name="coco", cli_path="cortex", enabled=False),
            AgentCLIReviewerConfig(name="cursor-agent"),
        ],
        mergeability_triage=MergeabilityTriageConfig(backends=backends),
    )


class TestParseTriage:
    def test_reads_the_last_object(self) -> None:
        raw = (
            'The body says {"verdict": "likely-mergeable"} but really:\n'
            '{"verdict": "needs-work", "summary": "no tests", "suggestion": "add a test",'
            ' "touches_area_of_interest": true}'
        )
        triage = parse_triage(raw)
        assert triage == Triage(NEEDS_WORK, "no tests", "add a test", touches_area=True)

    def test_an_unknown_verdict_is_no_answer(self) -> None:
        assert parse_triage('{"verdict": "ship it"}') is None

    def test_only_a_real_true_touches_an_area(self) -> None:
        triage = parse_triage('{"verdict": "needs-work", "touches_area_of_interest": "yes"}')
        assert triage is not None and not triage.touches_area

    def test_the_areas_it_names_come_back_in_the_projects_words(self) -> None:
        known = ["ML vectors", "Spark Connect", "Spark Connect parallel reads", "AI functions"]
        raw = (
            '{"verdict": "needs-work", "touches_area_of_interest": true, "areas_of_interest": '
            '["spark connect parallel reads.", "AI FUNCTIONS — retries and billing", '
            '"something it made up", 7]}'
        )
        triage = parse_triage(raw, known)
        assert triage is not None
        # The longest listed name an answer starts with, in the config's order
        # and spelling; "Spark Connect" alone was not what it said.
        assert triage.areas == ("Spark Connect parallel reads", "AI functions")

    def test_names_without_the_flag_are_not_an_answer(self) -> None:
        raw = '{"verdict": "needs-work", "areas_of_interest": ["ML vectors"]}'
        triage = parse_triage(raw, ["ML vectors"])
        assert triage is not None
        assert not triage.touches_area
        assert triage.areas == ()

    def test_the_flag_without_names_is_still_the_flag(self) -> None:
        for raw in (
            '{"verdict": "needs-work", "touches_area_of_interest": true}',
            '{"verdict": "needs-work", "touches_area_of_interest": true, '
            '"areas_of_interest": "ML vectors"}',
        ):
            triage = parse_triage(raw, ["ML vectors"])
            assert triage is not None
            assert triage.touches_area
            assert triage.areas == ()

    def test_no_known_areas_names_none(self) -> None:
        raw = (
            '{"verdict": "needs-work", "touches_area_of_interest": true, '
            '"areas_of_interest": ["ML vectors"]}'
        )
        triage = parse_triage(raw)
        assert triage is not None and triage.areas == ()


@pytest.mark.django_db
class TestInterestReason:
    def _pc(self, **kw: Any) -> ProjectConfig:
        return ProjectConfig(owner="apache", repo="spark", **kw)

    def test_uninteresting(self) -> None:
        pr = PullRequestFactory(author="alice", requested_reviewers=[], assignees=[], body="")
        assert interest_reason(pr, self._pc(), "holdenk") == ""

    def test_followed_contributor(self) -> None:
        pr = PullRequestFactory(author="Cloud-Fan", requested_reviewers=[], assignees=[], body="")
        assert interest_reason(pr, self._pc(frequent_contributors=["cloud-fan"]), "holdenk")

    def test_watched_path(self) -> None:
        pr = PullRequestFactory(
            author="alice",
            requested_reviewers=[],
            assignees=[],
            body="",
            changed_files=["python/pyspark/sql/x.py"],
        )
        assert interest_reason(pr, self._pc(watched_paths=["python/pyspark/"]), "holdenk")

    def test_operator_involved(self) -> None:
        pr = PullRequestFactory(author="alice", requested_reviewers=["holdenk"])
        assert interest_reason(pr, self._pc(), "holdenk") == "you are involved"

    def _area_pr(self) -> Any:
        return PullRequestFactory(
            author="alice",
            requested_reviewers=[],
            assignees=[],
            body="",
            title="Lower str.strip",
            changed_files=["python/pyspark/sql/transpile.py"],
        )

    def test_an_auto_review_area_is_a_reason_and_says_which(self) -> None:
        pc = self._pc(
            review_areas_of_interest=[
                {"name": "UDF transpilation", "paths": ["*[Tt]ranspil*"], "auto_review": True},
                {"name": "PySpark", "paths": ["python/pyspark/"]},
            ]
        )
        reason = interest_reason(self._area_pr(), pc, "holdenk")
        assert reason == "it touches your area of interest: UDF transpilation"

    def test_an_area_without_auto_review_is_left_to_the_triage(self) -> None:
        pc = self._pc(
            review_areas_of_interest=[
                {"name": "PySpark", "paths": ["python/pyspark/"]},
                "transpile — a plain descriptor never matches",
            ]
        )
        assert interest_reason(self._area_pr(), pc, "holdenk") == ""


@pytest.mark.django_db
class TestBuildPrompt:
    def test_lists_every_area_as_its_descriptor(self) -> None:
        pc = ProjectConfig(
            owner="apache",
            repo="spark",
            review_areas_of_interest=[
                "iceberg/** — Iceberg integration, flag",
                {
                    "name": "UDF transpilation",
                    "description": "Ask about ANSI parity.",
                    "paths": ["*[Tt]ranspil*"],
                },
            ],
        )
        prompt = build_prompt(PullRequestFactory(), pc, "diff", 1000)
        assert "- iceberg/** — Iceberg integration, flag" in prompt
        assert "- UDF transpilation — Ask about ANSI parity." in prompt
        # The config objects themselves never leak into the text.
        assert "AreaOfInterest(" not in prompt

    def test_no_areas(self) -> None:
        prompt = build_prompt(PullRequestFactory(), ProjectConfig(owner="a", repo="b"), "d", 10)
        assert "(none listed)" in prompt


class TestBackendConfigs:
    def test_llm_then_agents_in_order(self) -> None:
        configs = triage_backend_configs(_op(["llm", "coco", "cursor-agent"]))
        assert [(c.provider, c.reviewer) for c in configs] == [
            ("openai", ""),
            ("agent-cli", "coco"),
            ("agent-cli", "cursor-agent"),
        ]

    def test_a_usage_paused_agent_is_skipped(self) -> None:
        oc = _op(["coco", "cursor-agent"])
        with patch.object(
            agent_cli, "usage_paused", side_effect=lambda rc: rc.cli_path != "cortex"
        ):
            assert [c.reviewer for c in triage_backend_configs(oc)] == ["coco"]


@pytest.mark.django_db
class TestRunTriage:
    def test_falls_through_to_the_next_backend(self) -> None:
        pr = PullRequestFactory(head_sha="abc")
        broken = MagicMock(spec=BaseLLMBackend)
        broken.metered_call.side_effect = RuntimeError("down")
        working = MagicMock(spec=BaseLLMBackend)
        working.metered_call.return_value = '{"verdict": "likely-mergeable", "summary": "small"}'
        with patch("franktheunicorn.review.backends.get_backend", side_effect=[broken, working]):
            triage = run_triage(pr, ProjectConfig(owner="a", repo="b"), _op(["llm", "coco"]), "d")
        assert triage is not None
        assert triage.verdict == LIKELY_MERGEABLE
        assert triage.source == "agent-cli/coco"

    def test_record_is_per_head(self) -> None:
        pr = PullRequestFactory(head_sha="abc")
        record_triage(pr, Triage(NEEDS_WORK, "s", source="x"))
        pr.refresh_from_db()
        assert current_triage(pr) == Triage(NEEDS_WORK, "s", source="x")
        pr.head_sha = "def"
        assert current_triage(pr) is None

    def test_the_named_areas_are_recorded_and_read_back(self) -> None:
        pr = PullRequestFactory(head_sha="abc")
        triage = Triage(NEEDS_WORK, "s", touches_area=True, source="x", areas=("ML vectors",))
        record_triage(pr, triage)
        pr.refresh_from_db()
        assert pr.mergeability_detail["areas"] == ["ML vectors"]
        assert current_triage(pr) == triage

    def test_a_triage_recorded_before_areas_were_named_still_reads(self) -> None:
        pr = PullRequestFactory(
            head_sha="abc",
            mergeability_verdict=NEEDS_WORK,
            mergeability_sha="abc",
            mergeability_detail={
                "summary": "s",
                "touches_area": True,
                "source": "x",
                "state": [False, False, []],
            },
        )
        triage = current_triage(pr)
        assert triage is not None
        assert triage.touches_area
        assert triage.areas == ()

    def test_run_triage_names_areas_from_the_projects_list(self) -> None:
        pr = PullRequestFactory(head_sha="abc")
        backend = MagicMock(spec=BaseLLMBackend)
        backend.metered_call.return_value = (
            '{"verdict": "needs-work", "summary": "s", "touches_area_of_interest": true, '
            '"areas_of_interest": ["ml vectors"]}'
        )
        pc = ProjectConfig(
            owner="a", repo="b", review_areas_of_interest=["ML vectors — the Vector UDT"]
        )
        with patch("franktheunicorn.review.backends.get_backend", return_value=backend):
            triage = run_triage(pr, pc, _op(["llm"]), "d")
        assert triage is not None
        assert triage.areas == ("ML vectors",)
        assert triage.wants_full_review
        # The model is asked for the names.
        system = backend.metered_call.call_args.args[0]
        assert '"areas_of_interest"' in system

    def test_a_ci_change_without_a_push_retriages(self) -> None:
        pr = PullRequestFactory(head_sha="abc", ci_status="failure")
        record_triage(pr, Triage(NEEDS_WORK, "red CI"))
        pr.refresh_from_db()
        assert current_triage(pr) is not None
        pr.ci_status = "success"
        assert current_triage(pr) is None
