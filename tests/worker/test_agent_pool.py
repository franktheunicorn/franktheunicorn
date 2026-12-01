"""The agent-CLI reviewers on their own threads (``worker_pool.agent_concurrency``).

With the agent threads on, the review runners do the LLM side only and the agent
threads run the agent-CLI reviewers a PR still owes, read off ``agent_runs``.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from franktheunicorn.config.models import (
    PI_READONLY_ARGS,
    AgentCLIReviewerConfig,
    OperatorConfig,
    ProjectConfig,
    WorkerPoolConfig,
)
from franktheunicorn.core.models import PullRequest
from franktheunicorn.worker.agent_pool import AgentPool
from franktheunicorn.worker.runner import (
    default_review_scope,
    forget_agent_runs,
    missing_review_sources,
    process_pr,
)
from tests.factories import ProjectFactory, PullRequestFactory

DONE = {"status": "ok", "findings": 0, "head_sha": "abc"}


def _op(agent_threads: int = 1) -> OperatorConfig:
    oc = OperatorConfig(
        github_username="holdenk",
        mock_mode=True,
        worker_pool=WorkerPoolConfig(agent_concurrency=agent_threads),
    )
    # Set directly: resolving would seed whichever agent binaries this box has.
    oc._resolved_agent_cli_reviewers = [
        AgentCLIReviewerConfig(name="pi-asf", command="pi", enabled=True),
        AgentCLIReviewerConfig(name="pi-luna", command="pi", enabled=True),
    ]
    return oc


def _forge_client() -> MagicMock:
    client = MagicMock()
    client.get_pull_request.return_value = {"state": "open", "merged": False}
    client.get_pull_request_diff.return_value = "diff --git a/x b/x"
    return client


def _pr(**kwargs: Any) -> PullRequest:
    from franktheunicorn.core.models import Project

    project = Project.objects.filter(owner="apache", repo="spark").first() or ProjectFactory(
        owner="apache", repo="spark"
    )
    defaults: dict[str, Any] = {
        "project": project,
        "state": "open",
        "author": "alice",
        "head_sha": "abc",
        "agent_runs": {"llm": DONE},
        "mergeable": True,
    }
    return PullRequestFactory(**{**defaults, **kwargs})


def _pc(pr: PullRequest) -> ProjectConfig:
    return ProjectConfig(
        owner=pr.project.owner,
        repo=pr.project.repo,
        auto_review_policy="all",
        fresh_pr_quiet_minutes=0,
        rereview_quiet_minutes=0,
    )


def _run(pr: PullRequest, oc: OperatorConfig, **kwargs: Any) -> tuple[bool, list[str]]:
    """process_pr with the LLM review and the agent CLIs faked; what each did."""
    llm = {"ran": False}
    agents: list[str] = []

    def _llm(*a: Any, **k: Any) -> list[Any]:
        llm["ran"] = True
        return []

    with (
        patch("franktheunicorn.review.drafter.draft_review", side_effect=_llm),
        patch(
            "franktheunicorn.worker.runner._run_agent_cli_for_pr",
            side_effect=lambda _pr, rc, *a, **k: agents.append(rc.name) or "ok",
        ),
    ):
        process_pr(pr, _pc(pr), operator_config=oc, forge_client=_forge_client(), **kwargs)
    return llm["ran"], agents


def test_pi_never_loads_context_files() -> None:
    # pi reads AGENTS.md/CLAUDE.md from the checkout and every parent directory.
    assert "--no-context-files" in PI_READONLY_ARGS


@pytest.mark.django_db
class TestScope:
    def test_default_scope_follows_agent_concurrency(self) -> None:
        assert default_review_scope(_op(0)) == "all"
        assert default_review_scope(_op(2)) == "llm"

    def test_missing_sources_split_by_scope(self) -> None:
        pr = _pr(agent_runs={})
        oc = _op()
        assert missing_review_sources(pr, oc, scope="agents") == {"pi-asf", "pi-luna"}
        assert missing_review_sources(pr, oc, scope="llm") == {"llm"}
        assert missing_review_sources(pr, oc, scope="all") == {"llm", "pi-asf", "pi-luna"}
        # Default: the review runners' share.
        assert missing_review_sources(pr, oc) == {"llm"}

    def test_review_runners_leave_the_agents_alone(self) -> None:
        pr = _pr(agent_runs={})
        llm_ran, agents = _run(pr, _op())
        assert llm_ran
        assert agents == []

    def test_review_runners_skip_a_pr_that_only_owes_agents(self) -> None:
        llm_ran, agents = _run(_pr(), _op())
        assert (llm_ran, agents) == (False, [])

    def test_agents_scope_runs_only_the_agents(self) -> None:
        pr = _pr(agent_runs={})
        llm_ran, agents = _run(pr, _op(), scope="agents")
        assert not llm_ran
        assert agents == ["pi-asf", "pi-luna"]

    def test_without_agent_threads_one_pass_does_both(self) -> None:
        pr = _pr(agent_runs={})
        llm_ran, agents = _run(pr, _op(0))
        assert llm_ran
        assert agents == ["pi-asf", "pi-luna"]


@pytest.mark.django_db
class TestForgetAgentRuns:
    def test_drops_only_the_named_sources(self) -> None:
        pr = _pr(agent_runs={"llm": DONE, "pi-asf": DONE})
        assert forget_agent_runs(pr, {"pi-asf", "pi-luna"}) == ["pi-asf"]
        pr.refresh_from_db()
        assert set(pr.agent_runs) == {"llm"}

    def test_force_run_hands_the_agents_to_the_agent_threads(self) -> None:
        from franktheunicorn.core.models import WorkerCommand
        from franktheunicorn.worker.commands import _run_agents

        pr = _pr(agent_runs={"llm": DONE, "pi-asf": DONE, "pi-luna": DONE})
        cmd = WorkerCommand.objects.create(command="run_agents", pull_request=pr)
        oc = _op()
        llm = {"ran": False}
        with (
            patch("franktheunicorn.config.loader.get_project_config", return_value=_pc(pr)),
            patch("franktheunicorn.worker.commands._ensure_fresh_repo", return_value=None),
            patch(
                "franktheunicorn.worker.commands._forge_client_for", return_value=_forge_client()
            ),
            patch(
                "franktheunicorn.review.drafter.draft_review",
                side_effect=lambda *a, **k: llm.update(ran=True) or [],
            ),
            patch("franktheunicorn.worker.runner._run_agent_cli_for_pr") as agent,
        ):
            _run_agents(cmd, oc)
        assert llm["ran"]
        agent.assert_not_called()
        pr.refresh_from_db()
        assert missing_review_sources(pr, oc, scope="agents") == {"pi-asf", "pi-luna"}
        assert "queued for the agent threads" in cmd.log


@pytest.mark.django_db
class TestAgentPool:
    def _pool(self, oc: OperatorConfig | None = None, now: list[float] | None = None) -> AgentPool:
        clock = now or [0.0]
        return AgentPool(oc or _op(), retry_minutes=30, clock=lambda: clock[0])

    @pytest.fixture(autouse=True)
    def _configs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _get(name: str) -> ProjectConfig:
            owner, repo = name.split("/")
            return ProjectConfig(
                owner=owner,
                repo=repo,
                auto_review_policy="all",
                fresh_pr_quiet_minutes=0,
                rereview_quiet_minutes=0,
            )

        monkeypatch.setattr("franktheunicorn.config.loader.get_project_config", _get)

    def test_claims_the_operators_pr_first_then_newest(self) -> None:
        from datetime import timedelta

        from django.utils import timezone

        now = timezone.now()
        old = _pr(number=1, github_updated_at=now - timedelta(days=2))
        new = _pr(number=2, github_updated_at=now)
        mine = _pr(number=3, github_updated_at=now - timedelta(days=9), is_operator_pr=True)
        pool = self._pool()
        order = []
        while (claimed := pool.claim_next()) is not None:
            order.append(claimed[0].number)
        assert order == [mine.number, new.number, old.number]

    def test_skips_prs_with_nothing_owed(self) -> None:
        _pr(number=1, agent_runs={"llm": DONE, "pi-asf": DONE, "pi-luna": DONE})
        assert self._pool().claim_next() is None

    def test_a_claimed_pr_is_not_claimed_twice(self) -> None:
        _pr(number=1)
        pool = self._pool()
        assert pool.claim_next() is not None
        assert pool.claim_next() is None

    def test_a_declined_pr_cools_until_its_head_moves(self) -> None:
        pr = _pr(number=1)
        pool = self._pool()
        with patch(
            "franktheunicorn.worker.runner.review_skip_reason",
            return_value=MagicMock(reason="settling", explanation="x"),
        ):
            assert pool.claim_next() is None
        # The gate would pass now, but the PR is cooling...
        assert pool.claim_next() is None
        # ...until a push moves its head.
        PullRequest.objects.filter(pk=pr.pk).update(head_sha="def")
        assert pool.claim_next() is not None

    def test_cooldown_expires(self) -> None:
        _pr(number=1)
        clock = [0.0]
        pool = self._pool(now=clock)
        with patch(
            "franktheunicorn.worker.runner.review_skip_reason",
            return_value=MagicMock(reason="settling", explanation="x"),
        ):
            assert pool.claim_next() is None
        clock[0] += 31 * 60
        assert pool.claim_next() is not None

    def test_review_runs_the_agents_and_releases(self) -> None:
        pr = _pr(number=1)
        pool = self._pool()
        claimed = pool.claim_next()
        assert claimed is not None

        def _process(pr: PullRequest, pc: ProjectConfig, oc: Any, **kw: Any) -> list[Any]:
            assert kw["scope"] == "agents"
            runs = dict(pr.agent_runs or {})
            runs.update({"pi-asf": DONE, "pi-luna": DONE})
            PullRequest.objects.filter(pk=pr.pk).update(agent_runs=runs)
            return []

        with patch("franktheunicorn.worker.runner.process_pr", side_effect=_process):
            pool.review(*claimed)
        assert pool.claim_next() is None  # nothing owed any more, and not in flight
        assert pr.pk not in pool._in_flight

    def test_a_review_that_leaves_agents_owed_cools_the_pr(self) -> None:
        _pr(number=1)
        pool = self._pool()
        claimed = pool.claim_next()
        assert claimed is not None
        with patch("franktheunicorn.worker.runner.process_pr", return_value=[]):
            pool.review(*claimed)
        assert pool.claim_next() is None

    def test_no_threads_without_an_agent_reviewer(self, caplog: pytest.LogCaptureFixture) -> None:
        oc = _op()
        oc._resolved_agent_cli_reviewers = []
        pool = AgentPool(oc)
        pool.start()
        assert pool._threads == []
        assert "nothing to run" in caplog.text


class TestRateLimit:
    """A gateway 429 leaves the PR owed instead of recording a failed run."""

    def test_429_from_the_gateway_is_rate_limited(self) -> None:
        from franktheunicorn.review.agent_cli import looks_rate_limited
        from franktheunicorn.review.tool_executor import ExecResult

        stderr = (
            '429: {"message":"Rate limit exceeded for api_key: abc. '
            'Limit type: max_parallel_requests."}'
        )
        assert looks_rate_limited(ExecResult(returncode=1, stdout="", stderr=stderr))

    def test_an_ordinary_failure_is_not(self) -> None:
        from franktheunicorn.review.agent_cli import looks_rate_limited
        from franktheunicorn.review.tool_executor import ExecResult

        assert not looks_rate_limited(ExecResult(returncode=1, stdout="", stderr="boom"))

    def test_a_review_that_mentions_429_is_not(self) -> None:
        from franktheunicorn.review.agent_cli import looks_rate_limited
        from franktheunicorn.review.tool_executor import ExecResult

        review = "a.py:3: the retry loop treats HTTP 429 as fatal"
        assert not looks_rate_limited(ExecResult(returncode=0, stdout=review, stderr=""))
