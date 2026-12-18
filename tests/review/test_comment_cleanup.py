"""Tests for review/comment_cleanup.py — taking a stale CI / fork-setup comment back down."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
from django.utils import timezone

from franktheunicorn.config.models import (
    CIFailureConfig,
    ForkSetupConfig,
    OperatorConfig,
    ProjectConfig,
)
from franktheunicorn.core.models import (
    CIFailureAssessment,
    ForkSetupAssessment,
    Project,
    WorkerCommand,
)
from franktheunicorn.review import ci_failure, comment_cleanup, fork_setup
from franktheunicorn.review.comment_cleanup import (
    candidates,
    checks_reason,
    has_candidates,
    head_moved_reason,
    is_retractable,
    retract,
    retract_superseded,
    stale_reason,
    sweep,
)
from tests.factories import (
    CIFailureAssessmentFactory,
    ForkSetupAssessmentFactory,
    ProjectFactory,
    PullRequestFactory,
)

SETUP = [{"name": "Build", "status": "completed", "conclusion": "action_required"}]
RED = [{"name": "Build", "status": "completed", "conclusion": "failure"}]
GREEN = [{"name": "Build", "status": "completed", "conclusion": "success"}]
RUNNING = [{"name": "Build", "status": "in_progress", "conclusion": None}]


@pytest.fixture
def project(db: Any) -> Project:
    return ProjectFactory(owner="apache", repo="spark")


def _ci_row(project: Project, **kwargs: Any) -> CIFailureAssessment:
    pr = PullRequestFactory(project=project, **{"head_sha": "head1", **kwargs.pop("pr", {})})
    defaults: dict[str, Any] = {
        "status": "classified",
        "disposition": "posted",
        "posted_at": timezone.now(),
        "posted_sha": "head1",
        "forge_comment_id": 55,
        "forge_comment_kind": "issue-comment",
    }
    defaults.update(kwargs)
    return CIFailureAssessmentFactory(pull_request=pr, **defaults)


def _fs_row(project: Project, **kwargs: Any) -> ForkSetupAssessment:
    pr = PullRequestFactory(
        project=project, **{"author": "newbie", "head_sha": "head1", **kwargs.pop("pr", {})}
    )
    defaults: dict[str, Any] = {
        "disposition": "posted",
        "posted_at": timezone.now(),
        "posted_sha": "head1",
        "forge_comment_id": 77,
        "forge_comment_kind": "issue-comment",
    }
    defaults.update(kwargs)
    return ForkSetupAssessmentFactory(pull_request=pr, **defaults)


def _forge(head: str = "head1", checks: Any = RED, state: str = "open") -> MagicMock:
    forge = MagicMock()
    forge.get_pull_request.return_value = {"state": state, "head": {"sha": head}}
    forge.get_commit_checks.return_value = checks
    return forge


def _http_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("DELETE", "https://api.github.test/x")
    return httpx.HTTPStatusError(
        "boom", request=request, response=httpx.Response(status, request=request)
    )


class TestDecision:
    def test_head_moved(self) -> None:
        assert (
            head_moved_reason("aaaaaaa1", "bbbbbbb2") == "new commits pushed (aaaaaaa -> bbbbbbb)"
        )
        assert head_moved_reason("a", "a") == ""
        assert head_moved_reason("", "b") == ""
        assert head_moved_reason("a", "") == ""

    @pytest.mark.parametrize(
        ("checks", "expected"),
        [
            (GREEN, "CI passed"),
            (RED, ""),
            (RUNNING, ""),
            ([], ""),
            (GREEN + RED, ""),
        ],
    )
    def test_ci_failure_comment_goes_when_every_check_passed(
        self, checks: list[dict[str, Any]], expected: str
    ) -> None:
        assert checks_reason("ci-failure", checks) == expected

    @pytest.mark.parametrize(
        ("checks", "gone"),
        [(SETUP, False), (RUNNING, True), (GREEN, True), (RED, True), ([], False)],
    )
    def test_fork_setup_comment_goes_when_no_setup_check_is_left(
        self, checks: list[dict[str, Any]], gone: bool
    ) -> None:
        assert bool(checks_reason("fork-setup", checks)) is gone


@pytest.mark.django_db
class TestRetract:
    def test_deletes_and_records(self, project: Project) -> None:
        row = _ci_row(project)
        forge = MagicMock()
        assert retract(forge, row, "CI passed")
        forge.delete_issue_comment.assert_called_once_with(
            "apache", "spark", row.pull_request.number, 55
        )
        row.refresh_from_db()
        assert row.comment_retracted_at is not None
        assert row.comment_retract_reason == "CI passed"
        assert not is_retractable(row)
        # Already retracted: nothing more is sent.
        assert not retract(forge, row, "again")
        assert forge.delete_issue_comment.call_count == 1

    def test_already_deleted_counts_as_done(self, project: Project) -> None:
        row = _fs_row(project)
        forge = MagicMock()
        forge.delete_issue_comment.side_effect = _http_error(404)
        assert retract(forge, row, "CI passed")
        row.refresh_from_db()
        assert row.comment_retract_reason == "CI passed; it had already been deleted"

    @pytest.mark.parametrize(
        "error", [_http_error(403), RuntimeError("network"), NotImplementedError()]
    )
    def test_a_failed_delete_leaves_the_row_for_next_time(
        self, project: Project, error: Exception
    ) -> None:
        row = _ci_row(project)
        forge = MagicMock()
        forge.delete_issue_comment.side_effect = error
        assert not retract(forge, row, "CI passed")
        row.refresh_from_db()
        assert row.comment_retracted_at is None and is_retractable(row)

    @pytest.mark.parametrize(
        "kwargs",
        [{"forge_comment_id": None}, {"forge_comment_kind": "review"}],
    )
    def test_never_touches_what_it_cannot_delete(
        self, project: Project, kwargs: dict[str, Any]
    ) -> None:
        row = _ci_row(project, **kwargs)
        forge = MagicMock()
        assert not retract(forge, row, "CI passed")
        forge.delete_issue_comment.assert_not_called()

    def test_rows_from_before_the_kind_field_are_issue_comments(self, project: Project) -> None:
        assert is_retractable(_ci_row(project, forge_comment_kind=""))

    def test_superseded_before_a_new_post(self, project: Project) -> None:
        row = _ci_row(project)
        forge = MagicMock()
        assert retract_superseded(forge, row)
        row.refresh_from_db()
        assert row.comment_retract_reason == "superseded by a comment on a newer commit"

    def test_superseded_respects_the_project_setting(self, project: Project) -> None:
        row = _fs_row(project)
        off = ProjectConfig(
            owner="apache", repo="spark", fork_setup=ForkSetupConfig(retract_stale_comment=False)
        )
        forge = MagicMock()
        with patch.object(comment_cleanup, "_project_config", return_value=off):
            assert not retract_superseded(forge, row)
        forge.delete_issue_comment.assert_not_called()

    @pytest.mark.parametrize("module", [ci_failure, fork_setup])
    def test_a_new_post_clears_the_retraction(self, project: Project, module: Any) -> None:
        row = (
            _ci_row(project, disposition="pending")
            if module is ci_failure
            else _fs_row(project, disposition="pending")
        )
        row.comment_retracted_at = timezone.now()
        row.comment_retract_reason = "old"
        row.save()
        module.record_posted(row, "text", 99, "review")
        row.refresh_from_db()
        assert (row.forge_comment_id, row.forge_comment_kind) == (99, "review")
        assert row.comment_retracted_at is None and row.comment_retract_reason == ""


@pytest.mark.django_db
class TestStaleReason:
    def test_new_commit(self, project: Project) -> None:
        forge = _forge(head="head2abcdef")
        assert stale_reason(forge, _ci_row(project)).startswith("new commits pushed")
        forge.get_commit_checks.assert_not_called()

    def test_ci_passed(self, project: Project) -> None:
        forge = _forge(checks=GREEN)
        assert stale_reason(forge, _ci_row(project)) == "CI passed"
        forge.get_commit_checks.assert_called_once_with("apache", "spark", "head1")

    def test_still_red(self, project: Project) -> None:
        assert stale_reason(_forge(checks=RED), _ci_row(project)) == ""

    def test_fork_setup_working(self, project: Project) -> None:
        assert stale_reason(_forge(checks=RUNNING), _fs_row(project)) != ""
        assert stale_reason(_forge(checks=SETUP), _fs_row(project)) == ""

    def test_closed_pr_keeps_its_comment(self, project: Project) -> None:
        assert stale_reason(_forge(head="other", state="closed"), _ci_row(project)) == ""

    def test_unreadable_keeps_the_comment(self, project: Project) -> None:
        forge = _forge()
        forge.get_pull_request.side_effect = RuntimeError
        assert stale_reason(forge, _ci_row(project)) == ""
        forge = _forge()
        forge.get_commit_checks.side_effect = RuntimeError
        assert stale_reason(forge, _ci_row(project)) == ""

    def test_falls_back_to_the_rows_head_without_a_posted_sha(self, project: Project) -> None:
        row = _ci_row(project, posted_sha="")
        assert stale_reason(_forge(head="head2"), row).startswith("new commits pushed")
        row.head_sha = ""
        assert stale_reason(_forge(head="head2"), row) == ""


@pytest.mark.django_db
class TestSweep:
    def test_candidates(self, project: Project) -> None:
        old = _ci_row(project, posted_at=timezone.now() - timedelta(days=2))
        new = _fs_row(project)
        _ci_row(project, forge_comment_id=None)
        _ci_row(project, forge_comment_kind="review")
        _fs_row(project, comment_retracted_at=timezone.now())
        _ci_row(project, pr={"state": "closed"})
        assert [r.pk for r in candidates()] == [old.pk, new.pk]
        assert [type(r) for r in candidates()] == [CIFailureAssessment, ForkSetupAssessment]
        assert has_candidates()

    def test_no_candidates(self, project: Project) -> None:
        _ci_row(project, forge_comment_id=None)
        assert not has_candidates()
        assert candidates() == []

    def test_removes_the_stale_and_keeps_the_rest(self, project: Project) -> None:
        pushed = _ci_row(project)  # head moved on: goes, whatever CI says
        red = _ci_row(project)  # same head, still red: stays
        fixed = _fs_row(project, posted_sha="head3", pr={"head_sha": "head3"})  # build runs

        def pull(owner: str, repo: str, number: int) -> dict[str, Any]:
            heads = {pushed.pull_request.number: "head2", fixed.pull_request.number: "head3"}
            return {"state": "open", "head": {"sha": heads.get(number, "head1")}}

        forge = MagicMock()
        forge.get_pull_request.side_effect = pull
        forge.get_commit_checks.side_effect = lambda o, r, sha: RUNNING if sha == "head3" else RED
        with patch.object(comment_cleanup, "_client_for", return_value=forge):
            result = sweep(OperatorConfig())
        assert (result.looked_at, len(result.removed), result.kept) == (3, 2, 1)
        assert "comment cleanup: 3 posted comment(s) checked, 2 removed" in result.summary()
        for row, retracted in ((pushed, True), (red, False), (fixed, True)):
            row.refresh_from_db()
            assert (row.comment_retracted_at is not None) is retracted
        forge.close.assert_called_once()

    def test_disabled_projects_and_missing_clients(self, project: Project) -> None:
        _ci_row(project)
        off = ProjectConfig(
            owner="apache", repo="spark", ci_failure=CIFailureConfig(retract_stale_comment=False)
        )
        with patch.object(comment_cleanup, "_project_config", return_value=off):
            result = sweep(OperatorConfig())
        assert result.skipped_disabled == 1 and result.looked_at == 0
        assert "left by retract_stale_comment: false" in result.summary()

        with patch.object(comment_cleanup, "_client_for", return_value=None):
            result = sweep(OperatorConfig())
        assert result.no_client == ["apache/spark"]
        assert "no forge client for apache/spark" in result.summary()

    def test_a_delete_that_fails_is_counted(self, project: Project) -> None:
        _ci_row(project)
        forge = _forge(checks=GREEN)
        forge.delete_issue_comment.side_effect = _http_error(500)
        with patch.object(comment_cleanup, "_client_for", return_value=forge):
            result = sweep(OperatorConfig())
        assert result.failed == 1
        assert "could not be removed" in result.summary()

    def test_client_for_uses_the_posting_credential(self) -> None:
        pc = ProjectConfig(owner="apache", repo="spark")
        with (
            patch("franktheunicorn.backends.make_client") as make,
            patch("franktheunicorn.config.resolver.get_forge_entry", return_value="entry"),
        ):
            comment_cleanup._client_for(pc, OperatorConfig())
        make.assert_called_once_with("entry", for_posting=True)
        with patch("franktheunicorn.config.resolver.get_forge_entry", side_effect=KeyError("nope")):
            assert comment_cleanup._client_for(pc, OperatorConfig()) is None


@pytest.mark.django_db
class TestWorker:
    def test_queue_dedups(self, db: Any) -> None:
        from franktheunicorn.security.queue import queue_comment_cleanup

        assert queue_comment_cleanup()
        assert not queue_comment_cleanup()
        assert WorkerCommand.objects.filter(command="retract_stale_comments").count() == 1

    def test_handler_logs_the_summary(self, project: Project) -> None:
        from franktheunicorn.worker.commands import _retract_stale_comments

        _ci_row(project)
        cmd = WorkerCommand.objects.create(command="retract_stale_comments")
        with patch.object(comment_cleanup, "_client_for", return_value=_forge(checks=GREEN)):
            _retract_stale_comments(cmd, OperatorConfig())
        assert "1 removed" in cmd.log

    def test_scheduler(self, project: Project, monkeypatch: pytest.MonkeyPatch) -> None:
        from franktheunicorn.worker import runner

        configs = [ProjectConfig(owner="apache", repo="spark")]
        monkeypatch.setattr(runner, "_last_comment_cleanup", float("-inf"))
        runner._schedule_comment_cleanup(configs)
        # Nothing posted: nothing queued.
        assert not WorkerCommand.objects.filter(command="retract_stale_comments").exists()

        _ci_row(project)
        runner._schedule_comment_cleanup(configs)
        # Inside the interval: not asked again.
        assert not WorkerCommand.objects.filter(command="retract_stale_comments").exists()
        monkeypatch.setattr(runner, "_last_comment_cleanup", float("-inf"))
        runner._schedule_comment_cleanup(configs)
        assert WorkerCommand.objects.filter(command="retract_stale_comments").count() == 1

        monkeypatch.setattr(runner, "_last_comment_cleanup", float("-inf"))
        WorkerCommand.objects.all().delete()
        off = ProjectConfig(
            owner="apache",
            repo="spark",
            ci_failure=CIFailureConfig(retract_stale_comment=False),
            fork_setup=ForkSetupConfig(retract_stale_comment=False),
        )
        runner._schedule_comment_cleanup([off])
        assert not WorkerCommand.objects.exists()
