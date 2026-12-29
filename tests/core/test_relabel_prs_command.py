"""Tests for ``manage.py relabel_prs`` (recompute every open PR's queues)."""

from __future__ import annotations

from io import StringIO
from typing import Any

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from franktheunicorn.config.models import OperatorConfig, ProjectConfig
from franktheunicorn.core.models import Project, PullRequest
from tests.factories import ProjectFactory, PullRequestFactory

_CMD = "franktheunicorn.core.management.commands.relabel_prs"
SPARK = ProjectConfig(owner="apache", repo="spark")


class _Client:
    """Answers a PR detail read with *bases[number]* as the base ref."""

    def __init__(self, bases: dict[int, str], default: str = "master") -> None:
        self.bases = bases
        self.default = default
        self.reads: list[int] = []
        self.closed = False
        self.fail = False

    def get_pull_request(self, owner: str, repo: str, number: int) -> dict[str, Any]:
        self.reads.append(number)
        if self.fail:
            raise RuntimeError("boom")
        return {
            "number": number,
            "base": {"ref": self.bases.get(number, ""), "repo": {"default_branch": self.default}},
        }

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> _Client:
    fake = _Client({})
    monkeypatch.setattr(f"{_CMD}.load_project_configs", lambda _dir: [SPARK])
    monkeypatch.setattr(f"{_CMD}.get_operator_config", lambda: OperatorConfig(github_username="me"))
    monkeypatch.setattr("franktheunicorn.worker.commands._forge_client_for", lambda pc, oc: fake)
    return fake


def _spark(**kw: Any) -> Project:
    return ProjectFactory(owner="apache", repo="spark", **kw)


def _backport(project: Project, number: int, base: str, **kw: Any) -> PullRequest:
    return PullRequestFactory(
        project=project,
        number=number,
        title=f"[SPARK-{number}][3.5] Backport fix",
        # A label and a known author keep the other tabs out of the picture.
        body="",
        labels=["SQL"],
        author_association="MEMBER",
        base_branch=base,
        queue="backport",
        queues=["backport"],
        **kw,
    )


def _run(*args: str) -> str:
    out = StringIO()
    call_command("relabel_prs", *args, stdout=out, stderr=StringIO())
    return out.getvalue()


@pytest.mark.django_db
class TestRelabelPrs:
    def test_moves_master_prs_out_of_backports(self, client: _Client) -> None:
        project = _spark(default_branch="master")
        into_master = _backport(project, 1, "master")
        into_release = _backport(project, 2, "branch-3.5")

        text = _run()

        into_master.refresh_from_db()
        into_release.refresh_from_db()
        assert "backport" not in into_master.queues
        assert into_master.queue == into_master.queues[0]
        assert into_release.queues[0] == "backport"
        assert "left backport (1): #1" in text
        assert client.reads == []  # nothing missing, nothing read

    def test_dry_run_writes_nothing(self, client: _Client) -> None:
        project = _spark(default_branch="master")
        pr = _backport(project, 1, "master")

        text = _run("--dry-run")

        pr.refresh_from_db()
        assert pr.queues == ["backport"]
        assert "would leave backport (1): #1" in text
        assert "Done: 1 of 1 open PR(s) would move." in text

    def test_fills_missing_base_branch_and_default(self, client: _Client) -> None:
        project = _spark()
        pr = _backport(project, 3, "")
        client.bases = {3: "master"}

        _run()

        pr.refresh_from_db()
        project.refresh_from_db()
        assert client.reads == [3]
        assert client.closed
        assert pr.base_branch == "master"
        assert project.default_branch == "master"
        assert "backport" not in pr.queues

    def test_reads_default_branch_once_when_rows_have_bases(self, client: _Client) -> None:
        project = _spark()
        _backport(project, 4, "develop")
        _backport(project, 5, "branch-1")
        client.default = "develop"

        _run()

        project.refresh_from_db()
        assert client.reads == [5]
        assert project.default_branch == "develop"
        assert "backport" not in PullRequest.objects.get(number=4).queues

    def test_dry_run_reads_but_does_not_store(self, client: _Client) -> None:
        project = _spark()
        pr = _backport(project, 6, "")
        client.bases = {6: "main"}
        client.default = "main"

        text = _run("--dry-run")

        pr.refresh_from_db()
        project.refresh_from_db()
        assert pr.base_branch == ""
        assert project.default_branch == ""
        assert "would leave backport" in text

    def test_offline_makes_no_reads_and_falls_back_to_names(self, client: _Client) -> None:
        project = _spark()
        main_pr = _backport(project, 7, "main")
        unknown = _backport(project, 8, "")

        text = _run("--offline")

        main_pr.refresh_from_db()
        unknown.refresh_from_db()
        assert client.reads == []
        assert "backport" not in main_pr.queues
        assert unknown.queues == ["backport"]  # no base: text alone
        assert "1 PR(s) have no stored base branch" in text
        assert "default branch unknown" in text

    def test_failed_read_is_reported_and_text_decides(self, client: _Client) -> None:
        project = _spark(default_branch="master")
        pr = _backport(project, 9, "")
        client.fail = True

        text = _run()

        pr.refresh_from_db()
        assert pr.queues == ["backport"]
        assert "forge read failed" in text

    def test_no_forge_client(self, client: _Client, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "franktheunicorn.worker.commands._forge_client_for", lambda pc, oc: None
        )
        project = _spark()
        _backport(project, 10, "")
        err = StringIO()
        call_command("relabel_prs", stdout=StringIO(), stderr=err)
        assert "no forge client" in err.getvalue()

    def test_closed_rows_are_left_alone(self, client: _Client) -> None:
        project = _spark(default_branch="master")
        zombie = PullRequestFactory(
            project=project, number=11, state="closed", queue="zombie", queues=["zombie"]
        )
        _run()
        zombie.refresh_from_db()
        assert zombie.queues == ["zombie"]

    def test_unchanged_rows_do_not_move(self, client: _Client) -> None:
        project = _spark(default_branch="master")
        _backport(project, 12, "branch-3.5")
        text = _run()
        assert "Done: 0 of 1 open PR(s) moved." in text

    def test_project_without_row_is_skipped(self, client: _Client) -> None:
        assert "no enabled project row yet" in _run()

    def test_unknown_project_is_an_error(self, client: _Client) -> None:
        with pytest.raises(CommandError, match="not an enabled, configured project"):
            _run("--project", "nope/nope")

    def test_project_filter(self, client: _Client) -> None:
        project = _spark(default_branch="master")
        _backport(project, 13, "master")
        assert "apache/spark: 1 open PR(s), 1 move" in _run("--project", "Apache/Spark")


