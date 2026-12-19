"""Tests for the default review-gating policy in ``process_pr`` (PART B).

The token-saver gate stops the worker from auto-running the expensive LLM
review on every PR. Only PRs the operator is involved in (authored, requested
reviewer, assignee, or @-mentioned in the body) are auto-reviewed under the
default ``mentioned_or_authored`` policy. Ingestion/scoring/routing is NOT
gated — that happens in the poller, upstream of ``process_pr``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from franktheunicorn.config.models import AgentCLIReviewerConfig, OperatorConfig, ProjectConfig
from franktheunicorn.core.models import PullRequest, ReviewDraft
from franktheunicorn.worker.runner import _should_auto_review, process_pr
from tests.factories import PullRequestFactory


def _tracking_draft_review() -> tuple[dict[str, Any], Any]:
    """A fake ``draft_review`` that records whether it ran."""
    state: dict[str, Any] = {"called": False}

    def fake(pr: Any, pc: Any, **kwargs: Any) -> list[Any]:
        state["called"] = True
        return ["DRAFT"]

    return state, fake


def _op(username: str = "holdenk") -> OperatorConfig:
    # mock_mode bypasses the forge-token validation so we can build a config
    # without a real GITHUB token in the environment.
    return OperatorConfig(github_username=username, mock_mode=True)


def _forge_client() -> MagicMock:
    client = MagicMock()
    client.get_pull_request.return_value = {"state": "open", "merged": False}
    client.get_pull_request_diff.return_value = "diff --git a/x b/x"
    return client


@pytest.mark.django_db
class TestShouldAutoReview:
    """Unit tests for the shared gating predicate."""

    def test_operator_authored(self) -> None:
        pr = PullRequestFactory(author="holdenk", requested_reviewers=[], assignees=[], body="")
        assert _should_auto_review(pr, "holdenk") is True

    def test_requested_reviewer(self) -> None:
        pr = PullRequestFactory(author="alice", requested_reviewers=["holdenk"])
        assert _should_auto_review(pr, "holdenk") is True

    def test_assignee(self) -> None:
        pr = PullRequestFactory(author="alice", assignees=["holdenk"])
        assert _should_auto_review(pr, "holdenk") is True

    def test_body_mention(self) -> None:
        pr = PullRequestFactory(author="alice", body="cc @holdenk please review")
        assert _should_auto_review(pr, "holdenk") is True

    def test_uninvolved(self) -> None:
        pr = PullRequestFactory(
            author="alice", requested_reviewers=["bob"], assignees=["carol"], body="nothing here"
        )
        assert _should_auto_review(pr, "holdenk") is False

    def test_empty_operator_reviews_everything(self) -> None:
        pr = PullRequestFactory(author="alice", requested_reviewers=[], assignees=[], body="")
        assert _should_auto_review(pr, "") is True


@pytest.mark.django_db
class TestProcessPrReviewGate:
    def test_default_policy_skips_uninvolved_pr(self) -> None:
        pr = PullRequestFactory(
            state="open", author="alice", requested_reviewers=[], assignees=[], body="routine"
        )
        config = ProjectConfig(owner=pr.project.owner, repo=pr.project.repo)  # default policy

        state, fake = _tracking_draft_review()
        with patch("franktheunicorn.review.drafter.draft_review", side_effect=fake):
            result = process_pr(pr, config, operator_config=_op(), forge_client=_forge_client())

        assert result == []
        assert state["called"] is False
        # Still ingested: the PR row is untouched, just not reviewed.
        pr.refresh_from_db()
        assert pr.state == "open"
        assert not ReviewDraft.objects.filter(pull_request=pr).exists()

    def test_default_policy_reviews_authored_pr(self) -> None:
        pr = PullRequestFactory(state="open", author="holdenk")
        config = ProjectConfig(owner=pr.project.owner, repo=pr.project.repo)

        state, fake = _tracking_draft_review()
        with patch("franktheunicorn.review.drafter.draft_review", side_effect=fake):
            result = process_pr(pr, config, operator_config=_op(), forge_client=_forge_client())

        assert state["called"] is True
        assert result == ["DRAFT"]

    def test_default_policy_reviews_mentioned_pr(self) -> None:
        pr = PullRequestFactory(state="open", author="alice", requested_reviewers=["holdenk"])
        config = ProjectConfig(owner=pr.project.owner, repo=pr.project.repo)

        state, fake = _tracking_draft_review()
        with patch("franktheunicorn.review.drafter.draft_review", side_effect=fake):
            result = process_pr(pr, config, operator_config=_op(), forge_client=_forge_client())

        assert state["called"] is True
        assert result == ["DRAFT"]

    def test_policy_all_reviews_uninvolved_pr(self) -> None:
        pr = PullRequestFactory(
            state="open", author="alice", requested_reviewers=[], assignees=[], body="routine"
        )
        config = ProjectConfig(
            owner=pr.project.owner, repo=pr.project.repo, auto_review_policy="all"
        )

        state, fake = _tracking_draft_review()
        with patch("franktheunicorn.review.drafter.draft_review", side_effect=fake):
            result = process_pr(pr, config, operator_config=_op(), forge_client=_forge_client())

        assert state["called"] is True
        assert result == ["DRAFT"]

    def test_policy_none_skips_even_involved_pr(self) -> None:
        pr = PullRequestFactory(state="open", author="holdenk")  # operator-authored, still skipped
        config = ProjectConfig(
            owner=pr.project.owner, repo=pr.project.repo, auto_review_policy="none"
        )

        state, fake = _tracking_draft_review()
        with patch("franktheunicorn.review.drafter.draft_review", side_effect=fake):
            result = process_pr(pr, config, operator_config=_op(), forge_client=_forge_client())

        assert result == []
        assert state["called"] is False

    def test_force_bypasses_gate(self) -> None:
        pr = PullRequestFactory(
            state="open", author="alice", requested_reviewers=[], assignees=[], body="routine"
        )
        config = ProjectConfig(owner=pr.project.owner, repo=pr.project.repo)  # default policy

        state, fake = _tracking_draft_review()
        with patch("franktheunicorn.review.drafter.draft_review", side_effect=fake):
            result = process_pr(
                pr, config, operator_config=_op(), forge_client=_forge_client(), force=True
            )

        assert state["called"] is True
        assert result == ["DRAFT"]

    def test_empty_operator_username_reviews_everything(self) -> None:
        pr = PullRequestFactory(
            state="open", author="alice", requested_reviewers=[], assignees=[], body="routine"
        )
        config = ProjectConfig(owner=pr.project.owner, repo=pr.project.repo)  # default policy

        state, fake = _tracking_draft_review()
        with patch("franktheunicorn.review.drafter.draft_review", side_effect=fake):
            result = process_pr(pr, config, operator_config=_op(""), forge_client=_forge_client())

        assert state["called"] is True
        assert result == ["DRAFT"]


@pytest.mark.django_db
class TestOnlyOwedReviewersRun:
    """A reviewer coming back from a usage-limit pause is owed one turn. The rest
    of the PR's reviewers already had theirs and must not re-run and re-file."""

    def _setup(self) -> tuple[Any, ProjectConfig, OperatorConfig]:
        pr = PullRequestFactory(state="open", author="holdenk", head_sha="abc")
        done = {"status": "ok", "findings": 0, "head_sha": "abc"}
        pr.agent_runs = {"llm": done, "claude": done}
        pr.save()
        oc = _op()
        # Set directly: resolving would seed whichever agent binaries this box has.
        oc._resolved_agent_cli_reviewers = [
            AgentCLIReviewerConfig(name="claude", enabled=True),
            AgentCLIReviewerConfig(name="cursor-agent", enabled=True),
        ]
        return pr, ProjectConfig(owner=pr.project.owner, repo=pr.project.repo), oc

    def _ran(self, *, paused: bool, force: bool = False) -> list[str]:
        pr, pc, oc = self._setup()
        ran: list[str] = []
        with (
            patch("franktheunicorn.review.drafter.draft_review", return_value=[]),
            patch(
                "franktheunicorn.worker.runner._run_agent_cli_for_pr",
                side_effect=lambda _pr, reviewer, *a, **k: ran.append(reviewer.name) or "ok",
            ),
            patch("franktheunicorn.review.agent_cli.usage_paused", return_value=paused),
        ):
            process_pr(pr, pc, operator_config=oc, forge_client=_forge_client(), force=force)
        return ran

    def test_only_the_missing_reviewer_runs(self) -> None:
        assert self._ran(paused=False) == ["cursor-agent"]

    def test_a_paused_reviewer_is_not_owed(self) -> None:
        assert self._ran(paused=True) == []

    def test_force_probes_a_paused_reviewer(self) -> None:
        assert self._ran(paused=True, force=True) == ["claude", "cursor-agent"]

    def test_a_sibling_pausing_mid_loop_stops_the_next(self) -> None:
        pr, pc, oc = self._setup()
        pr.agent_runs = {"llm": pr.agent_runs["llm"]}
        pr.save()
        ran: list[str] = []
        paused = {"now": False}

        def _run(_pr: Any, reviewer: Any, *a: Any, **k: Any) -> str:
            ran.append(reviewer.name)
            paused["now"] = True
            return "paused"

        with (
            patch("franktheunicorn.review.drafter.draft_review", return_value=[]),
            patch("franktheunicorn.worker.runner._run_agent_cli_for_pr", side_effect=_run),
            patch(
                "franktheunicorn.review.agent_cli.usage_paused",
                side_effect=lambda _rc: paused["now"],
            ),
        ):
            process_pr(pr, pc, operator_config=oc, forge_client=_forge_client())
        assert ran == ["claude"]


