"""The PR page's review-round panel, finding refs, and the Reopen button."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.test import Client
from django.utils import timezone

from franktheunicorn.config.models import ProjectConfig, ReviewRoundsConfig
from franktheunicorn.core.models import OperatorAction, ReviewRound
from tests.factories import PullRequestFactory, ReviewDraftFactory


@pytest.fixture
def client() -> Client:
    return Client()


def _detail(client: Client, pr_id: int, pc: ProjectConfig | None = None) -> str:
    with (
        patch("franktheunicorn.dashboard.views._refresh_closed_state"),
        patch(
            "franktheunicorn.config.loader.get_project_config",
            return_value=pc or ProjectConfig(owner="a", repo="b"),
        ),
    ):
        response = client.get(f"/pr/{pr_id}/")
    assert response.status_code == 200
    return response.content.decode()


@pytest.mark.django_db
class TestRoundPanel:
    def test_no_round_no_panel_but_findings_get_refs(self, client: Client) -> None:
        pr = PullRequestFactory()
        draft = ReviewDraftFactory(pull_request=pr, severity="important")
        html = _detail(client, pr.pk)
        assert 'id="review-round"' not in html
        draft.refresh_from_db()
        assert draft.finding_ref == "M1"
        assert ">M1<" in html

    def test_panel_shows_the_round_the_counts_and_the_escalation(self, client: Client) -> None:
        pc = ProjectConfig(owner="a", repo="b", review_rounds=ReviewRoundsConfig(max_full_rounds=1))
        pr = PullRequestFactory(head_sha="sha2")
        then = timezone.now() - timedelta(hours=2)
        ReviewRound.objects.create(pull_request=pr, number=1, head_sha="sha1", created_at=then)
        ReviewDraftFactory(
            pull_request=pr,
            severity="critical",
            finding_seq=1,
            finding_ref="B1",
            found_round=1,
            created_at=then,
        )
        ReviewDraftFactory(
            pull_request=pr,
            finding_seq=2,
            finding_ref="L2",
            found_round=1,
            created_at=then,
            resolution="fixed",
            resolved_round=2,
            resolution_note="the null check was added",
        )
        ReviewRound.objects.create(
            pull_request=pr,
            number=2,
            head_sha="sha2abcdef",
            mode="blockers-only",
            followup_note="2 earlier finding(s): 1 fixed, 0 declined, 1 still open",
        )
        ReviewDraftFactory(
            pull_request=pr,
            finding_seq=3,
            finding_ref="L3",
            found_round=2,
            is_auto_suppressed=True,
            held_reason="round-cap",
        )
        html = _detail(client, pr.pk, pc)
        assert "Review round 2" in html
        assert "blockers only (past the 1-round cap)" in html
        assert "1 held back" in html
        assert "1 open (B1), 1 fixed, 0 declined" in html
        assert "round-escalated" in html
        assert "B1 is still open" in html
        # The fixed finding moved to its own folded section, with its reason.
        assert "Fixed Since (1)" in html
        assert "the null check was added" in html
        assert "held: past the full-review round cap" in html


@pytest.mark.django_db
class TestReopen:
    def test_reopen_clears_the_resolution_and_records_the_disagreement(
        self, client: Client
    ) -> None:
        draft = ReviewDraftFactory(
            finding_seq=1,
            finding_ref="M1",
            resolution="fixed",
            resolved_round=2,
            resolved_sha="sha2",
            resolution_note="guarded now",
        )
        response = client.post(f"/draft/{draft.pk}/reopen/")
        assert response.status_code == 200
        draft.refresh_from_db()
        assert draft.resolution == ""
        assert draft.resolution_by_operator is True
        action = OperatorAction.objects.get(action_type="reopen_finding")
        assert "fixed in round 2: guarded now" in action.notes
        assert b"Reopened by you" in response.content

    def test_reopen_on_an_open_finding_is_a_no_op(self, client: Client) -> None:
        draft = ReviewDraftFactory()
        assert client.post(f"/draft/{draft.pk}/reopen/").status_code == 200
        assert not OperatorAction.objects.exists()

    def test_reopen_is_post_only(self, client: Client) -> None:
        draft = ReviewDraftFactory(resolution="fixed")
        assert client.get(f"/draft/{draft.pk}/reopen/").status_code == 405


@pytest.mark.django_db
class TestPostingSkipsFixed:
    def test_an_approved_finding_fixed_since_is_not_posted(self, client: Client) -> None:
        pr = PullRequestFactory()
        ReviewDraftFactory(pull_request=pr, status="accepted", resolution="fixed")
        response = client.post(f"/pr/{pr.pk}/post/")
        assert response.status_code == 200
        assert b"No approved" in response.content
