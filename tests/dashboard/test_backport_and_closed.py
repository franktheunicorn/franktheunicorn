"""Backports tab routing and the closed-PR banner on the detail page."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from django.test import Client

from franktheunicorn.backends.poller import _route_pr_to_queue, _upsert_pull_request
from franktheunicorn.review.checks.backport import (
    declares_backport,
    is_backport_pr,
    targets_primary_branch,
)
from tests.factories import ProjectFactory, PullRequestFactory


def test_declares_backport() -> None:
    d = declares_backport
    assert d("[SPARK-1][3.5] Backport fix", "", [], "a", "b")
    assert d("Fix NPE [backport]", "", [], "a", "b")  # tag mid-title
    assert d("Fix", "Backport of #123", [], "a", "b")
    assert d("Fix", "This is a backport of the NPE fix.", [], "a", "b")  # cue in body, no #ref
    assert d("Fix", "Cherry-picked onto branch-3.5.", [], "a", "b")
    assert d("Fix", "", ["backport-3.5"], "a", "b")
    assert d("Fix", "", ["target/3.5-backport"], "a", "b")  # cue anywhere in label
    assert not d("Fix a bug", "plain body", ["bug"], "a", "b")
    assert not d("Fix", "should be backported to 3.5 later", [], "a", "b")
    assert not d("Fix", "please backport this to 3.5", [], "a", "b")
    assert not d("Fix", "should be cherry-picked to 3.5", [], "a", "b")
    assert not d("Fix", "We should backport #42 to 3.5", [], "a", "b")
    assert not d("Fix", "", ["needs-backport"], "a", "b")  # label on the original
    assert not d("Fix", "", ["backport-needed"], "a", "b")


@pytest.mark.django_db
def test_backport_routed_ahead_of_review_pile() -> None:
    pr = PullRequestFactory(title="Backport: fix npe", body="", labels=[])
    _route_pr_to_queue(pr, "someoneelse")
    assert "backport" in pr.queues


def test_targets_primary_branch() -> None:
    t = targets_primary_branch
    # The forge's default branch decides when known.
    assert t("master", "master")
    assert not t("branch-3.5", "master")
    assert t("develop", "develop")
    assert not t("main", "master")
    # Unknown default: the well-known names stand in.
    assert t("master")
    assert t("main")
    assert t("Trunk")
    assert not t("branch-4.0")
    # Unknown base is not primary: nothing says it is.
    assert not t("")
    assert not t("", "master")


def test_is_backport_pr_requires_a_non_primary_base() -> None:
    title = "[SPARK-1][3.5] Backport fix"
    assert is_backport_pr(title, "", [], "branch-3.5", "master")
    assert not is_backport_pr(title, "", [], "master", "master")
    assert not is_backport_pr("Fix", "Cherry-picked from my fork", [], "main")
    # A release-branch PR still needs a cue: the base alone does not decide.
    assert not is_backport_pr("Fix NPE", "", [], "branch-3.5", "master")
    # No stored base: the text decides, as before.
    assert is_backport_pr(title, "", [], "")


@pytest.mark.django_db
def test_pr_into_master_is_not_routed_to_backports() -> None:
    project = ProjectFactory(default_branch="master")
    pr = PullRequestFactory(
        project=project, title="[SPARK-2] Backport-safe fix", body="", base_branch="master"
    )
    _route_pr_to_queue(pr, "someoneelse")
    assert "backport" not in pr.queues


@pytest.mark.django_db
def test_pr_into_release_branch_is_routed_to_backports() -> None:
    project = ProjectFactory(default_branch="master")
    pr = PullRequestFactory(
        project=project, title="[SPARK-2][3.5] Backport", body="", base_branch="branch-3.5"
    )
    _route_pr_to_queue(pr, "someoneelse")
    assert "backport" in pr.queues


@pytest.mark.django_db
def test_upsert_stores_base_branch_and_project_default() -> None:
    project = ProjectFactory()
    pr = _upsert_pull_request(
        project,
        {
            "number": 7,
            "title": "Backport of #1",
            "user": {"login": "a"},
            "base": {"ref": "branch-4.0", "repo": {"default_branch": "master"}},
        },
        [],
    )
    assert pr.base_branch == "branch-4.0"
    project.refresh_from_db()
    assert project.default_branch == "master"


@pytest.mark.django_db
def test_upsert_without_base_keeps_stored_values() -> None:
    project = ProjectFactory(default_branch="main")
    PullRequestFactory(project=project, number=8, base_branch="branch-1")
    pr = _upsert_pull_request(project, {"number": 8, "title": "x", "user": {"login": "a"}}, [])
    assert pr.base_branch == "branch-1"
    project.refresh_from_db()
    assert project.default_branch == "main"


@pytest.mark.django_db
def test_backport_tab_lists_backports(client: Client) -> None:
    project = ProjectFactory()
    PullRequestFactory(project=project, number=1, queue="backport", queues=["backport"])
    PullRequestFactory(project=project, number=2, queue="review", queues=["review"])
    html = client.get("/?queue=backport").content.decode()
    assert "Backports" in html
    assert f"#{1}" in html


@pytest.mark.django_db
class TestClosedBanner:
    def test_stored_closed_shows_banner(self, client: Client) -> None:
        pr = PullRequestFactory(state="closed")
        html = client.get(f"/pr/{pr.pk}/").content.decode()
        assert "has been closed" in html

    def test_live_check_flips_open_row(self, client: Client) -> None:
        pr = PullRequestFactory(state="open")
        fake = MagicMock()
        fake.get_pull_request.return_value = {"state": "closed", "merged": True}
        with (
            patch("franktheunicorn.backends.make_client", return_value=fake),
            patch("franktheunicorn.config.resolver.get_forge_entry"),
        ):
            html = client.get(f"/pr/{pr.pk}/").content.decode()
        pr.refresh_from_db()
        assert pr.state == "merged"
        assert "has been merged" in html

    def test_open_has_no_banner(self, client: Client) -> None:
        pr = PullRequestFactory(state="open")
        fake = MagicMock()
        fake.get_pull_request.return_value = {"state": "open"}
        with (
            patch("franktheunicorn.backends.make_client", return_value=fake),
            patch("franktheunicorn.config.resolver.get_forge_entry"),
        ):
            html = client.get(f"/pr/{pr.pk}/").content.decode()
        assert "has been closed" not in html