@pytest.mark.django_db
class TestTriagePolicy:
    """policy: triage — every PR gets the cheap call, only some get the full review."""

    def _run(self, verdict: str, **pr_kw: Any) -> tuple[bool, Any]:
        from franktheunicorn.review.mergeability import Triage

        defaults: dict[str, Any] = {
            "state": "open",
            "author": "alice",
            "requested_reviewers": [],
            "assignees": [],
            "body": "",
            "head_sha": "abc",
        }
        pr = PullRequestFactory(**{**defaults, **pr_kw})
        pc = ProjectConfig(
            owner=pr.project.owner, repo=pr.project.repo, auto_review_policy="triage"
        )
        state, fake = _tracking_draft_review()
        with (
            patch("franktheunicorn.review.drafter.draft_review", side_effect=fake),
            patch(
                "franktheunicorn.review.mergeability.run_triage",
                return_value=Triage(verdict, "why", source="openai/qwen"),
            ) as mock_triage,
        ):
            process_pr(pr, pc, operator_config=_op(), forge_client=_forge_client())
        pr.refresh_from_db()
        assert mock_triage.called
        assert pr.mergeability_verdict == verdict
        return state["called"], pr

    def test_needs_work_gets_no_full_review(self) -> None:
        ran, _ = self._run("needs-work")
        assert ran is False

    def test_likely_mergeable_gets_the_full_review(self) -> None:
        ran, _ = self._run("likely-mergeable")
        assert ran is True

    def test_an_interesting_pr_is_reviewed_anyway(self) -> None:
        ran, _ = self._run("needs-work", author="holdenk")
        assert ran is True

    def test_a_triaged_head_is_skipped_before_any_fetch(self) -> None:
        from franktheunicorn.worker.runner import review_skip_reason

        _, pr = self._run("needs-work")
        pc = ProjectConfig(
            owner=pr.project.owner, repo=pr.project.repo, auto_review_policy="triage"
        )
        skip = review_skip_reason(pr, pc, _op(), force=False)
        assert skip is not None and skip.reason == "triage-not-mergeable"


