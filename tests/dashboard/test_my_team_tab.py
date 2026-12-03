"""Dashboard "My Team" tab: open PRs authored by ``team.members``."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from django.test import Client

from franktheunicorn.config.models import OperatorConfig, TeamConfig
from franktheunicorn.dashboard.views import MY_TEAM_QUEUE, QUEUE_TABS
from tests.factories import ProjectFactory, PullRequestFactory


@pytest.fixture
def team() -> Iterator[list[str]]:
    members = ["Cloud-Fan", "dongjoon-hyun"]
    config = OperatorConfig(github_username="holdenk", team=TeamConfig(members=members))
    with patch("franktheunicorn.config.loader.get_operator_config", return_value=config):
        yield members


@pytest.mark.django_db
class TestMyTeamTab:
    def test_tab_is_listed(self, client: Client, team: list[str]) -> None:
        assert any(t["key"] == MY_TEAM_QUEUE for t in QUEUE_TABS)

        html = client.get("/").content.decode()

        assert "My Team" in html
        assert f'?queue={MY_TEAM_QUEUE}"' in html

    def test_only_open_prs_by_teammates_newest_activity_first(
        self, client: Client, team: list[str]
    ) -> None:
        project = ProjectFactory(owner="apache", repo="spark")
        PullRequestFactory(
            project=project,
            number=1,
            author="cloud-fan",  # config says Cloud-Fan: case-insensitive
            queue="review",
            github_updated_at=datetime(2026, 11, 1, tzinfo=UTC),
            interest_score=0.9,
        )
        PullRequestFactory(
            project=project,
            number=2,
            author="dongjoon-hyun",
            queue="new-contributor",
            github_updated_at=datetime(2026, 11, 20, tzinfo=UTC),
            interest_score=0.1,
        )
        PullRequestFactory(project=project, number=3, author="someone-else", queue="review")
        PullRequestFactory(project=project, number=4, author="cloud-fan", state="closed")

        response = client.get(f"/?queue={MY_TEAM_QUEUE}")

        numbers = [pr.number for pr in response.context["pull_requests"]]
        assert numbers == [2, 1], "latest upstream activity first, score ignored"
        assert response.context["queue_counts"][MY_TEAM_QUEUE] == 2
        assert response.context["team_members"] == ["Cloud-Fan", "dongjoon-hyun"]
        assert "Cloud-Fan, dongjoon-hyun" in response.content.decode()

    def test_teammate_pr_stays_in_its_routed_queue(self, client: Client, team: list[str]) -> None:
        project = ProjectFactory(owner="apache", repo="spark")
        PullRequestFactory(project=project, number=5, author="dongjoon-hyun", queue="review")

        response = client.get("/?queue=review")

        assert [pr.number for pr in response.context["pull_requests"]] == [5]

    def test_no_team_configured_says_how_to_set_one(self, client: Client) -> None:
        project = ProjectFactory(owner="apache", repo="spark")
        PullRequestFactory(project=project, number=6, author="cloud-fan")
        config = OperatorConfig(github_username="holdenk")
        with patch("franktheunicorn.config.loader.get_operator_config", return_value=config):
            response = client.get(f"/?queue={MY_TEAM_QUEUE}")

        assert list(response.context["pull_requests"]) == []
        assert response.context["queue_counts"][MY_TEAM_QUEUE] == 0
        html = response.content.decode()
        assert "No team configured" in html
        assert "team: members:" in html

    def test_unreadable_config_is_an_empty_team(self, client: Client) -> None:
        with patch(
            "franktheunicorn.config.loader.get_operator_config", side_effect=OSError("gone")
        ):
            response = client.get(f"/?queue={MY_TEAM_QUEUE}")

        assert response.status_code == 200
        assert response.context["team_members"] == []
