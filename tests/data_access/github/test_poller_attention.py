"""Poller wiring for scoring/attention.py and the own-backport routing rule.

The reader itself is covered in tests/scoring/test_attention.py; these check
that the poll and single-PR ingest paths write the fields from the reads they
already make, keep the stored answer when a read fails, and that the
operator's own backport lands in Intending to Merge.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from franktheunicorn.backends.mock import MockGitHubClient
from franktheunicorn.backends.poller import (
    _route_pr_to_queue,
    ingest_single_pr,
    poll_project,
    reroute_pull_request,
)
from franktheunicorn.config.models import AttentionConfig, OperatorConfig, ProjectConfig
from franktheunicorn.core.models import PullRequest
from tests.factories import ProjectFactory, PullRequestFactory


class _ConversationClient(MockGitHubClient):
    """MockGitHubClient with scripted reviews and comments per PR."""

    def __init__(self, fixtures_dir: str | Path) -> None:
        super().__init__(fixtures_dir)
        self.reviews: dict[int, list[dict[str, Any]]] = {}
        self.comments: dict[int, list[dict[str, Any]]] = {}
        self.review_calls: list[int] = []
        self.reviews_raise = False
        self.comments_raise = False

    def list_pull_request_reviews(
        self, owner: str, repo: str, pr_number: int
    ) -> list[dict[str, Any]]:
        self.review_calls.append(pr_number)
        if self.reviews_raise:
            raise RuntimeError("503")
        return self.reviews.get(pr_number, [])

    def get_pull_request(self, owner: str, repo: str, pr_number: int) -> dict[str, Any]:
        # The mock's detail payload has no author; the single-PR ingest needs one.
        detail = super().get_pull_request(owner, repo, pr_number)
        return {"user": {"login": "alice-dev"}, "title": "A change", **detail}

    def get_issue_comments(
        self, owner: str, repo: str, issue_number: int, since: str | None = None
    ) -> list[dict[str, Any]]:
        if self.comments_raise:
            raise RuntimeError("503")
        return self.comments.get(issue_number, [])


def _comment(login: str, body: str, at: str) -> dict[str, Any]:
    return {"user": {"login": login}, "body": body, "created_at": at}


def _config(**kwargs: Any) -> ProjectConfig:
    return ProjectConfig(owner="apache", repo="spark", **kwargs)


@pytest.mark.django_db
class TestPollWritesAttention:
    def test_unanswered_asks_and_reviewer_activity_land_on_the_row(self, tmp_path: Path) -> None:
        client = _ConversationClient(tmp_path)
        author = "alice-dev"  # the mock listing's author for #42
        client.comments[42] = [
            _comment("github-actions[bot]", "CI", "2026-09-01T00:00:00Z"),
            _comment(author, "gentle ping", "2026-10-01T00:00:00Z"),
            _comment(author, "ping @cloud-fan", "2026-10-20T00:00:00Z"),
        ]
        client.comments[43] = [_comment("some-reviewer", "nit", "2026-10-02T00:00:00Z")]

        poll_project(client, _config(), operator_username="holdenk")

        asked = PullRequest.objects.get(number=42)
        assert asked.author_ask_count == 2
        assert asked.author_first_ask_at == datetime(2026, 10, 1, tzinfo=UTC)
        assert asked.author_last_ask_at == datetime(2026, 10, 20, tzinfo=UTC)
        assert asked.reviewer_comment_count == 0
        assert asked.reviewer_last_activity_at is None
        assert asked.attention_read_at is not None
        assert asked.attention_detail["asks"][-1]["mentions"] == ["cloud-fan"]

        looked_at = PullRequest.objects.get(number=43)
        assert looked_at.reviewer_comment_count == 1
        assert looked_at.reviewer_last_activity_at == datetime(2026, 10, 2, tzinfo=UTC)
        assert looked_at.author_ask_count == 0
        # One reviews read per PR, shared with readiness and merge intent.
        assert sorted(client.review_calls) == [42, 43, 44]

    def test_reviews_are_read_even_with_readiness_and_ci_failure_off(self, tmp_path: Path) -> None:
        client = _ConversationClient(tmp_path)
        client.reviews[42] = [
            {
                "user": {"login": "cloud-fan"},
                "state": "COMMENTED",
                "body": "",
                "submitted_at": "2026-10-03T00:00:00Z",
            }
        ]
        config = _config(merge_readiness={"enabled": False}, ci_failure={"enabled": False})

        poll_project(client, config, operator_username="holdenk")

        pr = PullRequest.objects.get(number=42)
        assert pr.reviewer_comment_count == 1
        assert sorted(client.review_calls) == [42, 43, 44]

    @pytest.mark.parametrize("failing", ["reviews_raise", "comments_raise"])
    def test_a_failed_read_keeps_the_stored_answer(self, tmp_path: Path, failing: str) -> None:
        client = _ConversationClient(tmp_path)
        project = ProjectFactory(owner="apache", repo="spark")
        read_at = datetime(2026, 10, 1, tzinfo=UTC)
        PullRequestFactory(
            project=project,
            number=42,
            author_ask_count=3,
            reviewer_comment_count=2,
            attention_read_at=read_at,
        )
        setattr(client, failing, True)

        poll_project(client, _config(), operator_username="holdenk")

        pr = PullRequest.objects.get(number=42)
        assert pr.author_ask_count == 3
        assert pr.reviewer_comment_count == 2
        assert pr.attention_read_at == read_at
        # A PR first seen during the outage stays unread, not "never reviewed".
        assert PullRequest.objects.get(number=43).attention_read_at is None

    def test_both_tabs_off_reads_and_writes_nothing(self, tmp_path: Path) -> None:
        client = _ConversationClient(tmp_path)
        client.comments[42] = [_comment("some-reviewer", "nit", "2026-10-02T00:00:00Z")]
        operator = OperatorConfig(
            attention=AttentionConfig(
                small_old={"enabled": False}, seeking_review={"enabled": False}
            )
        )
        config = _config(merge_readiness={"enabled": False}, ci_failure={"enabled": False})
        with patch("franktheunicorn.config.loader.get_operator_config", return_value=operator):
            poll_project(client, config, operator_username="")

        assert client.review_calls == []
        assert PullRequest.objects.get(number=42).attention_read_at is None

    def test_ignore_logins_are_not_eyes(self, tmp_path: Path) -> None:
        client = _ConversationClient(tmp_path)
        client.comments[42] = [_comment("our-ci", "build ok", "2026-10-02T00:00:00Z")]
        operator = OperatorConfig(
            github_username="holdenk", attention=AttentionConfig(ignore_logins=["@Our-CI"])
        )
        with patch("franktheunicorn.config.loader.get_operator_config", return_value=operator):
            poll_project(client, _config(), operator_username="holdenk")

        assert PullRequest.objects.get(number=42).reviewer_comment_count == 0


@pytest.mark.django_db
class TestIngestWritesAttention:
    def test_single_pr_ingest_reads_the_conversation(self, tmp_path: Path) -> None:
        client = _ConversationClient(tmp_path)
        client.comments[42] = [_comment("alice-dev", "PTAL", "2026-10-01T00:00:00Z")]
        operator = OperatorConfig(github_username="holdenk")
        with (
            patch("franktheunicorn.backends.make_client", return_value=client),
            patch("franktheunicorn.config.resolver.get_forge_entry", return_value=object()),
            patch("franktheunicorn.config.loader.get_operator_config", return_value=operator),
            patch("franktheunicorn.config.loader.get_project_config", return_value=_config()),
        ):
            pr = ingest_single_pr("apache", "spark", 42)

        pr.refresh_from_db()
        assert pr.author_ask_count == 1
        assert pr.attention_read_at is not None


@pytest.mark.django_db
class TestOwnBackportsIntendToMerge:
    def _pr(self, **kwargs: Any) -> PullRequest:
        project = ProjectFactory(owner="apache", repo="spark", default_branch="master")
        defaults: dict[str, Any] = {
            "project": project,
            "author": "holdenk",
            "title": "[SPARK-1][4.0] Backport: fix the thing",
            "body": "Backport of #100 to branch-4.0. " + "Details of the change. " * 10,
            "base_branch": "branch-4.0",
        }
        return PullRequestFactory(**{**defaults, **kwargs})

    def test_own_backport_is_queued_without_any_approval(self) -> None:
        pr = self._pr()
        _route_pr_to_queue(pr, "holdenk", project_config=_config())

        assert pr.merge_intent == ""
        assert pr.queue == "intending-to-merge"
        assert {"intending-to-merge", "your-prs", "backport"} <= set(pr.queues)

    def test_somebody_elses_backport_is_not(self) -> None:
        pr = self._pr(author="someone-else")
        _route_pr_to_queue(pr, "holdenk", project_config=_config())

        assert "backport" in pr.queues
        assert "intending-to-merge" not in pr.queues

    def test_own_pr_into_the_primary_branch_is_not(self) -> None:
        pr = self._pr(base_branch="master")
        _route_pr_to_queue(pr, "holdenk", project_config=_config())

        assert "intending-to-merge" not in pr.queues
        assert "your-prs" in pr.queues

    def test_own_wip_backport_stays_parked(self) -> None:
        pr = self._pr(is_draft=True)
        _route_pr_to_queue(pr, "holdenk", project_config=_config(skip_wip=True))

        assert pr.queues == ["wip"]

    def test_relabel_moves_an_existing_row(self) -> None:
        pr = self._pr(queue="your-prs", queues=["your-prs", "backport"], is_operator_pr=True)

        assert reroute_pull_request(pr, "holdenk", _config()) is True
        pr.refresh_from_db()
        assert pr.queues[0] == "intending-to-merge"