@pytest.mark.django_db
class TestClosedMidCycle:
    def test_a_pr_closed_since_it_was_read_is_skipped(self) -> None:
        from franktheunicorn.core.models import PullRequest
        from franktheunicorn.worker.runner import review_skip_reason

        pr = PullRequestFactory(state="open", author="holdenk")
        PullRequest.objects.filter(pk=pr.pk).update(state="closed")
        pc = ProjectConfig(owner=pr.project.owner, repo=pr.project.repo)
        skip = review_skip_reason(pr, pc, _op(), force=False)
        assert skip is not None and skip.reason == "closed"

    def test_the_reap_is_throttled(self) -> None:
        from franktheunicorn.worker import runner

        pc = ProjectConfig(owner="apache", repo="spark")
        clients = {pc.forge: MagicMock()}
        runner._last_closed_reap = float("-inf")
        with patch(
            "franktheunicorn.backends.poller.reap_closed_pull_requests", return_value=2
        ) as reap:
            runner._reap_closed_prs_if_due(clients, [pc])
            runner._reap_closed_prs_if_due(clients, [pc])
        assert reap.call_count == 1

    def _sync(self, new_prs: list[Any], reviewed: set[int | None]) -> list[tuple[Any, bool]]:
        from franktheunicorn.worker import runner

        pc = ProjectConfig(owner="apache", repo="spark")
        pool = MagicMock()
        pool.pending.return_value = 3
        runner._last_closed_reap = float("-inf")
        with patch(
            "franktheunicorn.backends.poller.sync_open_pull_requests",
            return_value=(0, new_prs),
        ):
            runner._sync_open_prs_mid_cycle(
                {pc.forge: MagicMock()},
                [pc],
                "holdenk",
                _op(),
                repo_paths={},
                reviewed_pks=reviewed,
                pool=pool,
            )
        return [(c.args[0].pr, c.kwargs["front"]) for c in pool.submit.call_args_list]

    def test_prs_opened_mid_cycle_join_the_back_of_the_queue(self) -> None:
        """The mid-cycle listing used to be read only for closures, so a PR
        opened after the cycle's poll waited out the whole (hours-long) cycle."""
        new_pr = PullRequestFactory(state="open", is_operator_pr=False)
        reviewed: set[int | None] = set()
        assert self._sync([new_pr], reviewed) == [(new_pr, False)]
        # The backfill must not review it a second time this cycle.
        assert new_pr.pk in reviewed

    def test_the_operators_own_new_pr_jumps_the_queue(self) -> None:
        theirs = PullRequestFactory(state="open", is_operator_pr=False)
        mine = PullRequestFactory(state="open", is_operator_pr=True)
        assert self._sync([theirs, mine], set()) == [(theirs, False), (mine, True)]

    def test_a_pr_already_queued_is_not_queued_twice(self) -> None:
        pr = PullRequestFactory(state="open")
        assert self._sync([pr], {pr.pk}) == []

    def test_without_an_operator_the_sync_only_reaps(self) -> None:
        from franktheunicorn.worker import runner

        pc = ProjectConfig(owner="apache", repo="spark")
        runner._last_closed_reap = float("-inf")
        with (
            patch("franktheunicorn.backends.poller.reap_closed_pull_requests", return_value=0),
            patch("franktheunicorn.backends.poller.sync_open_pull_requests") as sync,
        ):
            assert runner._reap_closed_prs_if_due({pc.forge: MagicMock()}, [pc]) == []
        sync.assert_not_called()


