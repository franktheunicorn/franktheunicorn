"""Dashboard "Small & Old" and "Asking for Review" tabs (scoring/attention.py)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.test import Client
from django.utils import timezone

from franktheunicorn.config.models import AttentionConfig, OperatorConfig
from franktheunicorn.dashboard.views import QUEUE_TABS
from franktheunicorn.scoring.attention import SEEKING_REVIEW_QUEUE, SMALL_OLD_QUEUE
from tests.factories import ProjectFactory, PullRequestFactory


@pytest.fixture
def operator() -> Iterator[OperatorConfig]:
    config = OperatorConfig(github_username="holdenk")
    with patch("franktheunicorn.config.loader.get_operator_config", return_value=config):
        yield config


def _days_ago(days: int) -> Any:
    return timezone.now() - timedelta(days=days)


@pytest.mark.django_db
class TestSmallOldTab:
    def test_tabs_are_listed_under_to_review(
        self, client: Client, operator: OperatorConfig
    ) -> None:
        by_key = {t["key"]: t for t in QUEUE_TABS}
        assert by_key[SMALL_OLD_QUEUE]["group"] == "review"
        assert by_key[SEEKING_REVIEW_QUEUE]["group"] == "review"

        html = client.get(f"/?queue={SMALL_OLD_QUEUE}").content.decode()

        assert "Small &amp; Old" in html
        assert "Asking for Review" in html

    def test_never_reviewed_first_then_longest_quiet(
        self, client: Client, operator: OperatorConfig
    ) -> None:
        project = ProjectFactory(owner="apache", repo="spark")
        common = {"project": project, "additions": 4, "deletions": 1, "queue": "new-contributor"}
        PullRequestFactory(
            number=1,
            github_created_at=_days_ago(200),
            reviewer_last_activity_at=_days_ago(40),
            attention_read_at=timezone.now(),
            attention_detail={"reviewers": ["cloud-fan"]},
            **common,
        )
        PullRequestFactory(
            number=2,
            github_created_at=_days_ago(60),
            attention_read_at=timezone.now(),
            interest_score=0.0,
            **common,
        )
        PullRequestFactory(
            number=3,
            github_created_at=_days_ago(90),
            attention_read_at=timezone.now(),
            **common,
        )
        PullRequestFactory(number=4, github_created_at=_days_ago(90), **common)  # unread
        PullRequestFactory(
            number=5,
            github_created_at=_days_ago(90),
            attention_read_at=timezone.now(),
            **{**common, "additions": 5000},
        )

        response = client.get(f"/?queue={SMALL_OLD_QUEUE}")

        assert [pr.number for pr in response.context["pull_requests"]] == [3, 2, 1]
        assert response.context["queue_counts"][SMALL_OLD_QUEUE] == 3
        html = response.content.decode()
        assert "never reviewed" in html
        assert "by cloud-fan" in html
        # Still under the tab it was routed to.
        assert response.context["queue_counts"]["new-contributor"] == 5

    def test_thresholds_come_from_operator_config(self, client: Client) -> None:
        PullRequestFactory(
            additions=120,
            github_created_at=_days_ago(10),
            attention_read_at=timezone.now(),
        )
        config = OperatorConfig(
            github_username="holdenk",
            attention=AttentionConfig(small_old={"max_lines": 200, "min_age_days": 7}),
        )
        with patch("franktheunicorn.config.loader.get_operator_config", return_value=config):
            response = client.get(f"/?queue={SMALL_OLD_QUEUE}")

        assert len(response.context["pull_requests"]) == 1
        assert "at most 200 changed lines" in response.content.decode()

    def test_empty_state(self, client: Client, operator: OperatorConfig) -> None:
        html = client.get(f"/?queue={SMALL_OLD_QUEUE}").content.decode()
        assert "No small, old, unreviewed PRs." in html


@pytest.mark.django_db
class TestSeekingReviewTab:
    def test_longest_unanswered_wait_first_with_the_ask_quoted(
        self, client: Client, operator: OperatorConfig
    ) -> None:
        now = timezone.now()
        PullRequestFactory(
            number=1,
            additions=900,
            author_ask_count=1,
            author_first_ask_at=_days_ago(10),
            author_last_ask_at=_days_ago(10),
            attention_read_at=now,
        )
        PullRequestFactory(
            number=2,
            author_ask_count=3,
            author_first_ask_at=_days_ago(45),
            author_last_ask_at=_days_ago(2),
            attention_read_at=now,
            attention_detail={
                "asks": [
                    {"at": "x", "kind": "ping", "excerpt": "first ping", "mentions": []},
                    {
                        "at": "y",
                        "kind": "ping",
                        "excerpt": "gentle ping <b>again</b>",
                        "mentions": [],
                    },
                ]
            },
        )
        PullRequestFactory(  # asked yesterday: not a while yet
            number=3,
            author_ask_count=1,
            author_first_ask_at=_days_ago(1),
            attention_read_at=now,
        )
        PullRequestFactory(number=4, attention_read_at=now)  # never asked

        response = client.get(f"/?queue={SEEKING_REVIEW_QUEUE}")

        assert [pr.number for pr in response.context["pull_requests"]] == [2, 1]
        html = response.content.decode()
        assert "3 unanswered asks" in html
        assert "1 unanswered ask" in html
        # The latest ask is the one quoted, and it is contributor text: escaped.
        assert "gentle ping &lt;b&gt;again&lt;/b&gt;" in html
        assert "first ping" not in html

    def test_empty_state(self, client: Client, operator: OperatorConfig) -> None:
        html = client.get(f"/?queue={SEEKING_REVIEW_QUEUE}").content.decode()
        assert "Nobody is asking into silence." in html