@pytest.mark.django_db
class TestRelabelAreasOfInterest:
    """An edit to ``review_areas_of_interest`` reaches every open row at once."""

    _AREAS = ProjectConfig(
        owner="apache",
        repo="spark",
        review_areas_of_interest=[
            {"name": "UDF transpilation", "paths": ["*[Tt]ranspil*"], "keywords": ["transpil"]},
            {"name": "Kubernetes", "paths": ["resource-managers/kubernetes/"]},
        ],
    )

    def _pr(self, project: Project, number: int, files: list[str], **kw: Any) -> PullRequest:
        return PullRequestFactory(
            project=project,
            number=number,
            title=f"[SPARK-{number}] A change",
            body="",
            labels=["SQL"],
            author_association="MEMBER",
            base_branch="master",
            changed_files=files,
            queue="review",
            queues=["review"],
            **kw,
        )

    def test_reports_and_stores_the_areas_a_pr_joined(
        self, client: _Client, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(f"{_CMD}.load_project_configs", lambda _dir: [self._AREAS])
        project = _spark(default_branch="master")
        hit = self._pr(project, 1, ["python/pyspark/sql/transpile.py"])
        miss = self._pr(project, 2, ["docs/index.md"])

        out = _run()

        assert "joined area: UDF transpilation (1): #1" in out
        hit.refresh_from_db()
        miss.refresh_from_db()
        assert [area["name"] for area in hit.areas_of_interest] == ["UDF transpilation"]
        assert miss.areas_of_interest == []
        # The queues did not move; only the area did.
        assert hit.queues == ["review"]
        assert "joined review" not in out

    def test_reports_the_areas_a_pr_left(
        self, client: _Client, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(f"{_CMD}.load_project_configs", lambda _dir: [self._AREAS])
        project = _spark(default_branch="master")
        stale = [{"name": "Shuffle", "why": "changes x", "files": ["x"], "auto_review": False}]
        pr = self._pr(project, 3, ["docs/index.md"], areas_of_interest=stale)

        out = _run()

        assert "left area: Shuffle (1): #3" in out
        pr.refresh_from_db()
        assert pr.areas_of_interest == []

    def test_dry_run_reports_without_storing(
        self, client: _Client, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(f"{_CMD}.load_project_configs", lambda _dir: [self._AREAS])
        project = _spark(default_branch="master")
        pr = self._pr(project, 4, ["resource-managers/kubernetes/core/pom.xml"])

        out = _run("--dry-run")

        assert "area: Kubernetes (1): #4" in out
        pr.refresh_from_db()
        assert pr.areas_of_interest == []