@pytest.mark.django_db
class TestConflictedGate:
    """A PR GitHub reports as conflicted gets the rebase-needed draft and nothing
    else — the full review on top of a conflict is wasted spend, and the answer
    changes after the rebase anyway. ``mergeable is None`` (not yet computed) is
    not conflicted and must still run."""

    def test_conflicted_pr_files_rebase_draft_and_skips(self) -> None:
        pr = PullRequestFactory(state="open", author="holdenk", mergeable=False)
        config = ProjectConfig(owner=pr.project.owner, repo=pr.project.repo)

        state, fake = _tracking_draft_review()
        with patch("franktheunicorn.review.drafter.draft_review", side_effect=fake):
            result = process_pr(pr, config, operator_config=_op(), forge_client=_forge_client())

        assert result == []
        assert state["called"] is False
        drafts = ReviewDraft.objects.filter(pull_request=pr)
        assert drafts.count() == 1
        assert drafts.get().backend_used == "auto-conflict"

    def test_unknown_mergeable_still_runs(self) -> None:
        pr = PullRequestFactory(state="open", author="holdenk", mergeable=None)
        config = ProjectConfig(owner=pr.project.owner, repo=pr.project.repo)

        state, fake = _tracking_draft_review()
        with patch("franktheunicorn.review.drafter.draft_review", side_effect=fake):
            process_pr(pr, config, operator_config=_op(), forge_client=_forge_client())

        assert state["called"] is True

    def test_mergeable_pr_still_runs(self) -> None:
        pr = PullRequestFactory(state="open", author="holdenk", mergeable=True)
        config = ProjectConfig(owner=pr.project.owner, repo=pr.project.repo)

        state, fake = _tracking_draft_review()
        with patch("franktheunicorn.review.drafter.draft_review", side_effect=fake):
            process_pr(pr, config, operator_config=_op(), forge_client=_forge_client())

        assert state["called"] is True

    def test_force_bypasses_conflict_gate(self) -> None:
        pr = PullRequestFactory(state="open", author="holdenk", mergeable=False)
        config = ProjectConfig(owner=pr.project.owner, repo=pr.project.repo)

        state, fake = _tracking_draft_review()
        with patch("franktheunicorn.review.drafter.draft_review", side_effect=fake):
            result = process_pr(
                pr, config, operator_config=_op(), forge_client=_forge_client(), force=True
            )

        assert state["called"] is True
        assert result == ["DRAFT"]

    def test_skip_is_counted_for_the_cycle_summary(self) -> None:
        from collections import Counter

        pr = PullRequestFactory(state="open", author="holdenk", mergeable=False)
        config = ProjectConfig(owner=pr.project.owner, repo=pr.project.repo)
        decisions: Counter[str] = Counter()

        with patch("franktheunicorn.review.drafter.draft_review", return_value=[]):
            process_pr(
                pr,
                config,
                operator_config=_op(),
                forge_client=_forge_client(),
                decisions=decisions,
            )

        assert decisions["conflicted"] == 1
        assert decisions["ran"] == 0

    def test_conflict_draft_is_not_duplicated_on_a_second_pass(self) -> None:
        pr = PullRequestFactory(state="open", author="holdenk", mergeable=False)
        config = ProjectConfig(owner=pr.project.owner, repo=pr.project.repo)

        with patch("franktheunicorn.review.drafter.draft_review", return_value=[]):
            process_pr(pr, config, operator_config=_op(), forge_client=_forge_client())
            process_pr(pr, config, operator_config=_op(), forge_client=_forge_client())

        assert ReviewDraft.objects.filter(pull_request=pr).count() == 1

    def test_a_rebased_pr_gets_its_real_review(self) -> None:
        """The conflict draft alone must not mark the PR reviewed: once the
        rebase lands (new head, mergeable again) the full pipeline owes a run."""
        pr = PullRequestFactory(
            state="open", author="holdenk", mergeable=False, head_sha="conflicted-head"
        )
        config = ProjectConfig(owner=pr.project.owner, repo=pr.project.repo)

        with patch("franktheunicorn.review.drafter.draft_review", return_value=[]):
            process_pr(pr, config, operator_config=_op(), forge_client=_forge_client())
        assert ReviewDraft.objects.filter(pull_request=pr).count() == 1

        # The rebase: new head, conflicts gone. Same PR row, next cycle.
        pr.mergeable = True
        pr.head_sha = "rebased-head"
        pr.save()
        state, fake = _tracking_draft_review()
        with patch("franktheunicorn.review.drafter.draft_review", side_effect=fake):
            process_pr(pr, config, operator_config=_op(), forge_client=_forge_client())

        assert state["called"] is True

    def test_a_conflict_only_pr_is_not_already_reviewed(self) -> None:
        from franktheunicorn.worker.runner import review_skip_reason

        pr = PullRequestFactory(state="open", author="holdenk", mergeable=False)
        config = ProjectConfig(owner=pr.project.owner, repo=pr.project.repo)
        process_pr(pr, config, operator_config=_op(), forge_client=_forge_client())

        skip = review_skip_reason(pr, config, _op(), force=False)
        assert skip is None  # owed a real review; the conflicted gate decides, not this


