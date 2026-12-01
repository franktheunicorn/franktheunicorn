"""Tests for ``manage.py rescan_prs`` (close what closed, ingest what's new, re-review)."""

from __future__ import annotations

from io import StringIO
from typing import Any

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from franktheunicorn.config.models import OperatorConfig, ProjectConfig
from franktheunicorn.core.models import Project, PullRequest, WorkerCommand
from franktheunicorn.security.queue import PRIORITY_BULK
from tests.factories import ProjectFactory, PullRequestFactory

_CMD = "franktheunicorn.core.management.commands.rescan_prs"
SPARK = ProjectConfig(owner="apache", repo="spark")


class _Client:
    """Lists *open* as the open PRs; *states* answers a per-PR detail read."""

    lists_all_open_pull_requests = True

    def __init__(self, open_numbers: list[int], states: dict[int, str] | None = None) -> None:
        self.open_numbers = open_numbers
        self.states = states or {}
        self.detail_reads: list[int] = []
        self.closed = False

    def list_pull_requests(self, owner: str, repo: str) -> list[dict[str, Any]]:
        return [{"number": n, "title": f"PR {n}"} for n in self.open_numbers]

    def get_pull_request(self, owner: str, repo: str, number: int) -> dict[str, Any]:
        self.detail_reads.append(number)
        return {"number": number, "state": self.states.get(number, "open")}

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> _Client:
    fake = _Client([])
    monkeypatch.setattr(f"{_CMD}.load_project_configs", lambda _dir: [SPARK])
    monkeypatch.setattr(f"{_CMD}.get_operator_config", lambda: OperatorConfig(github_username="me"))
    monkeypatch.setattr("franktheunicorn.worker.commands._forge_client_for", lambda pc, oc: fake)
    monkeypatch.setattr("franktheunicorn.worker.commands._ensure_fresh_repo", lambda o, r: None)

    def _ingest(
        client: Any, project: Project, pc: Any, pr_data: dict[str, Any], *a: Any, **k: Any
    ) -> PullRequest:
        return PullRequestFactory(project=project, number=pr_data["number"], state="open")

    monkeypatch.setattr("franktheunicorn.backends.poller._refresh_pull_request", _ingest)
    return fake


def _spark() -> Project:
    return Project.objects.filter(owner="apache", repo="spark").first() or ProjectFactory(
        owner="apache", repo="spark"
    )


def _run(*args: str) -> str:
    out = StringIO()
    call_command("rescan_prs", *args, stdout=out, stderr=StringIO())
    return out.getvalue()


@pytest.mark.django_db
class TestRescanPrs:
    def test_closes_gone_ingests_new_and_queues_every_open_pr(self, client: _Client) -> None:
        project = _spark()
        PullRequestFactory(project=project, number=1, state="open")
        PullRequestFactory(project=project, number=2, state="open")  # closed upstream
        client.open_numbers = [1, 3]

        text = _run()

        assert PullRequest.objects.get(project=project, number=2).state == "closed"
        assert PullRequest.objects.filter(project=project, number=3, state="open").exists()
        queued = WorkerCommand.objects.filter(command="run_agents")
        assert sorted(queued.values_list("pull_request__number", flat=True)) == [1, 3]
        assert {c.priority for c in queued} == {PRIORITY_BULK}
        assert "1 closed, 1 ingested, 2 review(s) queued" in text
        assert client.closed

    def test_a_second_run_queues_nothing_twice(self, client: _Client) -> None:
        PullRequestFactory(project=_spark(), number=1, state="open")
        client.open_numbers = [1]
        _run()
        text = _run()
        assert WorkerCommand.objects.filter(command="run_agents").count() == 1
        assert "1 already queued" in text

    def test_operator_prs_are_queued_first(self, client: _Client) -> None:
        project = _spark()
        PullRequestFactory(project=project, number=10, state="open")
        PullRequestFactory(project=project, number=5, state="open", is_operator_pr=True)
        client.open_numbers = [5, 10]
        _run()
        order = list(
            WorkerCommand.objects.filter(command="run_agents")
            .order_by("pk")
            .values_list("pull_request__number", flat=True)
        )
        assert order == [5, 10]

    def test_untrusted_listing_closes_only_on_positive_evidence(
        self, client: _Client, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        project = _spark()
        PullRequestFactory(project=project, number=1, state="open")
        PullRequestFactory(project=project, number=2, state="open")
        PullRequestFactory(project=project, number=3, state="open")
        client.open_numbers = [1]
        client.lists_all_open_pull_requests = False  # the reap refuses this listing
        client.states = {2: "closed", 3: "open"}

        _run("--no-review")

        assert PullRequest.objects.get(project=project, number=2).state == "closed"
        assert PullRequest.objects.get(project=project, number=3).state == "open"
        assert sorted(client.detail_reads) == [2, 3]
        assert not WorkerCommand.objects.exists()

    def test_dry_run_changes_nothing(self, client: _Client) -> None:
        project = _spark()
        PullRequestFactory(project=project, number=1, state="open")
        PullRequestFactory(project=project, number=2, state="open")
        client.open_numbers = [1, 3]

        text = _run("--dry-run")

        assert PullRequest.objects.get(project=project, number=2).state == "open"
        assert not PullRequest.objects.filter(number=3).exists()
        assert not WorkerCommand.objects.exists()
        assert "would close" in text and "#2" in text
        assert "would ingest: #3" in text

    def test_limit_caps_reviews_per_project(self, client: _Client) -> None:
        project = _spark()
        for n in (1, 2, 3):
            PullRequestFactory(project=project, number=n, state="open")
        client.open_numbers = [1, 2, 3]
        _run("--limit", "2")
        numbers = WorkerCommand.objects.values_list("pull_request__number", flat=True)
        assert sorted(numbers) == [2, 3]

    def test_unknown_project_is_an_error(self, client: _Client) -> None:
        with pytest.raises(CommandError):
            _run("--project", "nobody/nothing")