@pytest.mark.django_db
class TestMinimizeReviews:
    """minimize_reviews: deterministic interest first, one cheap screen for the rest."""

    def _pc(self, pr: PullRequest) -> ProjectConfig:
        return ProjectConfig(
            owner=pr.project.owner,
            repo=pr.project.repo,
            auto_review_policy="all",
            minimize_reviews=True,
        )

    def _defaults(self) -> dict[str, Any]:
        return {
            "state": "open",
            "author": "alice",
            "requested_reviewers": [],
            "assignees": [],
            "body": "",
            "head_sha": "abc",
        }

    def _run(self, pr: PullRequest, **screen_kw: Any) -> tuple[bool, Any]:
        from franktheunicorn.review.worthiness import Worthiness

        screen = Worthiness(**screen_kw) if screen_kw else None
        state, fake = _tracking_draft_review()
        with (
            patch("franktheunicorn.review.drafter.draft_review", side_effect=fake),
            patch(
                "franktheunicorn.review.worthiness.run_worthiness_screen",
                return_value=screen,
            ) as mock_screen,
        ):
            process_pr(pr, self._pc(pr), operator_config=_op(), forge_client=_forge_client())
        return state["called"], mock_screen

    def test_an_involved_pr_reviews_without_a_screen(self) -> None:
        pr = PullRequestFactory(**{**self._defaults(), "author": "holdenk"})
        ran, mock_screen = self._run(pr, verdict="not-worth-reviewing")
        assert ran is True
        mock_screen.assert_not_called()

    def test_an_approved_pr_reviews_without_a_screen(self) -> None:
        pr = PullRequestFactory(**{**self._defaults(), "approval_count": 2})
        ran, mock_screen = self._run(pr, verdict="not-worth-reviewing")
        assert ran is True
        mock_screen.assert_not_called()

    def test_an_uninteresting_pr_gets_the_screen(self) -> None:
        pr = PullRequestFactory(**self._defaults())
        ran, mock_screen = self._run(pr, verdict="worth-reviewing", reason="risky")
        assert ran is True
        mock_screen.assert_called_once()

    def test_screen_no_skips_and_is_counted(self) -> None:
        from collections import Counter

        from franktheunicorn.review.worthiness import Worthiness

        pr = PullRequestFactory(**self._defaults())
        decisions: Counter[str] = Counter()
        screen = {"verdict": "not-worth-reviewing", "reason": "typo fixes"}
        with (
            patch("franktheunicorn.review.drafter.draft_review", return_value=[]),
            patch(
                "franktheunicorn.review.worthiness.run_worthiness_screen",
                return_value=Worthiness(**screen),
            ),
        ):
            process_pr(
                pr,
                self._pc(pr),
                operator_config=_op(),
                forge_client=_forge_client(),
                decisions=decisions,
            )
        assert decisions["screen-no"] == 1
        assert decisions["ran"] == 0

    def test_screen_unavailable_skips_and_is_counted(self) -> None:
        from collections import Counter

        pr = PullRequestFactory(**self._defaults())
        decisions: Counter[str] = Counter()
        with (
            patch("franktheunicorn.review.drafter.draft_review", return_value=[]),
            patch("franktheunicorn.review.worthiness.run_worthiness_screen", return_value=None),
        ):
            process_pr(
                pr,
                self._pc(pr),
                operator_config=_op(),
                forge_client=_forge_client(),
                decisions=decisions,
            )
        assert decisions["screen-unavailable"] == 1

    def test_a_screened_head_is_not_rescreened_next_cycle(self) -> None:
        pr = PullRequestFactory(**self._defaults())
        self._run(pr, verdict="not-worth-reviewing", reason="chore")
        pr.refresh_from_db()
        assert pr.worthiness_verdict == "not-worth-reviewing"
        ran, mock_screen = self._run(pr, verdict="worth-reviewing")
        assert ran is False  # the cached screen still says no
        mock_screen.assert_not_called()

    def test_minimize_off_reviews_everything(self) -> None:
        pr = PullRequestFactory(**self._defaults())
        pc = ProjectConfig(owner=pr.project.owner, repo=pr.project.repo, auto_review_policy="all")
        state, fake = _tracking_draft_review()
        with (
            patch("franktheunicorn.review.drafter.draft_review", side_effect=fake),
            patch("franktheunicorn.review.worthiness.run_worthiness_screen") as mock_screen,
        ):
            process_pr(pr, pc, operator_config=_op(), forge_client=_forge_client())
        assert state["called"] is True
        mock_screen.assert_not_called()

    def test_force_bypasses_the_screen(self) -> None:
        pr = PullRequestFactory(**self._defaults())
        ran, _ = self._run(pr, verdict="not-worth-reviewing")
        assert ran is False
        state, fake = _tracking_draft_review()
        with (
            patch("franktheunicorn.review.drafter.draft_review", side_effect=fake),
            patch("franktheunicorn.review.worthiness.run_worthiness_screen") as mock_screen2,
        ):
            process_pr(
                pr,
                self._pc(pr),
                operator_config=_op(),
                forge_client=_forge_client(),
                force=True,
            )
        assert state["called"] is True
        mock_screen2.assert_not_called()

    def test_blame_on_operator_code_reviews_without_a_screen(self) -> None:
        """A PR rewriting the operator's own code is interesting, always."""
        pr = PullRequestFactory(**{**self._defaults(), "changed_files": ["python/pyspark/x.py"]})
        with (
            patch("franktheunicorn.review.drafter.draft_review", return_value=[]),
            patch(
                "franktheunicorn.scoring.blame_fetcher.fetch_blame_for_files",
                return_value=[{"file_path": "x.py", "authors": ["holdenk"], "near_authors": []}],
            ),
            patch("franktheunicorn.review.worthiness.run_worthiness_screen") as mock_screen,
        ):
            process_pr(
                pr,
                self._pc(pr),
                operator_config=_op(),
                forge_client=_forge_client(),
                repo_path=Path("/nonexistent"),
            )
        mock_screen.assert_not_called()


@pytest.mark.django_db
class TestSettlingWindow:
    """The re-review debounce: a fresh head waits out a quiet window."""

    def _pc(self, pr: PullRequest, **kw: object) -> ProjectConfig:
        return ProjectConfig(
            owner=pr.project.owner, repo=pr.project.repo, auto_review_policy="all", **kw
        )

    def test_a_fresh_pr_settles_30_minutes(self) -> None:
        from datetime import timedelta

        from django.utils import timezone

        from franktheunicorn.worker.runner import review_skip_reason

        pr = PullRequestFactory(state="open", author="holdenk", head_seen_at=timezone.now())
        skip = review_skip_reason(pr, self._pc(pr), _op(), force=False)
        assert skip is not None and skip.reason == "settling"
        assert "30-minute" in skip.explanation

        # Half an hour later the window has lapsed.
        pr.head_seen_at = timezone.now() - timedelta(minutes=31)
        assert review_skip_reason(pr, self._pc(pr), _op(), force=False) is None

    def test_a_reviewed_pr_gets_the_longer_window(self) -> None:
        from datetime import timedelta

        from django.utils import timezone

        from franktheunicorn.worker.runner import review_skip_reason

        # head_sha must differ from the prior agent_runs entry — otherwise the
        # reviewed-clean gate fires first and this never reaches settling.
        pr = PullRequestFactory(
            state="open", author="holdenk", head_sha="new", head_seen_at=timezone.now()
        )
        pr.agent_runs = {"llm": {"status": "ok", "head_sha": "old"}}
        skip = review_skip_reason(pr, self._pc(pr), _op(), force=False)
        assert skip is not None and skip.reason == "settling"
        assert "60-minute" in skip.explanation

        # 35 minutes is past the fresh window but inside the re-review one.
        pr.head_seen_at = timezone.now() - timedelta(minutes=35)
        skip = review_skip_reason(pr, self._pc(pr), _op(), force=False)
        assert skip is not None and skip.reason == "settling"

        pr.head_seen_at = timezone.now() - timedelta(minutes=61)
        assert review_skip_reason(pr, self._pc(pr), _op(), force=False) is None

    def test_zero_disables_the_window(self) -> None:
        from django.utils import timezone

        from franktheunicorn.worker.runner import review_skip_reason

        pr = PullRequestFactory(state="open", author="holdenk", head_seen_at=timezone.now())
        pc = self._pc(pr, fresh_pr_quiet_minutes=0, rereview_quiet_minutes=0)
        assert review_skip_reason(pr, pc, _op(), force=False) is None

    def test_no_stamp_means_no_window(self) -> None:
        from franktheunicorn.worker.runner import review_skip_reason

        pr = PullRequestFactory(state="open", author="holdenk", head_seen_at=None)
        assert review_skip_reason(pr, self._pc(pr), _op(), force=False) is None

    def test_force_bypasses_the_window(self) -> None:
        from django.utils import timezone

        from franktheunicorn.worker.runner import review_skip_reason

        pr = PullRequestFactory(state="open", author="holdenk", head_seen_at=timezone.now())
        assert review_skip_reason(pr, self._pc(pr), _op(), force=True) is None


#: A narrow area that asks for the review, and a broad one that only scores.
_TRANSPILE = {"name": "UDF transpilation", "paths": ["*[Tt]ranspil*"], "auto_review": True}
_PYSPARK = {"name": "PySpark", "paths": ["python/pyspark/"]}


@pytest.mark.django_db
class TestAreasOfInterestGate:
    """An area's own ``auto_review`` earns the review, under every policy but none."""

    def _pr(self, **kw: Any) -> PullRequest:
        defaults: dict[str, Any] = {
            "state": "open",
            "author": "alice",
            "requested_reviewers": [],
            "assignees": [],
            "body": "routine",
            "title": "Lower str.strip",
            "head_sha": "abc",
            "changed_files": ["python/pyspark/sql/transpile.py"],
        }
        return PullRequestFactory(**{**defaults, **kw})

    def _pc(self, pr: PullRequest, areas: list[Any], **kw: Any) -> ProjectConfig:
        return ProjectConfig(
            owner=pr.project.owner, repo=pr.project.repo, review_areas_of_interest=areas, **kw
        )

    def _ran(self, pr: PullRequest, pc: ProjectConfig) -> bool:
        state, fake = _tracking_draft_review()
        with patch("franktheunicorn.review.drafter.draft_review", side_effect=fake):
            process_pr(pr, pc, operator_config=_op(), forge_client=_forge_client())
        return bool(state["called"])

    def test_default_policy_reviews_an_auto_review_area(self) -> None:
        pr = self._pr()
        assert self._ran(pr, self._pc(pr, [_TRANSPILE])) is True

    def test_default_policy_leaves_an_area_that_does_not_ask(self) -> None:
        from franktheunicorn.worker.runner import review_skip_reason

        pr = self._pr()
        pc = self._pc(pr, [_PYSPARK, "transpile — a plain descriptor"])
        assert self._ran(pr, pc) is False
        skip = review_skip_reason(pr, pc, _op(), force=False)
        assert skip is not None and skip.reason == "not-involved"
        # The way to change it is in the reason.
        assert "auto_review: true" in skip.explanation

    def test_an_auto_review_area_the_pr_does_not_touch_changes_nothing(self) -> None:
        pr = self._pr(changed_files=["docs/index.md"], title="Fix a typo")
        assert self._ran(pr, self._pc(pr, [_TRANSPILE])) is False

    def test_policy_none_still_reviews_nothing(self) -> None:
        pr = self._pr()
        assert self._ran(pr, self._pc(pr, [_TRANSPILE], auto_review_policy="none")) is False

    def test_triage_policy_reviews_it_whatever_the_triage_said(self) -> None:
        from franktheunicorn.review.mergeability import Triage

        pr = self._pr()
        pc = self._pc(pr, [_TRANSPILE], auto_review_policy="triage")
        with patch(
            "franktheunicorn.review.mergeability.run_triage",
            return_value=Triage("needs-work", "no tests", source="openai/qwen"),
        ):
            assert self._ran(pr, pc) is True

    def test_triage_policy_leaves_a_quiet_area_to_the_triage(self) -> None:
        from franktheunicorn.review.mergeability import Triage

        pr = self._pr()
        pc = self._pc(pr, [_PYSPARK], auto_review_policy="triage")
        with patch(
            "franktheunicorn.review.mergeability.run_triage",
            return_value=Triage("needs-work", "no tests", source="openai/qwen"),
        ):
            assert self._ran(pr, pc) is False

    def test_minimize_reviews_skips_the_screen_for_it(self) -> None:
        pr = self._pr()
        pc = self._pc(pr, [_TRANSPILE], auto_review_policy="all", minimize_reviews=True)
        with patch("franktheunicorn.review.worthiness.run_worthiness_screen") as screen:
            assert self._ran(pr, pc) is True
        screen.assert_not_called()

    def test_minimize_reviews_still_screens_a_quiet_area(self) -> None:
        from franktheunicorn.review.worthiness import Worthiness

        pr = self._pr()
        pc = self._pc(pr, [_PYSPARK], auto_review_policy="all", minimize_reviews=True)
        with patch(
            "franktheunicorn.review.worthiness.run_worthiness_screen",
            return_value=Worthiness("not-worth-reviewing", "chore"),
        ) as screen:
            assert self._ran(pr, pc) is False
        screen.assert_called_once()
