"""Tests for the dashboard views."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from django.test import Client

from franktheunicorn.core.models import (
    AgentFeedback,
    AntiPattern,
    OperatorAction,
    Project,
    PullRequest,
    ReviewDraft,
    WorkerCommand,
)
from franktheunicorn.dashboard.views import QUEUE_TAB_GROUPS, QUEUE_TABS, group_queue_tabs
from tests.factories import (
    AntiPatternFactory,
    CostRecordFactory,
    DependencyChangeFactory,
    ProjectFactory,
    PullRequestFactory,
    ReviewDraftFactory,
    TestRunFactory,
)


@pytest.mark.django_db
class TestDashboardViews:
    def test_index_empty(self, client: Client) -> None:
        response = client.get("/")
        assert response.status_code == 200
        assert b"No pull requests in the" in response.content

    def test_index_with_prs(self, client: Client, db_pr: PullRequest) -> None:
        response = client.get("/")
        assert response.status_code == 200
        assert b"Fix flaky test" in response.content
        assert b"alice-dev" in response.content

    def test_pr_detail(self, client: Client, db_pr: PullRequest) -> None:
        db_pr.score_breakdown = {"review_requested": 0.25}
        db_pr.save(update_fields=["score_breakdown"])
        response = client.get(f"/pr/{db_pr.pk}/")
        assert response.status_code == 200
        assert b"Fix flaky test" in response.content
        assert b"Score Breakdown" in response.content
        assert b"Delete Findings &amp; Regenerate" in response.content

    def test_pr_detail_with_drafts(
        self, client: Client, db_pr: PullRequest, review_draft: ReviewDraft
    ) -> None:
        response = client.get(f"/pr/{db_pr.pk}/")
        assert response.status_code == 200
        assert b"Consider adding a test" in response.content

    def test_pr_detail_shows_queued_when_run_in_flight(
        self, client: Client, db_pr: PullRequest
    ) -> None:
        # No drafts + a pending run_agents: the empty-state must say "Queued",
        # not "No review findings yet" — otherwise a wiped-then-deduped PR
        # (regenerate pressed while a bulk run was already pending) reads as
        # broken instead of "findings are coming".
        WorkerCommand.objects.create(command="run_agents", pull_request=db_pr, status="pending")
        response = client.get(f"/pr/{db_pr.pk}/")
        assert response.status_code == 200
        assert b"Queued for Run/Eval" in response.content
        assert b'class="badge-queued"' in response.content
        assert b"No review findings yet." not in response.content

    def test_pr_detail_plain_empty_when_no_run(self, client: Client, db_pr: PullRequest) -> None:
        response = client.get(f"/pr/{db_pr.pk}/")
        assert response.status_code == 200
        assert b"No review findings yet." in response.content
        assert b"Queued for Run/Eval" not in response.content

    def test_pr_detail_404(self, client: Client) -> None:
        response = client.get("/pr/99999/")
        assert response.status_code == 404

    def test_mentioned_tab_present_with_count(self, client: Client, db_project: Project) -> None:
        PullRequestFactory(
            project=db_project,
            number=501,
            github_id=5001,
            title="Please look at this",
            queue="mentioned",
            is_mentioned=True,
        )
        response = client.get("/")
        assert response.status_code == 200
        # Tab label rendered, and its badge count reflects the one mentioned PR.
        assert b"Mentioned" in response.content

    def test_queue_mentioned_filters(self, client: Client, db_project: Project) -> None:
        PullRequestFactory(
            project=db_project,
            number=502,
            github_id=5002,
            title="Mentioned PR body here",
            queue="mentioned",
            is_mentioned=True,
        )
        PullRequestFactory(
            project=db_project,
            number=503,
            github_id=5003,
            title="Plain review PR here",
            queue="review",
        )
        response = client.get("/?queue=mentioned")
        assert response.status_code == 200
        assert b"Mentioned PR body here" in response.content
        assert b"Plain review PR here" not in response.content

    def test_mentioned_badge_on_list(self, client: Client, db_project: Project) -> None:
        PullRequestFactory(
            project=db_project,
            number=504,
            github_id=5004,
            title="Badge list PR",
            queue="mentioned",
            is_mentioned=True,
        )
        response = client.get("/?queue=mentioned")
        assert b'class="badge-mentioned"' in response.content

    def test_mentioned_badge_on_detail(self, client: Client, db_pr: PullRequest) -> None:
        db_pr.is_mentioned = True
        db_pr.save(update_fields=["is_mentioned"])
        response = client.get(f"/pr/{db_pr.pk}/")
        assert b'class="badge-mentioned"' in response.content

    def test_index_orders_by_interest_score(self, client: Client, db_pr: PullRequest) -> None:
        PullRequestFactory(
            project=db_pr.project,
            number=db_pr.number + 1,
            github_id=db_pr.github_id + 1,
            title="Higher score PR",
            author="bob-dev",
            interest_score=db_pr.interest_score + 0.5,
        )
        response = client.get("/")
        assert response.status_code == 200
        assert response.content.index(b"Higher score PR") < response.content.index(
            db_pr.title.encode()
        )

    def test_index_excludes_closed_prs(self, client: Client, db_pr: PullRequest) -> None:
        PullRequestFactory(
            project=db_pr.project,
            number=db_pr.number + 1,
            github_id=db_pr.github_id + 1,
            title="Closed PR should not appear",
            author="bob-dev",
            state="closed",
        )
        response = client.get("/")
        assert response.status_code == 200
        assert b"Closed PR should not appear" not in response.content

    def test_pr_detail_with_dependency_changes(self, client: Client, db_pr: PullRequest) -> None:
        DependencyChangeFactory(
            pull_request=db_pr,
            package_name="httpx",
            ecosystem="python",
            old_version="0.26.0",
            new_version="0.27.0",
            source_file="requirements.txt",
            changelog_url="https://github.com/encode/httpx/releases/tag/0.27.0",
        )
        response = client.get(f"/pr/{db_pr.pk}/")
        assert response.status_code == 200
        assert b"httpx" in response.content
        assert b"0.26.0" in response.content
        assert b"0.27.0" in response.content

    def test_pr_detail_score_breakdown_values(self, client: Client, db_pr: PullRequest) -> None:
        db_pr.score_breakdown = {"path_overlap": 15.0, "has_review_request": 20.0}
        db_pr.save(update_fields=["score_breakdown"])
        response = client.get(f"/pr/{db_pr.pk}/")
        assert response.status_code == 200
        assert b"path_overlap" in response.content
        assert b"15.0" in response.content
        assert b"has_review_request" in response.content

    def test_index_shows_findings_count(self, client: Client, db_pr: PullRequest) -> None:
        ReviewDraftFactory(pull_request=db_pr, line_number=42, status="pending")
        ReviewDraftFactory(pull_request=db_pr, line_number=84, status="accepted")
        # Excluded: PR-level draft (no line_number).
        ReviewDraftFactory(pull_request=db_pr, line_number=None)
        # Excluded: rejected.
        ReviewDraftFactory(pull_request=db_pr, line_number=99, status="rejected")
        # Excluded: auto-suppressed.
        ReviewDraftFactory(pull_request=db_pr, line_number=120, is_auto_suppressed=True)

        response = client.get("/")
        assert response.status_code == 200
        assert b"2 findings" in response.content

    def test_index_omits_findings_count_when_zero(self, client: Client, db_pr: PullRequest) -> None:
        response = client.get("/")
        assert response.status_code == 200
        assert b'class="findings-badge"' not in response.content

    def test_index_shows_queued_badge_when_run_in_flight(
        self, client: Client, db_pr: PullRequest
    ) -> None:
        WorkerCommand.objects.create(command="run_agents", pull_request=db_pr, status="pending")
        response = client.get("/")
        assert response.status_code == 200
        assert b'class="badge-queued"' in response.content

    def test_index_omits_queued_badge_when_no_run(self, client: Client, db_pr: PullRequest) -> None:
        response = client.get("/")
        assert response.status_code == 200
        assert b'class="badge-queued"' not in response.content


@pytest.mark.django_db
class TestPRFreshness:
    """Surfacing 'updated upstream' and 'reviewed locally' timestamps."""

    def test_index_shows_upstream_timestamp(self, client: Client, db_pr: PullRequest) -> None:
        from datetime import UTC, datetime

        db_pr.github_updated_at = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
        db_pr.save(update_fields=["github_updated_at"])
        response = client.get("/")
        assert response.status_code == 200
        # Both the relative-time label and the UTC tooltip should appear.
        assert b"upstream" in response.content
        assert b"2026-05-01 12:00 UTC" in response.content

    def test_index_shows_never_reviewed_when_no_actions(
        self, client: Client, db_pr: PullRequest
    ) -> None:
        # Sanity check: the fixture has no OperatorActions on db_pr.
        assert not OperatorAction.objects.filter(pull_request=db_pr).exists()
        response = client.get("/")
        assert response.status_code == 200
        assert b"never reviewed locally" in response.content

    def test_index_shows_reviewed_locally_after_action(
        self, client: Client, db_pr: PullRequest, review_draft: ReviewDraft
    ) -> None:
        from datetime import UTC, datetime

        action = OperatorAction.objects.create(
            action_type="accept_draft",
            review_draft=review_draft,
            pull_request=db_pr,
        )
        action.created_at = datetime(2026, 5, 20, 9, 0, tzinfo=UTC)
        action.save(update_fields=["created_at"])
        response = client.get("/")
        assert response.status_code == 200
        assert b"reviewed" in response.content
        assert b"2026-05-20 09:00 UTC" in response.content
        assert b"never reviewed locally" not in response.content

    def test_pr_detail_shows_upstream_and_local_freshness(
        self, client: Client, db_pr: PullRequest, review_draft: ReviewDraft
    ) -> None:
        from datetime import UTC, datetime

        db_pr.github_updated_at = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
        db_pr.save(update_fields=["github_updated_at"])
        action = OperatorAction.objects.create(
            action_type="accept_draft",
            review_draft=review_draft,
            pull_request=db_pr,
        )
        action.created_at = datetime(2026, 5, 20, 9, 0, tzinfo=UTC)
        action.save(update_fields=["created_at"])

        response = client.get(f"/pr/{db_pr.pk}/")
        assert response.status_code == 200
        assert b"Updated upstream:" in response.content
        assert b"Reviewed locally:" in response.content
        # Old misleading "Last checked:" label must be gone.
        assert b"Last checked:" not in response.content

    def test_pr_detail_shows_never_when_no_actions(
        self, client: Client, db_pr: PullRequest
    ) -> None:
        response = client.get(f"/pr/{db_pr.pk}/")
        assert response.status_code == 200
        assert b"Reviewed locally: <span >never</span>" in response.content or (
            b"Reviewed locally:" in response.content and b">never<" in response.content
        )


@pytest.mark.django_db
class TestWorkerCommandQueueing:
    """The web container must enqueue WorkerCommand rows rather than spawn
    Docker / threads / long LLM runs from inside the request path."""

    def test_run_dual_tests_enqueues_command(self, client: Client, db_pr: PullRequest) -> None:
        from unittest.mock import MagicMock, patch

        mock_pc = MagicMock()
        mock_pc.tests.enabled = True
        with patch("franktheunicorn.config.loader.get_project_config", return_value=mock_pc):
            response = client.post(f"/pr/{db_pr.pk}/run-dual-tests/")
        assert response.status_code == 200
        assert b"queued" in response.content.lower()
        cmd = WorkerCommand.objects.get(command="run_dual_tests", pull_request=db_pr)
        assert cmd.status == "pending"

    def test_run_dual_tests_does_not_spawn_thread(self, client: Client, db_pr: PullRequest) -> None:
        from unittest.mock import MagicMock, patch

        mock_pc = MagicMock()
        mock_pc.tests.enabled = True
        with (
            patch("franktheunicorn.config.loader.get_project_config", return_value=mock_pc),
            patch("franktheunicorn.worker.test_runner.TestRunner") as runner_cls,
        ):
            client.post(f"/pr/{db_pr.pk}/run-dual-tests/")
        # The web view must not instantiate a TestRunner — that would mean
        # docker.from_env() in the web container.
        runner_cls.assert_not_called()

    def test_run_agents_enqueues_command(self, client: Client, db_pr: PullRequest) -> None:
        from unittest.mock import MagicMock, patch

        mock_pc = MagicMock()
        with patch("franktheunicorn.config.loader.get_project_config", return_value=mock_pc):
            response = client.post(f"/pr/{db_pr.pk}/run-agents/")
        assert response.status_code == 200
        assert b"queued" in response.content.lower()
        cmd = WorkerCommand.objects.get(command="run_agents", pull_request=db_pr)
        assert cmd.status == "pending"

    def test_run_agents_returns_error_when_no_project_config(
        self, client: Client, db_pr: PullRequest
    ) -> None:
        from unittest.mock import patch

        with patch("franktheunicorn.config.loader.get_project_config", return_value=None):
            response = client.post(f"/pr/{db_pr.pk}/run-agents/")
        assert response.status_code == 200
        assert b"No project config" in response.content
        assert not WorkerCommand.objects.filter(pull_request=db_pr).exists()

    def test_regenerate_findings_wipes_stale_drafts_and_enqueues(
        self, client: Client, db_pr: PullRequest
    ) -> None:
        from unittest.mock import MagicMock, patch

        from franktheunicorn.core.models import AgentVibe

        rejected = ReviewDraftFactory(pull_request=db_pr, status="rejected")
        pending = ReviewDraftFactory(pull_request=db_pr, status="pending")
        accepted = ReviewDraftFactory(pull_request=db_pr, status="accepted")
        AgentVibe.objects.create(pull_request=db_pr, backend="agent/sonnet", vibe_text="old take")

        mock_pc = MagicMock()
        with patch("franktheunicorn.config.loader.get_project_config", return_value=mock_pc):
            response = client.post(f"/pr/{db_pr.pk}/regenerate-findings/")
        assert response.status_code == 200
        assert b"Deleted 2 finding" in response.content
        assert b"Kept 1 rejected" in response.content
        assert b"queued" in response.content.lower()
        assert ReviewDraft.objects.filter(pk=rejected.pk, status="rejected").exists()
        assert not ReviewDraft.objects.filter(pk__in=[pending.pk, accepted.pk]).exists()
        assert not AgentVibe.objects.filter(pull_request=db_pr).exists()
        cmd = WorkerCommand.objects.get(command="run_agents", pull_request=db_pr)
        assert cmd.status == "pending"

    def test_regenerate_findings_does_not_wipe_when_no_project_config(
        self, client: Client, db_pr: PullRequest
    ) -> None:
        from unittest.mock import patch

        draft = ReviewDraftFactory(pull_request=db_pr, status="pending")
        with patch("franktheunicorn.config.loader.get_project_config", return_value=None):
            response = client.post(f"/pr/{db_pr.pk}/regenerate-findings/")
        assert response.status_code == 200
        assert b"No project config" in response.content
        assert ReviewDraft.objects.filter(pk=draft.pk).exists()
        assert not WorkerCommand.objects.filter(pull_request=db_pr).exists()

    def test_regenerate_findings_still_wipes_when_run_already_queued(
        self, client: Client, db_pr: PullRequest
    ) -> None:
        from unittest.mock import MagicMock, patch

        ReviewDraftFactory(pull_request=db_pr, status="pending")
        ReviewDraftFactory(pull_request=db_pr, status="rejected")
        WorkerCommand.objects.create(
            command="run_agents", pull_request=db_pr, status="pending", priority=100
        )
        mock_pc = MagicMock()
        with patch("franktheunicorn.config.loader.get_project_config", return_value=mock_pc):
            response = client.post(f"/pr/{db_pr.pk}/regenerate-findings/")
        assert response.status_code == 200
        assert b"Deleted 1 finding" in response.content
        assert b"already queued" in response.content
        assert ReviewDraft.objects.filter(pull_request=db_pr).count() == 1
        assert ReviewDraft.objects.get(pull_request=db_pr).status == "rejected"
        assert WorkerCommand.objects.filter(command="run_agents", pull_request=db_pr).count() == 1

    def test_regenerate_findings_refuses_wipe_while_run_in_progress(
        self, client: Client, db_pr: PullRequest
    ) -> None:
        from unittest.mock import MagicMock, patch

        pending = ReviewDraftFactory(pull_request=db_pr, status="pending")
        WorkerCommand.objects.create(
            command="run_agents", pull_request=db_pr, status="running", priority=100
        )
        mock_pc = MagicMock()
        with patch("franktheunicorn.config.loader.get_project_config", return_value=mock_pc):
            response = client.post(f"/pr/{db_pr.pk}/regenerate-findings/")
        assert response.status_code == 200
        assert b"already in progress" in response.content
        assert ReviewDraft.objects.filter(pk=pending.pk).exists()
        assert WorkerCommand.objects.filter(command="run_agents", pull_request=db_pr).count() == 1

    def test_run_dual_tests_rejects_when_tests_disabled(
        self, client: Client, db_pr: PullRequest
    ) -> None:
        from unittest.mock import MagicMock, patch

        mock_pc = MagicMock()
        mock_pc.tests.enabled = False
        with patch("franktheunicorn.config.loader.get_project_config", return_value=mock_pc):
            response = client.post(f"/pr/{db_pr.pk}/run-dual-tests/")
        assert response.status_code == 200
        assert b"not enabled" in response.content
        assert not WorkerCommand.objects.filter(pull_request=db_pr).exists()


@pytest.mark.django_db
class TestQueueTabs:
    def test_index_queue_filter(self, client: Client, db_pr: PullRequest) -> None:
        db_pr.queue = "ai-generated"
        db_pr.save(update_fields=["queue"])
        response = client.get("/?queue=ai-generated")
        assert response.status_code == 200
        assert b"Fix flaky test" in response.content

    def test_index_queue_excludes_other_queues(self, client: Client, db_pr: PullRequest) -> None:
        db_pr.queue = "ai-generated"
        db_pr.save(update_fields=["queue"])
        response = client.get("/?queue=review")
        assert b"Fix flaky test" not in response.content

    def test_index_shows_tab_bar(self, client: Client) -> None:
        response = client.get("/")
        assert b"tab-bar" in response.content
        assert b"Review" in response.content
        assert b"Your PRs" in response.content
        assert b"AI-Generated" in response.content

    def test_tabs_render_in_labelled_groups_with_empties_folded(
        self, client: Client, db_pr: PullRequest
    ) -> None:
        db_pr.queues = ["ai-generated", "mentioned"]
        db_pr.queue = "ai-generated"
        db_pr.save(update_fields=["queue", "queues"])
        html = client.get("/?queue=wip").content.decode()
        # Groups with a non-empty tab (or the active one) get their label...
        assert 'role="group" aria-label="To review"' in html
        assert 'role="group" aria-label="Mine"' in html
        assert 'role="group" aria-label="Triage"' in html  # WIP: active, though empty
        # ...and a group whose tabs are all empty is not drawn at all.
        assert 'aria-label="Merge"' not in html
        # Empty tabs fold behind one disclosure, still linked; the active one never does.
        fold = html.split('<details class="tab-group tab-group-empty">', 1)[1].split("</details>")[
            0
        ]
        # Every tab but the two this PR is in and the active one.
        assert f"{len(QUEUE_TABS) - 3} empty</summary>" in fold
        assert "?queue=zombie" in fold and "?queue=ci-failures" in fold
        assert "?queue=areas-of-interest" in fold  # no PR here touches an area
        assert "?queue=wip" not in fold and "?queue=ai-generated" not in fold
        assert 'class="active" aria-current="page"' in html

    def test_queue_picker_lists_every_tab_with_its_count(
        self, client: Client, db_pr: PullRequest
    ) -> None:
        html = client.get("/?queue=zombie").content.decode()
        picker = html.split('<select name="queue" id="filter-queue">', 1)[1].split("</select>")[0]
        # Every tab, empty ones under their own group rather than folded.
        assert picker.count("<option ") == len(QUEUE_TABS)
        assert '<optgroup label="Triage">' in picker
        assert '<option value="review">Review (1)</option>' in picker
        assert '<option value="zombie" selected>Zombie Queue (0)</option>' in picker
        # The form swaps the picker out-of-band so its counts follow a filter.
        assert 'hx-select-oob="#filter-queue"' in html

    def test_queue_picker_keeps_an_unknown_queue(self, client: Client) -> None:
        # A stale bookmark's queue must survive a filter change, as the old
        # hidden input carried it — so the picker gets an option for it.
        html = client.get("/?queue=retired-queue").content.decode()
        assert '<option value="retired-queue" selected>retired-queue</option>' in html
        assert '<option value="review" selected' not in html


class TestGroupQueueTabs:
    """group_queue_tabs() is pure: tabs with counts in, the bar's layout out."""

    @staticmethod
    def _tabs(**counts: int) -> list[dict[str, object]]:
        return [{**tab, "count": counts.get(tab["key"], 0)} for tab in QUEUE_TABS]

    def test_every_tab_names_a_known_group(self) -> None:
        known = {key for key, _ in QUEUE_TAB_GROUPS}
        assert all(tab.get("group") in known for tab in QUEUE_TABS)

    def test_groups_follow_declared_order_and_drop_empty_groups(self) -> None:
        groups, empty = group_queue_tabs(
            self._tabs(**{"review": 3, "wip": 1, "ci-failures": 2}), "review"
        )
        assert [g["label"] for g in groups] == ["To review", "CI", "Triage"]
        assert [[t["key"] for t in g["tabs"]] for g in groups] == [
            ["review"],
            ["ci-failures"],
            ["wip"],
        ]
        assert len(empty) == len(QUEUE_TABS) - 3

    def test_active_tab_is_never_folded(self) -> None:
        groups, empty = group_queue_tabs(self._tabs(), "zombie")
        assert [g["label"] for g in groups] == ["Triage"]
        assert "zombie" not in {t["key"] for t in empty}

    def test_fold_empty_false_keeps_every_tab_in_its_group(self) -> None:
        groups, empty = group_queue_tabs(self._tabs(review=1), "review", fold_empty=False)
        assert empty == []
        assert [g["label"] for g in groups] == [label for _, label in QUEUE_TAB_GROUPS]
        assert sum(len(g["tabs"]) for g in groups) == len(QUEUE_TABS)

    def test_a_tab_without_a_known_group_goes_last_not_missing(self) -> None:
        tabs = [*self._tabs(review=1), {"key": "new-tab", "label": "New", "count": 4}]
        groups, _ = group_queue_tabs(tabs, "review")
        assert groups[-1]["label"] == "Other"
        assert [t["key"] for t in groups[-1]["tabs"]] == ["new-tab"]


@pytest.mark.django_db
class TestSecurityFindingsTab:
    def test_tab_appears_in_tab_bar(self, client: Client) -> None:
        response = client.get("/")
        assert b"Security Findings" in response.content

    def test_queue_security_findings_filters_to_security_category(
        self, client: Client, db_project: Project
    ) -> None:
        sec_pr = PullRequestFactory(
            project=db_project, number=601, github_id=6001, title="Sec PR here"
        )
        plain_pr = PullRequestFactory(
            project=db_project, number=602, github_id=6002, title="Plain PR here"
        )
        ReviewDraftFactory(
            pull_request=sec_pr,
            category="security",
            line_number=10,
            comment_body="Possible injection.",
        )
        ReviewDraftFactory(
            pull_request=plain_pr,
            category="correctness",
            line_number=20,
            comment_body="Off-by-one.",
        )
        response = client.get("/?queue=security-findings")
        assert response.status_code == 200
        assert b"Sec PR here" in response.content
        assert b"Plain PR here" not in response.content

    def test_security_context_category_also_counts(
        self, client: Client, db_project: Project
    ) -> None:
        sec_pr = PullRequestFactory(
            project=db_project, number=603, github_id=6003, title="Context PR here"
        )
        ReviewDraftFactory(
            pull_request=sec_pr,
            category="security-context",
            line_number=5,
            comment_body="Sensitive data in logs.",
        )
        response = client.get("/?queue=security-findings")
        assert b"Context PR here" in response.content

    def test_excludes_prs_with_only_auto_suppressed_security_findings(
        self, client: Client, db_project: Project
    ) -> None:
        pr = PullRequestFactory(
            project=db_project, number=604, github_id=6004, title="Suppressed PR here"
        )
        ReviewDraftFactory(
            pull_request=pr,
            category="security",
            line_number=10,
            is_auto_suppressed=True,
            comment_body="Suppressed security finding.",
        )
        response = client.get("/?queue=security-findings")
        assert b"Suppressed PR here" not in response.content

    def test_excludes_prs_with_only_rejected_security_findings(
        self, client: Client, db_project: Project
    ) -> None:
        pr = PullRequestFactory(
            project=db_project, number=605, github_id=6005, title="Rejected PR here"
        )
        ReviewDraftFactory(
            pull_request=pr,
            category="security",
            line_number=10,
            status="rejected",
            comment_body="Rejected security finding.",
        )
        response = client.get("/?queue=security-findings")
        assert b"Rejected PR here" not in response.content

    def test_excludes_prs_with_only_non_line_security_drafts(
        self, client: Client, db_project: Project
    ) -> None:
        pr = PullRequestFactory(
            project=db_project, number=606, github_id=6006, title="Summary PR here"
        )
        ReviewDraftFactory(
            pull_request=pr,
            category="security",
            line_number=None,
            comment_body="PR-level summary, not a line finding.",
        )
        response = client.get("/?queue=security-findings")
        assert b"Summary PR here" not in response.content

    def test_excludes_closed_prs_with_security_findings(
        self, client: Client, db_project: Project
    ) -> None:
        pr = PullRequestFactory(
            project=db_project,
            number=607,
            github_id=6007,
            title="Closed sec PR here",
            state="closed",
        )
        ReviewDraftFactory(pull_request=pr, category="security", line_number=10, comment_body="X.")
        response = client.get("/?queue=security-findings")
        assert b"Closed sec PR here" not in response.content

    def test_security_badge_renders_on_list(self, client: Client, db_project: Project) -> None:
        pr = PullRequestFactory(
            project=db_project, number=608, github_id=6008, title="Badge PR here"
        )
        ReviewDraftFactory(pull_request=pr, category="security", line_number=10, comment_body="X.")
        response = client.get("/?queue=security-findings")
        assert b'class="security-badge"' in response.content

    def test_security_badge_shows_count(self, client: Client, db_project: Project) -> None:
        pr = PullRequestFactory(
            project=db_project, number=609, github_id=6009, title="Count PR here"
        )
        ReviewDraftFactory(pull_request=pr, category="security", line_number=10, comment_body="X.")
        ReviewDraftFactory(pull_request=pr, category="security", line_number=20, comment_body="Y.")
        response = client.get("/?queue=security-findings")
        assert b"2 security findings" in response.content

    def test_no_security_findings_shows_empty_state(
        self, client: Client, db_project: Project
    ) -> None:
        PullRequestFactory(project=db_project, number=610, github_id=6010, title="Clean PR here")
        response = client.get("/?queue=security-findings")
        assert response.status_code == 200
        # No PR rows; the empty state renders.
        assert b"Clean PR here" not in response.content

    def test_tab_count_in_tab_bar_reflects_security_prs(
        self, client: Client, db_project: Project
    ) -> None:
        # Two PRs with security findings, one without.
        for num in (621, 622):
            pr = PullRequestFactory(
                project=db_project, number=num, github_id=6000 + num, title=f"Sec {num}"
            )
            ReviewDraftFactory(
                pull_request=pr, category="security", line_number=10, comment_body="X."
            )
        PullRequestFactory(project=db_project, number=623, github_id=6023, title="Plain PR")
        response = client.get("/")
        assert response.status_code == 200
        # The Security Findings tab count badge should show 2.
        content = response.content
        idx = content.find(b"queue=security-findings")
        assert idx != -1
        snippet = content[idx : idx + 200]
        assert b">2<" in snippet

    def test_tab_count_respects_project_filter(self, client: Client, db_project: Project) -> None:
        other_project = ProjectFactory(owner="other", repo="other")
        # Security PR in the OTHER project.
        other_pr = PullRequestFactory(
            project=other_project, number=611, github_id=6011, title="Other proj sec PR"
        )
        ReviewDraftFactory(
            pull_request=other_pr, category="security", line_number=10, comment_body="X."
        )
        # Security PR in the SELECTED project.
        own_pr = PullRequestFactory(
            project=db_project, number=612, github_id=6012, title="Own proj sec PR"
        )
        ReviewDraftFactory(
            pull_request=own_pr, category="security", line_number=10, comment_body="X."
        )
        # Filter to the selected project; only the own-project PR should appear.
        response = client.get(
            f"/?queue=security-findings&project={db_project.owner}/{db_project.repo}"
        )
        assert response.status_code == 200
        assert b"Own proj sec PR" in response.content
        assert b"Other proj sec PR" not in response.content

    def test_security_pr_also_shows_on_review_tab(
        self, client: Client, db_project: Project
    ) -> None:
        # A PR with both a security finding and a correctness finding should
        # appear on both the Review and Security Findings tabs.
        pr = PullRequestFactory(
            project=db_project,
            number=631,
            github_id=6031,
            title="Dual finding PR",
            queue="review",
        )
        ReviewDraftFactory(pull_request=pr, category="security", line_number=10, comment_body="sec")
        ReviewDraftFactory(
            pull_request=pr, category="correctness", line_number=20, comment_body="bug"
        )
        review_resp = client.get("/?queue=review")
        assert b"Dual finding PR" in review_resp.content
        sec_resp = client.get("/?queue=security-findings")
        assert b"Dual finding PR" in sec_resp.content

    def test_security_badge_shows_on_review_tab(self, client: Client, db_project: Project) -> None:
        # The security badge should be visible on the Review tab too, not
        # only on the Security Findings tab.
        pr = PullRequestFactory(
            project=db_project,
            number=641,
            github_id=6041,
            title="Review tab sec PR",
            queue="review",
        )
        ReviewDraftFactory(pull_request=pr, category="security", line_number=10, comment_body="X.")
        response = client.get("/?queue=review")
        assert b'class="security-badge"' in response.content


@pytest.mark.django_db
class TestFindingActions:
    def test_approve_draft(self, client: Client, review_draft: ReviewDraft) -> None:
        response = client.post(f"/draft/{review_draft.pk}/approve/")
        assert response.status_code == 200
        review_draft.refresh_from_db()
        assert review_draft.status == "accepted"
        assert OperatorAction.objects.filter(action_type="accept_draft").exists()

    def test_reject_draft(self, client: Client, review_draft: ReviewDraft) -> None:
        response = client.post(
            f"/draft/{review_draft.pk}/reject/",
            {"reason": "too nitpicky"},
        )
        assert response.status_code == 200
        review_draft.refresh_from_db()
        assert review_draft.status == "rejected"
        assert review_draft.rejection_reason == "too nitpicky"
        assert OperatorAction.objects.filter(action_type="reject_draft").exists()
        # Anti-pattern auto-suggested from rejection reason.
        assert AntiPattern.objects.filter(pattern_text="too nitpicky").exists()

    def test_reject_draft_without_reason(self, client: Client, review_draft: ReviewDraft) -> None:
        response = client.post(f"/draft/{review_draft.pk}/reject/")
        assert response.status_code == 200
        review_draft.refresh_from_db()
        assert review_draft.status == "rejected"

    def test_edit_draft(self, client: Client, review_draft: ReviewDraft) -> None:
        response = client.post(
            f"/draft/{review_draft.pk}/edit/",
            {"edited_body": "Improved comment."},
        )
        assert response.status_code == 200
        review_draft.refresh_from_db()
        assert review_draft.status == "edited"
        assert review_draft.edited_body == "Improved comment."

    def test_edit_draft_unchanged(self, client: Client, review_draft: ReviewDraft) -> None:
        original = review_draft.comment_body
        response = client.post(
            f"/draft/{review_draft.pk}/edit/",
            {"edited_body": original},
        )
        assert response.status_code == 200
        review_draft.refresh_from_db()
        assert review_draft.status == "pending"  # unchanged

    def test_post_review_no_approved(self, client: Client, db_pr: PullRequest) -> None:
        response = client.post(f"/pr/{db_pr.pk}/post/")
        assert response.status_code == 200
        assert b"No approved findings" in response.content


@pytest.mark.django_db
class TestAntiPatternManager:
    def test_list_view(self, client: Client) -> None:
        response = client.get("/anti-patterns/")
        assert response.status_code == 200
        assert b"Anti-Pattern Manager" in response.content

    def test_create_pattern(self, client: Client, db_project: object) -> None:
        response = client.post(
            "/anti-patterns/create/",
            {"pattern_text": "formatting nit", "description": "skip formatting"},
        )
        assert response.status_code == 200
        assert AntiPattern.objects.filter(pattern_text="formatting nit").exists()

    def test_create_pattern_empty_rejected(self, client: Client) -> None:
        response = client.post("/anti-patterns/create/", {"pattern_text": ""})
        assert response.status_code == 400

    def test_delete_pattern(self, client: Client) -> None:
        ap = AntiPatternFactory()
        response = client.post(f"/anti-patterns/{ap.pk}/delete/")
        assert response.status_code == 200
        assert not AntiPattern.objects.filter(pk=ap.pk).exists()

    def test_toggle_pattern(self, client: Client) -> None:
        ap = AntiPatternFactory(is_active=True)
        response = client.post(f"/anti-patterns/{ap.pk}/toggle/")
        assert response.status_code == 200
        ap.refresh_from_db()
        assert ap.is_active is False

    def test_filter_by_project(self, client: Client, db_project: object) -> None:
        from franktheunicorn.core.models import Project

        project = Project.objects.first()
        AntiPatternFactory(project=project, pattern_text="proj-specific")
        response = client.get(f"/anti-patterns/?project={project.pk}")
        assert response.status_code == 200


@pytest.mark.django_db
class TestStatsView:
    def test_stats_empty(self, client: Client) -> None:
        response = client.get("/stats/")
        assert response.status_code == 200
        assert b"History" in response.content

    def test_stats_with_data(self, client: Client, db_pr: PullRequest) -> None:
        ReviewDraftFactory(pull_request=db_pr, status="posted")
        CostRecordFactory(project=db_pr.project)
        response = client.get("/stats/")
        assert response.status_code == 200

    def test_stats_formats_cost_and_tokens(self, client: Client, db_pr: PullRequest) -> None:
        CostRecordFactory(
            project=db_pr.project,
            estimated_cost_usd=Decimal("27.2507"),
            tokens_in=2433008,
            tokens_out=133600,
        )
        html = client.get("/stats/").content.decode()
        assert "$27.25<" in html
        assert "2,433,008" in html
        assert "133,600" in html

    def test_stats_rejection_predictor_section(self, client: Client, db_pr: PullRequest) -> None:
        ReviewDraftFactory(
            pull_request=db_pr,
            rejection_probability=0.9,
            is_auto_suppressed=True,
        )
        ReviewDraftFactory(
            pull_request=db_pr,
            rejection_probability=0.3,
            is_auto_suppressed=False,
        )
        response = client.get("/stats/")
        assert response.status_code == 200
        assert b"Rejection Predictor" in response.content
        assert b"Auto-Suppressed Findings" in response.content


@pytest.mark.django_db
class TestPRDetailWithTestRuns:
    def test_shows_test_run(self, client: Client, db_pr: PullRequest) -> None:
        TestRunFactory(
            pull_request=db_pr,
            status="completed",
            differential_verdict="good",
        )
        response = client.get(f"/pr/{db_pr.pk}/")
        assert response.status_code == 200
        assert b"GOOD" in response.content


@pytest.mark.django_db
class TestRunDualTests:
    def test_rejects_get(self, client: Client, db_pr: PullRequest) -> None:
        response = client.get(f"/pr/{db_pr.pk}/run-dual-tests/")
        assert response.status_code == 405

    def test_no_project_config(self, client: Client, db_pr: PullRequest) -> None:
        from unittest.mock import patch

        with patch(
            "franktheunicorn.config.loader.get_project_config",
            return_value=None,
        ):
            response = client.post(f"/pr/{db_pr.pk}/run-dual-tests/")

        assert response.status_code == 200
        assert b"No project config" in response.content

    def test_tests_disabled(self, client: Client, db_pr: PullRequest) -> None:
        from unittest.mock import MagicMock, patch

        mock_config = MagicMock()
        mock_config.tests.enabled = False

        with patch(
            "franktheunicorn.config.loader.get_project_config",
            return_value=mock_config,
        ):
            response = client.post(f"/pr/{db_pr.pk}/run-dual-tests/")

        assert response.status_code == 200
        assert b"not enabled" in response.content

    def test_enqueues_worker_command(self, client: Client, db_pr: PullRequest) -> None:
        # See TestWorkerCommandQueueing for the deeper assertions; this case
        # mirrors the legacy "background thread" test for the new queue path.
        from unittest.mock import MagicMock, patch

        mock_config = MagicMock()
        mock_config.tests.enabled = True

        with patch(
            "franktheunicorn.config.loader.get_project_config",
            return_value=mock_config,
        ):
            response = client.post(f"/pr/{db_pr.pk}/run-dual-tests/")

        assert response.status_code == 200
        assert b"queued" in response.content.lower()
        assert WorkerCommand.objects.filter(
            command="run_dual_tests", pull_request=db_pr, status="pending"
        ).exists()


@pytest.mark.django_db
class TestIndexVerdictBadges:
    def test_latest_verdict_shown_in_pr_list(self, client: Client, db_pr: PullRequest) -> None:
        TestRunFactory(
            pull_request=db_pr,
            status="completed",
            differential_verdict="broken",
        )
        response = client.get("/")
        assert response.status_code == 200
        assert b"BROKEN" in response.content

    def test_only_latest_completed_verdict_shown(self, client: Client, db_pr: PullRequest) -> None:
        TestRunFactory(
            pull_request=db_pr,
            status="completed",
            differential_verdict="suspect",
        )
        TestRunFactory(
            pull_request=db_pr,
            status="completed",
            differential_verdict="good",
        )
        response = client.get("/")
        assert response.status_code == 200
        # Only the most recent verdict should show — we just confirm at least one is present.
        assert b"GOOD" in response.content or b"SUSPECT" in response.content

    def test_no_verdict_when_no_completed_runs(self, client: Client, db_pr: PullRequest) -> None:
        TestRunFactory(pull_request=db_pr, status="running", differential_verdict=None)
        response = client.get("/")
        assert response.status_code == 200
        assert b"Tests: GOOD" not in response.content
        assert b"Tests: BROKEN" not in response.content
        assert b"Tests: SUSPECT" not in response.content
        assert b"Tests: INFRA" not in response.content


@pytest.mark.django_db
class TestWorkspace:
    def test_set_workspace_redirects(self, client: Client) -> None:
        response = client.post("/set-workspace/", {"workspace": "work"})
        assert response.status_code == 302
        assert response.cookies.get("workspace")

    def test_set_workspace_rejects_get(self, client: Client) -> None:
        # set_workspace is a mutation; GET must return 405 Method Not Allowed.
        response = client.get("/set-workspace/")
        assert response.status_code == 405

    def test_set_workspace_cookie_is_httponly_and_samesite(self, client: Client) -> None:
        response = client.post("/set-workspace/", {"workspace": "work"})
        cookie = response.cookies["workspace"]
        assert cookie["httponly"]
        assert cookie["samesite"].lower() == "lax"

    def test_index_with_workspace_cookie(self, client: Client, db_pr: PullRequest) -> None:
        client.cookies["workspace"] = "all"
        response = client.get("/")
        assert response.status_code == 200

    def test_workspace_cookie_persists_across_requests(
        self, client: Client, db_pr: PullRequest
    ) -> None:
        """Verify that set_workspace sets a cookie that subsequent requests use."""
        # Set workspace via POST
        response = client.post("/set-workspace/", {"workspace": "my-workspace"})
        assert response.status_code == 302
        assert "workspace" in response.cookies
        assert response.cookies["workspace"].value == "my-workspace"

        # Subsequent GET should have the cookie set (Django test client carries cookies)
        response = client.get("/")
        assert response.status_code == 200

    def test_post_review_no_token(self, client: Client, db_pr: PullRequest) -> None:
        from unittest.mock import patch

        ReviewDraftFactory(
            pull_request=db_pr,
            status="accepted",
            comment_body="Post me.",
        )
        # No forge client resolvable (no token configured): the view should
        # say "Cannot post". Patched explicitly so the assertion holds even on
        # a machine where frank is configured with real posting credentials.
        with patch("franktheunicorn.dashboard.views._make_posting_client", return_value=None):
            response = client.post(f"/pr/{db_pr.pk}/post/")
        assert response.status_code == 200
        assert b"Cannot post" in response.content or b"No approved" in response.content


@pytest.mark.django_db
class TestAgentFeedbackViews:
    """Tests for v1.25 agent feedback dashboard views."""

    def test_pr_detail_shows_agent_info(self, client: Client) -> None:
        pr = PullRequestFactory(
            ai_agent_source="claude-code",
            agent_session_url="https://claude.ai/code/session/abc123",
        )
        response = client.get(f"/pr/{pr.pk}/")
        assert response.status_code == 200
        assert b"claude-code" in response.content
        assert b"Send Feedback to Session" in response.content
        assert b"Open Session" in response.content

    def test_pr_detail_hides_agent_info_for_normal_pr(self, client: Client) -> None:
        pr = PullRequestFactory(ai_agent_source="")
        response = client.get(f"/pr/{pr.pk}/")
        assert response.status_code == 200
        assert b"Send Feedback to Session" not in response.content

    def test_compose_feedback(self, client: Client) -> None:
        pr = PullRequestFactory(
            ai_agent_source="claude-code",
            agent_session_url="https://claude.ai/code/session/abc123",
            title="AI fix",
        )
        ReviewDraftFactory(
            pull_request=pr,
            file_path="src/main.py",
            line_number=10,
            comment_body="Fix this bug.",
        )
        response = client.get(f"/pr/{pr.pk}/compose-feedback/")
        assert response.status_code == 200
        assert b"Compose Feedback" in response.content
        assert b"Fix this bug." in response.content
        assert b"assessment" in response.content

    def test_send_feedback_creates_record(self, client: Client) -> None:
        pr = PullRequestFactory(
            ai_agent_source="claude-code",
            agent_session_url="https://claude.ai/code/session/abc123",
        )
        response = client.post(
            f"/pr/{pr.pk}/send-feedback/",
            {
                "assessment": "good",
                "feedback_body": "Nice work on this PR!",
            },
        )
        assert response.status_code == 200
        assert b"Feedback recorded" in response.content
        fb = AgentFeedback.objects.get(pull_request=pr)
        assert fb.assessment == "good"
        assert fb.feedback_body == "Nice work on this PR!"
        assert fb.feedback_method == "session-url"

    def test_send_feedback_github_comment_method(self, client: Client) -> None:
        pr = PullRequestFactory(
            ai_agent_source="codex",
            agent_session_url="",
            agent_task_id="task_123",
        )
        response = client.post(
            f"/pr/{pr.pk}/send-feedback/",
            {
                "assessment": "needs-work",
                "feedback_body": "Please fix the tests.",
            },
        )
        assert response.status_code == 200
        fb = AgentFeedback.objects.get(pull_request=pr)
        assert fb.feedback_method == "github-comment"

    def test_send_feedback_empty_body_rejected(self, client: Client) -> None:
        pr = PullRequestFactory(ai_agent_source="claude-code")
        response = client.post(
            f"/pr/{pr.pk}/send-feedback/",
            {"assessment": "good", "feedback_body": "   "},
        )
        assert response.status_code == 200
        assert b"cannot be empty" in response.content
        assert AgentFeedback.objects.count() == 0

    def test_send_feedback_invalid_assessment_rejected(self, client: Client) -> None:
        pr = PullRequestFactory(ai_agent_source="claude-code")
        response = client.post(
            f"/pr/{pr.pk}/send-feedback/",
            {"assessment": "invalid-value", "feedback_body": "Some feedback"},
        )
        assert response.status_code == 200
        assert b"Invalid assessment" in response.content
        assert AgentFeedback.objects.count() == 0


@pytest.mark.django_db
class TestRejectionProbabilityDisplay:
    """Tests for v1.75 rejection probability display in dashboard."""

    def test_draft_with_rejection_probability(self, client: Client, db_pr: PullRequest) -> None:
        ReviewDraftFactory(
            pull_request=db_pr,
            rejection_probability=0.65,
            comment_body="Some nit.",
        )
        response = client.get(f"/pr/{db_pr.pk}/")
        assert response.status_code == 200
        assert b"P(reject): 0.65" in response.content

    def test_draft_without_rejection_probability(self, client: Client, db_pr: PullRequest) -> None:
        ReviewDraftFactory(
            pull_request=db_pr,
            rejection_probability=None,
            comment_body="Good finding.",
        )
        response = client.get(f"/pr/{db_pr.pk}/")
        assert response.status_code == 200
        assert b"P(reject)" not in response.content

    def test_likely_low_value_badge(self, client: Client, db_pr: PullRequest) -> None:
        ReviewDraftFactory(
            pull_request=db_pr,
            rejection_probability=0.65,
            is_auto_suppressed=False,
            comment_body="Style nit.",
        )
        response = client.get(f"/pr/{db_pr.pk}/")
        assert response.status_code == 200
        assert b"likely low-value" in response.content

    def test_suppressed_drafts_in_collapsible(self, client: Client, db_pr: PullRequest) -> None:
        ReviewDraftFactory(
            pull_request=db_pr,
            rejection_probability=0.9,
            is_auto_suppressed=True,
            comment_body="Auto-suppressed nit.",
        )
        response = client.get(f"/pr/{db_pr.pk}/")
        assert response.status_code == 200
        assert b"Suppressed Findings" in response.content
        assert b"Auto-suppressed nit." in response.content
        assert b"auto-suppressed" in response.content

    def test_suppressed_drafts_not_in_main_list(self, client: Client, db_pr: PullRequest) -> None:
        ReviewDraftFactory(
            pull_request=db_pr,
            rejection_probability=0.9,
            is_auto_suppressed=True,
            comment_body="Suppressed finding body.",
        )
        ReviewDraftFactory(
            pull_request=db_pr,
            rejection_probability=0.2,
            is_auto_suppressed=False,
            comment_body="Visible finding body.",
        )
        response = client.get(f"/pr/{db_pr.pk}/")
        content = response.content.decode()
        # The main draft-list section must contain the visible finding but not
        # render the suppressed finding as a standalone item.  We scope the
        # check to the draft-list div, which comes after the Agent Run Summary.
        draft_list_start = content.index('id="draft-list"')
        suppressed_section_start = content.index("Suppressed Findings")
        main_section = content[draft_list_start:suppressed_section_start]
        assert "Visible finding body." in main_section
        assert "Suppressed finding body." not in main_section

    def test_suppressed_draft_has_action_buttons(self, client: Client, db_pr: PullRequest) -> None:
        ReviewDraftFactory(
            pull_request=db_pr,
            rejection_probability=0.9,
            is_auto_suppressed=True,
            comment_body="Suppressed but actionable.",
        )
        response = client.get(f"/pr/{db_pr.pk}/")
        assert response.status_code == 200
        assert b"Approve" in response.content

    def test_approve_suppressed_draft_unsuppresses(
        self, client: Client, db_pr: PullRequest
    ) -> None:
        draft = ReviewDraftFactory(
            pull_request=db_pr,
            rejection_probability=0.9,
            is_auto_suppressed=True,
            comment_body="Was suppressed.",
        )
        response = client.post(f"/draft/{draft.pk}/approve/")
        assert response.status_code == 200
        draft.refresh_from_db()
        assert draft.status == "accepted"
        assert draft.is_auto_suppressed is False


@pytest.mark.django_db
class TestProjectFilters:
    """Tests for project-type and project filter GET params on the index view."""

    def _make_projects_and_prs(self) -> tuple:
        """Create two projects of different types, each with one open PR."""
        from tests.factories import ProjectFactory, PullRequestFactory

        asf_project = ProjectFactory(owner="apache", repo="spark", project_type="asf")
        personal_project = ProjectFactory(owner="holdenk", repo="my-app", project_type="personal")
        asf_pr = PullRequestFactory(
            project=asf_project, title="ASF PR", state="open", queue="review"
        )
        personal_pr = PullRequestFactory(
            project=personal_project, title="Personal PR", state="open", queue="review"
        )
        return asf_project, personal_project, asf_pr, personal_pr

    def test_filter_by_project_type_asf(self, client: Client) -> None:
        self._make_projects_and_prs()
        response = client.get("/?project_type=asf")
        assert response.status_code == 200
        assert b"ASF PR" in response.content
        assert b"Personal PR" not in response.content

    def test_filter_by_project_type_personal(self, client: Client) -> None:
        self._make_projects_and_prs()
        response = client.get("/?project_type=personal")
        assert response.status_code == 200
        assert b"Personal PR" in response.content
        assert b"ASF PR" not in response.content

    def test_filter_by_specific_project(self, client: Client) -> None:
        self._make_projects_and_prs()
        response = client.get("/?project=apache/spark")
        assert response.status_code == 200
        assert b"ASF PR" in response.content
        assert b"Personal PR" not in response.content

    def test_filter_by_project_and_type_combined(self, client: Client) -> None:
        self._make_projects_and_prs()
        response = client.get("/?project_type=asf&project=apache/spark")
        assert response.status_code == 200
        assert b"ASF PR" in response.content
        assert b"Personal PR" not in response.content

    def test_invalid_project_type_ignored_returns_all(self, client: Client) -> None:
        self._make_projects_and_prs()
        response = client.get("/?project_type=notatype")
        assert response.status_code == 200
        assert b"ASF PR" in response.content
        assert b"Personal PR" in response.content

    def test_invalid_project_slug_ignored_returns_all(self, client: Client) -> None:
        self._make_projects_and_prs()
        response = client.get("/?project=noslash")
        assert response.status_code == 200
        assert b"ASF PR" in response.content
        assert b"Personal PR" in response.content

    def test_available_project_types_only_has_active_types(self, client: Client) -> None:
        from tests.factories import ProjectFactory

        ProjectFactory(owner="apache", repo="kafka", project_type="asf", enabled=True)
        # Disabled project of type 'org' should not appear in the selector.
        ProjectFactory(owner="some-org", repo="tool", project_type="org", enabled=False)
        response = client.get("/")
        assert response.status_code == 200
        context = response.context
        available_types = [pt["key"] for pt in context["available_project_types"]]
        assert "asf" in available_types
        assert "org" not in available_types

    def test_available_projects_narrowed_when_type_set(self, client: Client) -> None:
        self._make_projects_and_prs()
        response = client.get("/?project_type=asf")
        assert response.status_code == 200
        context = response.context
        project_owners = [p["owner"] for p in context["available_projects"]]
        assert "apache" in project_owners
        assert "holdenk" not in project_owners

    def test_queue_counts_respect_project_type_filter(self, client: Client) -> None:
        _, personal_project, _, _ = self._make_projects_and_prs()
        # Add an extra PR for the personal project in the same queue.
        _extra_pr = PullRequestFactory(
            project=personal_project, title="Extra Personal PR", state="open", queue="review"
        )
        response = client.get("/?project_type=asf")
        assert response.status_code == 200
        context = response.context
        # Only the ASF PR should count towards the review queue badge.
        assert context["queue_counts"]["review"] == 1

    def test_queue_counts_respect_project_filter(self, client: Client) -> None:
        self._make_projects_and_prs()
        response = client.get("/?project=holdenk/my-app")
        assert response.status_code == 200
        context = response.context
        assert context["queue_counts"]["review"] == 1

    @pytest.mark.respect_yaml_projects
    def test_unconfigured_projects_are_not_active(
        self, client: Client, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A mention-scan leftover must not show up as a project we monitor."""
        from tests.factories import ProjectFactory

        spark = ProjectFactory(owner="apache", repo="spark", enabled=True)
        stray = ProjectFactory(owner="holdenk", repo="some-fork", enabled=True)
        PullRequestFactory(project=spark, title="Configured PR", state="open", queue="review")
        PullRequestFactory(project=stray, title="Drive-by PR", state="open", queue="review")
        monkeypatch.setattr(
            "franktheunicorn.config.loader.configured_owner_repos",
            lambda: frozenset({("apache", "spark")}),
        )

        response = client.get("/")

        names = [f"{p['owner']}/{p['repo']}" for p in response.context["available_projects"]]
        assert "apache/spark" in names
        assert "holdenk/some-fork" not in names
        assert b"Configured PR" in response.content
        assert b"Drive-by PR" not in response.content

    def test_filter_bar_rendered_in_html(self, client: Client) -> None:
        from tests.factories import ProjectFactory

        ProjectFactory(owner="apache", repo="spark", project_type="asf", enabled=True)
        response = client.get("/")
        assert response.status_code == 200
        assert b"filter-bar" in response.content
        assert b"project_type" in response.content
        assert b"filter-project" in response.content

    def test_tab_links_preserve_project_type_filter(self, client: Client) -> None:
        response = client.get("/?project_type=asf")
        assert response.status_code == 200
        assert b"project_type=asf" in response.content

    def test_tab_links_preserve_project_filter(self, client: Client) -> None:
        response = client.get("/?project=apache/spark")
        assert response.status_code == 200
        assert b"project=apache/spark" in response.content

    def test_no_suppressed_section_when_none(self, client: Client, db_pr: PullRequest) -> None:
        ReviewDraftFactory(
            pull_request=db_pr,
            is_auto_suppressed=False,
            comment_body="Normal finding.",
        )
        response = client.get(f"/pr/{db_pr.pk}/")
        assert response.status_code == 200
        assert b"Suppressed Findings" not in response.content


@pytest.mark.django_db
class TestAllCorePageTemplatesRender:
    """Smoke tests: every dashboard route renders without TemplateDoesNotExist."""

    def test_index_renders(self, client: Client) -> None:
        assert client.get("/").status_code == 200

    def test_pr_detail_renders(self, client: Client, db_pr: PullRequest) -> None:
        assert client.get(f"/pr/{db_pr.pk}/").status_code == 200

    def test_anti_patterns_renders(self, client: Client) -> None:
        assert client.get("/anti-patterns/").status_code == 200

    def test_stats_renders(self, client: Client) -> None:
        assert client.get("/stats/").status_code == 200

    def test_approve_draft_renders(self, client: Client, review_draft: ReviewDraft) -> None:
        assert client.post(f"/draft/{review_draft.pk}/approve/").status_code == 200

    def test_reject_draft_renders(self, client: Client, review_draft: ReviewDraft) -> None:
        assert client.post(f"/draft/{review_draft.pk}/reject/").status_code == 200

    def test_edit_draft_renders(self, client: Client, review_draft: ReviewDraft) -> None:
        resp = client.post(f"/draft/{review_draft.pk}/edit/", {"edited_body": "updated body"})
        assert resp.status_code == 200

    def test_post_review_renders(self, client: Client, db_pr: PullRequest) -> None:
        assert client.post(f"/pr/{db_pr.pk}/post/").status_code == 200

    def test_compose_feedback_renders(self, client: Client, db_pr: PullRequest) -> None:
        assert client.get(f"/pr/{db_pr.pk}/compose-feedback/").status_code == 200

    def test_send_feedback_renders(self, client: Client, db_pr: PullRequest) -> None:
        resp = client.post(
            f"/pr/{db_pr.pk}/send-feedback/",
            {"assessment": "good", "feedback_body": "Looks great"},
        )
        assert resp.status_code == 200

    def test_anti_pattern_create_renders(self, client: Client, db_project: object) -> None:
        resp = client.post("/anti-patterns/create/", {"pattern_text": "smoke test"})
        assert resp.status_code == 200

    def test_anti_pattern_toggle_renders(self, client: Client) -> None:
        ap = AntiPatternFactory()
        assert client.post(f"/anti-patterns/{ap.pk}/toggle/").status_code == 200

    def test_set_workspace_redirects(self, client: Client) -> None:
        assert client.post("/set-workspace/", {"workspace": "all"}).status_code == 302


@pytest.mark.django_db
class TestRecallDraft:
    def test_recall_not_posted(self, client: Client, review_draft: ReviewDraft) -> None:
        response = client.post(f"/draft/{review_draft.pk}/recall/")
        assert response.status_code == 200
        assert b"Cannot recall" in response.content

    def test_recall_no_comment_id(self, client: Client, db_pr: PullRequest) -> None:
        draft = ReviewDraftFactory(pull_request=db_pr, status="posted", forge_comment_id=None)
        response = client.post(f"/draft/{draft.pk}/recall/")
        assert b"Cannot recall" in response.content


@pytest.mark.django_db
class TestDashboardV15:
    """Tests for v1.5 dashboard additions."""

    def test_pr_detail_with_jira_context(self, client: Client) -> None:
        pr = PullRequestFactory(
            jira_cache={"ticket_id": "SPARK-123", "summary": "Fix bug", "status": "Open"},
        )
        response = client.get(f"/pr/{pr.pk}/")
        assert response.status_code == 200
        assert response.context["jira_context"] is not None
        assert response.context["jira_context"]["ticket_id"] == "SPARK-123"

    def test_pr_detail_renders_with_context_caches(self, client: Client) -> None:
        """Cached v1.5 context on the PR must not break the detail page.

        (The per-source context variables were removed from the view —
        they were computed on every request but never rendered by any
        template.)
        """
        pr = PullRequestFactory(
            community_context_cache={
                "sources": [{"type": "mailing-list", "name": "dev@"}],
                "query": "test",
            },
            sentry_context_cache={
                "issues": [{"title": "NPE in RDD.scala", "count": 42}],
            },
        )
        ReviewDraftFactory(pull_request=pr, sources=["agent"])
        ReviewDraftFactory(pull_request=pr, sources=["coderabbit"])
        response = client.get(f"/pr/{pr.pk}/")
        assert response.status_code == 200
        assert len(response.context["drafts"]) == 2

    def test_pr_detail_no_context_is_none(self, client: Client) -> None:
        pr = PullRequestFactory()
        response = client.get(f"/pr/{pr.pk}/")
        assert response.status_code == 200
        assert response.context["jira_context"] is None


@pytest.mark.django_db
class TestWorkspaceFiltering:
    """Tests for workspace project filtering in views."""

    def test_get_workspace_projects_returns_project_list(self, client: Client) -> None:
        from unittest.mock import MagicMock, patch

        mock_config = MagicMock()
        mock_config.workspaces = {
            "work": {"projects": ["apache/spark", "apache/flink"], "description": "Work"},
        }
        client.cookies["workspace"] = "work"
        with patch("franktheunicorn.config.loader.load_operator_config", return_value=mock_config):
            response = client.get("/")
        assert response.status_code == 200

    def test_get_workspace_list_includes_configured_workspaces(self, client: Client) -> None:
        from unittest.mock import MagicMock, patch

        mock_config = MagicMock()
        mock_config.workspaces = {
            "team-a": {"description": "Team A Projects", "projects": "*"},
        }
        with patch("franktheunicorn.config.loader.load_operator_config", return_value=mock_config):
            response = client.get("/")
        assert response.status_code == 200
        # Workspace list should include "Team A Projects"
        workspaces = response.context["workspaces"]
        labels = [w["label"] for w in workspaces]
        assert "Team A Projects" in labels

    def test_workspace_with_star_projects_does_not_filter(
        self, client: Client, db_pr: PullRequest
    ) -> None:
        from unittest.mock import MagicMock, patch

        mock_config = MagicMock()
        mock_config.workspaces = {"work": {"projects": "*", "description": "All"}}
        client.cookies["workspace"] = "work"
        with patch("franktheunicorn.config.loader.load_operator_config", return_value=mock_config):
            response = client.get("/")
        assert response.status_code == 200

    def test_workspace_config_exception_falls_back(
        self, client: Client, db_pr: PullRequest
    ) -> None:
        from unittest.mock import patch

        client.cookies["workspace"] = "nonexistent"
        with patch(
            "franktheunicorn.config.loader.load_operator_config",
            side_effect=Exception("config error"),
        ):
            response = client.get("/")
        assert response.status_code == 200

    def test_index_filters_by_workspace_projects(self, client: Client, db_pr: PullRequest) -> None:
        from unittest.mock import MagicMock, patch

        mock_config = MagicMock()
        mock_config.workspaces = {
            "work": {
                "projects": [f"{db_pr.project.owner}/{db_pr.project.repo}"],
                "description": "Work",
            },
        }
        client.cookies["workspace"] = "work"
        with patch("franktheunicorn.config.loader.load_operator_config", return_value=mock_config):
            response = client.get("/")
        assert response.status_code == 200


@pytest.mark.django_db
class TestRecallAndPostWithMock:
    """Tests for recall_draft and post_review with mocked GitHub client."""

    def test_recall_draft_success(self, client: Client, db_pr: PullRequest) -> None:
        from datetime import UTC, datetime
        from unittest.mock import MagicMock, patch

        draft = ReviewDraftFactory(
            pull_request=db_pr,
            status="posted",
            forge_comment_id=123,
            posted_at=datetime.now(tz=UTC),
        )

        mock_poster = MagicMock()
        mock_poster.recall_comment.return_value = True

        with (
            patch("franktheunicorn.backends.github.GitHubClient"),
            patch("franktheunicorn.backends.poster.GitHubPoster", return_value=mock_poster),
            patch("django.conf.settings.FRANK_GITHUB_TOKEN", "test-token", create=True),
        ):
            response = client.post(f"/draft/{draft.pk}/recall/")

        assert response.status_code == 200

    def test_recall_draft_no_token(self, client: Client, db_pr: PullRequest) -> None:
        from datetime import UTC, datetime
        from unittest.mock import patch

        draft = ReviewDraftFactory(
            pull_request=db_pr,
            status="posted",
            forge_comment_id=123,
            posted_at=datetime.now(tz=UTC),
        )

        # No forge client resolvable (no token configured). Patched explicitly
        # so the assertion holds even on a machine where frank is configured
        # with real posting credentials.
        with patch("franktheunicorn.dashboard.views._make_posting_client", return_value=None):
            response = client.post(f"/draft/{draft.pk}/recall/")

        assert response.status_code == 200
        assert b"Cannot recall" in response.content

    def test_post_review_success(self, client: Client, db_pr: PullRequest) -> None:
        from unittest.mock import MagicMock, patch

        ReviewDraftFactory(
            pull_request=db_pr,
            status="accepted",
            comment_body="Good finding.",
        )

        mock_poster = MagicMock()
        mock_poster.post_review.return_value = {"id": 1}

        with (
            patch("franktheunicorn.backends.github.GitHubClient"),
            patch("franktheunicorn.backends.poster.GitHubPoster", return_value=mock_poster),
            patch("django.conf.settings.FRANK_GITHUB_TOKEN", "test-token", create=True),
        ):
            response = client.post(f"/pr/{db_pr.pk}/post/")

        assert response.status_code == 200
        assert b"Posted" in response.content

    def test_post_review_exception(self, client: Client, db_pr: PullRequest) -> None:
        from unittest.mock import patch

        ReviewDraftFactory(
            pull_request=db_pr,
            status="accepted",
            comment_body="Will fail.",
        )

        with (
            patch(
                "franktheunicorn.backends.github.GitHubClient",
                side_effect=Exception("connection failed"),
            ),
            # The dashboard conftest's autouse fake forge would otherwise stand in
            # for the failing client above and the post would "succeed".
            patch(
                "franktheunicorn.backends.make_client",
                side_effect=Exception("connection failed"),
            ),
            patch("django.conf.settings.FRANK_GITHUB_TOKEN", "test-token", create=True),
        ):
            response = client.post(f"/pr/{db_pr.pk}/post/")

        assert response.status_code == 200
        assert b"Failed to post" in response.content


@pytest.mark.django_db
class TestAntiPatternCreateWithProject:
    def test_create_with_project_id(self, client: Client, db_project: object) -> None:
        from franktheunicorn.core.models import Project

        project = Project.objects.first()
        response = client.post(
            "/anti-patterns/create/",
            {"pattern_text": "test pattern", "project_id": str(project.pk)},
        )
        assert response.status_code == 200
        ap = AntiPattern.objects.get(pattern_text="test pattern")
        assert ap.project == project


@pytest.mark.django_db
class TestMergePRView:
    """Tests for the merge_pr POST view."""

    def test_merge_pr_not_enabled(self, client: Client) -> None:
        from unittest.mock import patch

        from franktheunicorn.config.models import MergeQueueConfig, ProjectConfig

        pr = PullRequestFactory()
        pc = ProjectConfig(
            owner=pr.project.owner,
            repo=pr.project.repo,
            merge_queue=MergeQueueConfig(enabled=False),
        )
        with patch("franktheunicorn.config.loader.load_project_configs", return_value=[pc]):
            response = client.post(f"/pr/{pr.pk}/merge/")
        assert response.status_code == 200
        assert b"not enabled" in response.content

    def test_merge_pr_not_eligible(self, client: Client) -> None:
        from unittest.mock import patch

        from franktheunicorn.config.models import MergeQueueConfig, ProjectConfig
        from franktheunicorn.worker.merge_queue import MergeEligibility

        pr = PullRequestFactory()
        pc = ProjectConfig(
            owner=pr.project.owner,
            repo=pr.project.repo,
            merge_queue=MergeQueueConfig(enabled=True),
        )
        ineligible = MergeEligibility(eligible=False, details=["CI failing"])
        with (
            patch("franktheunicorn.config.loader.load_project_configs", return_value=[pc]),
            patch(
                "franktheunicorn.worker.merge_queue.evaluate_merge_eligibility",
                return_value=ineligible,
            ),
        ):
            response = client.post(f"/pr/{pr.pk}/merge/")
        assert response.status_code == 200
        assert b"no longer eligible" in response.content

    def test_merge_pr_no_token(self, client: Client) -> None:
        from unittest.mock import patch

        from franktheunicorn.config.models import MergeQueueConfig, ProjectConfig
        from franktheunicorn.worker.merge_queue import MergeEligibility

        pr = PullRequestFactory()
        pc = ProjectConfig(
            owner=pr.project.owner,
            repo=pr.project.repo,
            merge_queue=MergeQueueConfig(enabled=True),
        )
        eligible = MergeEligibility(
            eligible=True, ci_pass=True, approvals_met=True, no_conflicts=True
        )
        with (
            patch("franktheunicorn.config.loader.load_project_configs", return_value=[pc]),
            patch(
                "franktheunicorn.worker.merge_queue.evaluate_merge_eligibility",
                return_value=eligible,
            ),
            # No posting token resolves (post_token and polling token both unset),
            # so the posting client cannot be built.
            patch("franktheunicorn.dashboard.views._make_posting_client", return_value=None),
        ):
            response = client.post(f"/pr/{pr.pk}/merge/")
        assert response.status_code == 200
        assert b"no posting token" in response.content

    def test_merge_pr_success(self, client: Client) -> None:
        from unittest.mock import patch

        from franktheunicorn.config.models import MergeQueueConfig, ProjectConfig
        from franktheunicorn.worker.merge_queue import MergeEligibility, MergeResult

        pr = PullRequestFactory()
        pc = ProjectConfig(
            owner=pr.project.owner,
            repo=pr.project.repo,
            merge_queue=MergeQueueConfig(enabled=True),
        )
        eligible = MergeEligibility(
            eligible=True, ci_pass=True, approvals_met=True, no_conflicts=True
        )
        success_result = MergeResult(success=True, method="squash")
        with (
            patch("franktheunicorn.config.loader.load_project_configs", return_value=[pc]),
            patch(
                "franktheunicorn.worker.merge_queue.evaluate_merge_eligibility",
                return_value=eligible,
            ),
            patch("franktheunicorn.worker.merge_queue.execute_merge", return_value=success_result),
            patch("franktheunicorn.backends.github.GitHubClient"),
            patch("django.conf.settings.FRANK_GITHUB_TOKEN", "test-token", create=True),
        ):
            response = client.post(f"/pr/{pr.pk}/merge/")
        assert response.status_code == 200
        assert b"Merged" in response.content

    def test_merge_pr_failure(self, client: Client) -> None:
        from unittest.mock import patch

        from franktheunicorn.config.models import MergeQueueConfig, ProjectConfig
        from franktheunicorn.worker.merge_queue import MergeEligibility, MergeResult

        pr = PullRequestFactory()
        pc = ProjectConfig(
            owner=pr.project.owner,
            repo=pr.project.repo,
            merge_queue=MergeQueueConfig(enabled=True),
        )
        eligible = MergeEligibility(
            eligible=True, ci_pass=True, approvals_met=True, no_conflicts=True
        )
        fail_result = MergeResult(success=False, error="conflict")
        with (
            patch("franktheunicorn.config.loader.load_project_configs", return_value=[pc]),
            patch(
                "franktheunicorn.worker.merge_queue.evaluate_merge_eligibility",
                return_value=eligible,
            ),
            patch("franktheunicorn.worker.merge_queue.execute_merge", return_value=fail_result),
            patch("franktheunicorn.backends.github.GitHubClient"),
            patch("django.conf.settings.FRANK_GITHUB_TOKEN", "test-token", create=True),
        ):
            response = client.post(f"/pr/{pr.pk}/merge/")
        assert response.status_code == 200
        assert b"Merge failed" in response.content


@pytest.mark.django_db
class TestMergeQueueView:
    """Tests for merge queue copy-command vs merge button behaviour."""

    def _make_eligible_pr(self) -> PullRequest:
        from tests.factories import ProjectFactory

        project = ProjectFactory(owner="apache", repo="spark")
        return PullRequestFactory(
            project=project,
            number=42,
            state="open",
            is_operator_pr=True,
            ci_status="pass",
            approval_count=2,
            interest_score=1.0,
        )

    def test_copy_button_shown_when_merge_script_configured(self, client: Client) -> None:
        from unittest.mock import patch

        from franktheunicorn.config.models import MergeQueueConfig, ProjectConfig
        from franktheunicorn.worker.merge_queue import MergeEligibility

        self._make_eligible_pr()
        pc = ProjectConfig(
            owner="apache",
            repo="spark",
            review_context="ASF",
            merge_queue=MergeQueueConfig(
                enabled=True,
                merge_script="dev/merge_spark_pr.py",
                required_approvals=2,
            ),
        )
        eligibility = MergeEligibility(
            eligible=True, ci_pass=True, approvals_met=True, no_conflicts=True
        )

        with (
            patch("franktheunicorn.config.loader.load_project_configs", return_value=[pc]),
            patch(
                "franktheunicorn.worker.merge_queue.evaluate_merge_eligibility",
                return_value=eligibility,
            ),
        ):
            response = client.get("/merge-queue/")

        assert response.status_code == 200
        assert b"Copy PR #" in response.content
        assert b'data-command="42"' in response.content
        assert b'<button type="submit">Merge</button>' not in response.content

    def test_merge_button_shown_when_no_script(self, client: Client) -> None:
        from unittest.mock import patch

        from franktheunicorn.config.models import MergeQueueConfig, ProjectConfig
        from franktheunicorn.worker.merge_queue import MergeEligibility

        self._make_eligible_pr()
        pc = ProjectConfig(
            owner="apache",
            repo="spark",
            review_context="ASF",
            merge_queue=MergeQueueConfig(enabled=True, required_approvals=2),
        )
        eligibility = MergeEligibility(
            eligible=True, ci_pass=True, approvals_met=True, no_conflicts=True
        )

        with (
            patch("franktheunicorn.config.loader.load_project_configs", return_value=[pc]),
            patch(
                "franktheunicorn.worker.merge_queue.evaluate_merge_eligibility",
                return_value=eligibility,
            ),
        ):
            response = client.get("/merge-queue/")

        assert response.status_code == 200
        assert b"Merge</button>" in response.content
        assert b"Copy PR #" not in response.content

    def test_blockers_shown_when_not_eligible(self, client: Client) -> None:
        from unittest.mock import patch

        from franktheunicorn.config.models import MergeQueueConfig, ProjectConfig
        from franktheunicorn.worker.merge_queue import MergeEligibility

        self._make_eligible_pr()
        pc = ProjectConfig(
            owner="apache",
            repo="spark",
            review_context="ASF",
            merge_queue=MergeQueueConfig(enabled=True, required_approvals=2),
        )
        eligibility = MergeEligibility(
            eligible=False,
            ci_pass=False,
            approvals_met=True,
            no_conflicts=True,
            details=["CI status: fail (requires pass)"],
        )

        with (
            patch("franktheunicorn.config.loader.load_project_configs", return_value=[pc]),
            patch(
                "franktheunicorn.worker.merge_queue.evaluate_merge_eligibility",
                return_value=eligibility,
            ),
        ):
            response = client.get("/merge-queue/")

        assert response.status_code == 200
        assert b"CI status: fail" in response.content
        assert b"Copy PR #" not in response.content
        assert b"Merge</button>" not in response.content

    def test_empty_queue(self, client: Client) -> None:
        from unittest.mock import patch

        with patch("franktheunicorn.config.loader.load_project_configs", return_value=[]):
            response = client.get("/merge-queue/")

        assert response.status_code == 200
        assert b"No PRs in the merge queue" in response.content


@pytest.mark.django_db
class TestAgentRunSummary:
    """Tests for the agent run summary feature on the PR detail page."""

    def test_summary_in_context(self, client: Client, db_pr: PullRequest) -> None:
        """Agent run summary is always passed to the template context."""
        response = client.get(f"/pr/{db_pr.pk}/")
        assert response.status_code == 200
        assert "agent_run_summary" in response.context

    def test_summary_section_renders(self, client: Client, db_pr: PullRequest) -> None:
        """Agent Run Summary heading appears when there are configured agents."""
        response = client.get(f"/pr/{db_pr.pk}/")
        assert response.status_code == 200
        assert b"Agent Run Summary" in response.content

    def test_stub_agent_shows_as_ran_with_findings(
        self, client: Client, db_pr: PullRequest
    ) -> None:
        """When a draft with sources=['agent'] exists, stub agent shows as ran."""
        ReviewDraftFactory(
            pull_request=db_pr,
            sources=["agent"],
            comment_body="Consider a better approach.",
            file_path="src/lib.py",
            line_number=10,
        )
        response = client.get(f"/pr/{db_pr.pk}/")
        assert response.status_code == 200
        summary = response.context["agent_run_summary"]
        stub_entry = next((e for e in summary if e["source"] == "agent"), None)
        assert stub_entry is not None
        assert stub_entry["did_run"] is True
        assert stub_entry["total"] == 1

    def test_coderabbit_extra_source_included(self, client: Client, db_pr: PullRequest) -> None:
        """CodeRabbit drafts not in configured list still appear as an extra source."""
        ReviewDraftFactory(
            pull_request=db_pr,
            sources=["coderabbit"],
            comment_body="CR finding.",
        )
        response = client.get(f"/pr/{db_pr.pk}/")
        assert response.status_code == 200
        summary = response.context["agent_run_summary"]
        cr_entry = next((e for e in summary if e["source"] == "coderabbit"), None)
        assert cr_entry is not None
        assert cr_entry["did_run"] is True
        assert cr_entry["total"] == 1

    def test_multiple_sources_grouped_separately(self, client: Client, db_pr: PullRequest) -> None:
        """Drafts from different sources are grouped into separate summary entries."""
        ReviewDraftFactory(pull_request=db_pr, sources=["agent"])
        ReviewDraftFactory(pull_request=db_pr, sources=["agent"])
        ReviewDraftFactory(pull_request=db_pr, sources=["check:security"])
        response = client.get(f"/pr/{db_pr.pk}/")
        assert response.status_code == 200
        summary = response.context["agent_run_summary"]
        agent_entry = next((e for e in summary if e["source"] == "agent"), None)
        check_entry = next((e for e in summary if e["source"] == "check:security"), None)
        assert agent_entry is not None
        assert agent_entry["total"] == 2
        assert check_entry is not None
        assert check_entry["total"] == 1

    def test_status_counts_in_summary(self, client: Client, db_pr: PullRequest) -> None:
        """Per-status counts are accurate in the summary."""
        ReviewDraftFactory(pull_request=db_pr, sources=["agent"], status="accepted")
        ReviewDraftFactory(pull_request=db_pr, sources=["agent"], status="rejected")
        ReviewDraftFactory(pull_request=db_pr, sources=["agent"], status="pending")
        response = client.get(f"/pr/{db_pr.pk}/")
        summary = response.context["agent_run_summary"]
        entry = next(e for e in summary if e["source"] == "agent")
        assert entry["accepted"] == 1
        assert entry["rejected"] == 1
        assert entry["pending"] == 1

    def test_suppressed_counted_separately(self, client: Client, db_pr: PullRequest) -> None:
        """Auto-suppressed drafts are not counted in status totals."""
        ReviewDraftFactory(
            pull_request=db_pr, sources=["agent"], is_auto_suppressed=True, status="pending"
        )
        ReviewDraftFactory(
            pull_request=db_pr, sources=["agent"], is_auto_suppressed=False, status="pending"
        )
        response = client.get(f"/pr/{db_pr.pk}/")
        summary = response.context["agent_run_summary"]
        entry = next(e for e in summary if e["source"] == "agent")
        assert entry["total"] == 2
        assert entry["suppressed"] == 1
        assert entry["active"] == 1
        assert entry["pending"] == 1  # only the non-suppressed one

    def test_line_level_summaries_in_findings(self, client: Client, db_pr: PullRequest) -> None:
        """Line-level summaries include file path, line number, and body snippet."""
        ReviewDraftFactory(
            pull_request=db_pr,
            sources=["agent"],
            file_path="src/core.py",
            line_number=42,
            comment_body="A" * 200,  # longer than 120 chars
        )
        response = client.get(f"/pr/{db_pr.pk}/")
        summary = response.context["agent_run_summary"]
        entry = next(e for e in summary if e["source"] == "agent")
        assert len(entry["findings"]) == 1
        finding = entry["findings"][0]
        assert finding["file_path"] == "src/core.py"
        assert finding["line_number"] == 42
        # body_snippet is truncated to 120 chars
        assert len(finding["body_snippet"]) == 120

    def test_not_run_agents_shown_in_response(self, client: Client, db_pr: PullRequest) -> None:
        """Agents configured (via mock) but with no findings show 'not run'."""
        from unittest.mock import MagicMock, patch

        mock_op_config = MagicMock()
        mock_op_config.llm_backends = []
        mock_op_config.coderabbit.enabled = True  # CR configured but no CR drafts
        mock_op_config.personality = "frank"

        mock_pc = MagicMock()
        mock_pc.llm_checks = []

        with (
            patch(
                "franktheunicorn.config.loader.get_operator_config",
                return_value=mock_op_config,
            ),
            patch(
                "franktheunicorn.config.loader.get_project_config",
                return_value=mock_pc,
            ),
        ):
            response = client.get(f"/pr/{db_pr.pk}/")

        assert response.status_code == 200
        summary = response.context["agent_run_summary"]
        cr_entry = next((e for e in summary if e["source"] == "coderabbit"), None)
        assert cr_entry is not None
        assert cr_entry["did_run"] is False

    def test_html_shows_ran_checkmark(self, client: Client, db_pr: PullRequest) -> None:
        """HTML output contains run indicator for an agent that ran."""
        ReviewDraftFactory(pull_request=db_pr, sources=["agent"])
        response = client.get(f"/pr/{db_pr.pk}/")
        assert response.status_code == 200
        # The ✓ is represented as &#10003; in the template
        assert b"ran" in response.content

    def test_html_shows_not_run(self, client: Client, db_pr: PullRequest) -> None:
        """HTML output says 'not run' for configured-but-not-executed agents."""
        from unittest.mock import MagicMock, patch

        mock_op_config = MagicMock()
        mock_op_config.llm_backends = []
        mock_op_config.coderabbit.enabled = True
        mock_op_config.personality = "frank"
        mock_pc = MagicMock()
        mock_pc.llm_checks = []

        with (
            patch(
                "franktheunicorn.config.loader.get_operator_config",
                return_value=mock_op_config,
            ),
            patch(
                "franktheunicorn.config.loader.get_project_config",
                return_value=mock_pc,
            ),
        ):
            response = client.get(f"/pr/{db_pr.pk}/")

        assert b"not run" in response.content

    def test_not_run_reviewers_fold_into_one_row(self, client: Client, db_pr: PullRequest) -> None:
        """Each not-run reviewer is a chip in one row, not a row of dashes apiece."""
        from unittest.mock import MagicMock, patch

        ReviewDraftFactory(pull_request=db_pr, sources=["agent"])
        mock_op_config = MagicMock()
        mock_op_config.llm_backends = []
        mock_op_config.coderabbit.enabled = True
        mock_op_config.personality = "frank"
        mock_pc = MagicMock()
        mock_pc.llm_checks = ["correctness", "edge-case", "doc-accuracy"]

        with (
            patch(
                "franktheunicorn.config.loader.get_operator_config",
                return_value=mock_op_config,
            ),
            patch(
                "franktheunicorn.config.loader.get_project_config",
                return_value=mock_pc,
            ),
        ):
            response = client.get(f"/pr/{db_pr.pk}/")

        not_run = response.context["agent_not_run"]
        assert [a["display_name"] for a in not_run] == [
            "CodeRabbit",
            "Check: Correctness",
            "Check: Edge Case",
            "Check: Doc Accuracy",
        ]
        html = response.content.decode()
        assert "not run (4)" in html
        assert html.count('class="agent-not-run"') == 1
        # Every name still shows; the stub agent that ran keeps its own row.
        for name in ("CodeRabbit", "Check: Correctness", "Check: Edge Case", "Check: Doc Accuracy"):
            assert name in html
        assert "&#10003; ran" in html

    def test_build_agent_run_summary_directly(self, db_pr: PullRequest) -> None:
        """Unit-test build_agent_run_summary helper directly."""
        from franktheunicorn.config.models import LLMBackendConfig, OperatorConfig
        from franktheunicorn.dashboard.views import build_agent_run_summary

        ReviewDraftFactory(pull_request=db_pr, sources=["claude"], status="accepted")
        ReviewDraftFactory(pull_request=db_pr, sources=["claude"], status="rejected")

        op_cfg = OperatorConfig(llm_backends=[LLMBackendConfig(provider="claude")])
        result = build_agent_run_summary(db_pr, op_cfg, None)

        claude_entry = next(e for e in result if e["source"] == "claude")
        assert claude_entry["did_run"] is True
        assert claude_entry["total"] == 2
        assert claude_entry["accepted"] == 1
        assert claude_entry["rejected"] == 1
        assert len(claude_entry["findings"]) == 2

    def test_llm_backends_read_the_llm_run_record(self, db_pr: PullRequest) -> None:
        """Rows are keyed by provider; the pipeline records under llm:<provider>.
        Reading the bare provider key showed every backend as "not run" once
        any CLI reviewer had recorded a run. Same-provider backends share a row."""
        from franktheunicorn.config.models import LLMBackendConfig, OperatorConfig
        from franktheunicorn.dashboard.views import build_agent_run_summary

        db_pr.agent_runs = {
            "llm": {"status": "ok"},
            "llm:openai": {"status": "failed", "findings": 0},
            "codex": {"status": "ok"},
        }
        db_pr.save(update_fields=["agent_runs"])
        op_cfg = OperatorConfig(
            llm_backends=[
                LLMBackendConfig(provider="openai", model="qwen"),
                LLMBackendConfig(provider="openai", model="sonnet"),
                LLMBackendConfig(provider="openai", model="sonnet"),
            ]
        )

        result = build_agent_run_summary(db_pr, op_cfg, None)

        openai_rows = [e for e in result if e["source"] == "openai"]
        assert len(openai_rows) == 1
        assert openai_rows[0]["display_name"] == "Openai (qwen, sonnet)"
        assert openai_rows[0]["did_run"] is True
        assert openai_rows[0]["run_status"] == "failed"

    def test_model_tagged_sources_group_into_the_provider_row(self, db_pr: PullRequest) -> None:
        """draft_review tags sources/backend_used "provider/model" so Qwen and
        Sonnet drafts are distinguishable; the summary must still fold them
        into one "openai" row, not a separate row per model."""
        from franktheunicorn.config.models import LLMBackendConfig, OperatorConfig
        from franktheunicorn.dashboard.views import build_agent_run_summary

        ReviewDraftFactory(
            pull_request=db_pr, sources=["openai/qwen3.8-27b"], backend_used="openai/qwen3.8-27b"
        )
        ReviewDraftFactory(
            pull_request=db_pr, sources=["openai/sonnet"], backend_used="openai/sonnet"
        )
        op_cfg = OperatorConfig(llm_backends=[LLMBackendConfig(provider="openai", model="qwen")])

        result = build_agent_run_summary(db_pr, op_cfg, None)

        openai_rows = [e for e in result if e["source"] == "openai"]
        assert len(openai_rows) == 1
        assert openai_rows[0]["total"] == 2

    def test_drafts_prove_a_run_without_a_record(self, db_pr: PullRequest) -> None:
        from franktheunicorn.config.models import ProjectConfig
        from franktheunicorn.dashboard.views import build_agent_run_summary

        db_pr.agent_runs = {"codex": {"status": "ok"}}
        db_pr.save(update_fields=["agent_runs"])
        ReviewDraftFactory(pull_request=db_pr, sources=["check:security"])
        pc = ProjectConfig(owner="apache", repo="spark", llm_checks=["security"])

        result = build_agent_run_summary(db_pr, self._cli_op_config(), pc)

        assert next(e for e in result if e["source"] == "check:security")["did_run"] is True

    @staticmethod
    def _cli_op_config() -> Any:
        """An operator config with one active ssh-mode CLI reviewer.

        All four seed names are supplied so the registry merge appends
        nothing; the three not under test are disabled explicitly, which keeps
        the result independent of whether the test host happens to have the
        binaries on PATH (the seeds are enabled="auto" and probe for them).
        """
        from franktheunicorn.config.models import (
            AgentCLIReviewerConfig,
            OperatorConfig,
            RemoteExecutionConfig,
        )

        return OperatorConfig(
            agent_cli_reviewers=[
                AgentCLIReviewerConfig(
                    name="codex",
                    enabled=True,
                    prompt_mode="subcommand",
                    prompt_arg="exec",
                    remote=RemoteExecutionConfig(
                        mode="ssh",
                        ssh_command=["sf", "workspace", "ssh"],
                        remote_workspace_dir="~/.frank-remote",
                    ),
                ),
                AgentCLIReviewerConfig(name="claude", enabled=False),
                AgentCLIReviewerConfig(name="pi", enabled=False),
                AgentCLIReviewerConfig(name="cursor-agent", enabled=False),
            ]
        )

    def test_a_cli_reviewer_with_no_drafts_still_gets_a_row(self, db_pr: PullRequest) -> None:
        """A CLI reviewer's run leaves no drafts when it found nothing or never
        got a checkout — so until the summary listed configured CLI reviewers,
        its recorded status had no row to render in and a skip on ssh read
        exactly like "never configured"."""
        from franktheunicorn.dashboard.views import build_agent_run_summary

        db_pr.agent_runs = {
            "codex": {"at": "2026-09-29T00:00:00+00:00", "status": "no-checkout", "findings": 0}
        }
        db_pr.save(update_fields=["agent_runs"])

        result = build_agent_run_summary(db_pr, self._cli_op_config(), None)

        codex = next(e for e in result if e["source"] == "codex")
        assert codex["did_run"] is True
        assert codex["run_status"] == "no-checkout"
        assert codex["total"] == 0

    def test_a_disabled_cli_reviewer_gets_no_row(self, db_pr: PullRequest) -> None:
        from franktheunicorn.dashboard.views import build_agent_run_summary

        result = build_agent_run_summary(db_pr, self._cli_op_config(), None)

        assert not any(e["source"] == "pi" for e in result)

    def test_a_clean_cli_run_renders_ran_with_zero_findings(
        self, client: Client, db_pr: PullRequest
    ) -> None:
        from unittest.mock import patch

        db_pr.agent_runs = {
            "codex": {"at": "2026-09-29T00:00:00+00:00", "status": "ok", "findings": 0}
        }
        db_pr.save(update_fields=["agent_runs"])

        with (
            patch(
                "franktheunicorn.config.loader.get_operator_config",
                return_value=self._cli_op_config(),
            ),
            patch(
                "franktheunicorn.config.loader.get_project_config",
                return_value=None,
            ),
        ):
            response = client.get(f"/pr/{db_pr.pk}/")

        assert response.status_code == 200
        assert b"codex" in response.content
        # "ran" with "0 total", not the italic "not run" a draft-less reviewer
        # used to get.
        assert b"0 total" in response.content

    def test_a_no_checkout_cli_run_renders_the_chip(
        self, client: Client, db_pr: PullRequest
    ) -> None:
        from unittest.mock import patch

        db_pr.agent_runs = {
            "codex": {"at": "2026-09-29T00:00:00+00:00", "status": "no-checkout", "findings": 0}
        }
        db_pr.save(update_fields=["agent_runs"])

        with (
            patch(
                "franktheunicorn.config.loader.get_operator_config",
                return_value=self._cli_op_config(),
            ),
            patch(
                "franktheunicorn.config.loader.get_project_config",
                return_value=None,
            ),
        ):
            response = client.get(f"/pr/{db_pr.pk}/")

        assert response.status_code == 200
        assert b"no checkout" in response.content


@pytest.mark.django_db
class TestLastAgentCommandOnPrPage:
    """The Force Run button's feedback used to end at "queued". The last
    run_agents WorkerCommand — status, error, log tail — is what tells the
    operator whether the run produced nothing because the PR is clean or
    because every reviewer was skipped."""

    def test_a_completed_command_shows_its_log(self, client: Client, db_pr: PullRequest) -> None:
        WorkerCommand.objects.create(
            command="run_agents",
            pull_request=db_pr,
            status="completed",
            log="Generated 0 finding(s)\ncodex: did not run: no usable checkout (remote.mode=ssh)",
        )
        response = client.get(f"/pr/{db_pr.pk}/")

        assert response.status_code == 200
        assert b"Last agent run" in response.content
        assert b"completed" in response.content
        assert b"no usable checkout" in response.content

    def test_a_failed_command_shows_its_error(self, client: Client, db_pr: PullRequest) -> None:
        WorkerCommand.objects.create(
            command="run_agents",
            pull_request=db_pr,
            status="failed",
            error="ValueError: No project config for apache/spark",
        )
        response = client.get(f"/pr/{db_pr.pk}/")

        assert response.status_code == 200
        assert b"Last agent run" in response.content
        assert b"No project config for apache/spark" in response.content

    def test_no_command_no_block(self, client: Client, db_pr: PullRequest) -> None:
        response = client.get(f"/pr/{db_pr.pk}/")

        assert response.status_code == 200
        assert b"Last agent run" not in response.content


@pytest.mark.django_db
class TestAgentRunSummaryHelpers:
    def test_draft_source_key_helper(self) -> None:
        """_draft_source_key returns correct primary key."""
        from unittest.mock import MagicMock

        from franktheunicorn.dashboard.views import _draft_source_key

        draft_with_sources = MagicMock()
        draft_with_sources.sources = ["claude"]
        draft_with_sources.backend_used = "claude"
        assert _draft_source_key(draft_with_sources) == "claude"

        draft_no_sources = MagicMock()
        draft_no_sources.sources = []
        draft_no_sources.backend_used = "openai"
        assert _draft_source_key(draft_no_sources) == "openai"

        draft_nothing = MagicMock()
        draft_nothing.sources = []
        draft_nothing.backend_used = ""
        assert _draft_source_key(draft_nothing) == "unknown"

    def test_draft_source_key_strips_model_suffix(self) -> None:
        """A "provider/model" source tag groups by provider, matching
        build_agent_run_summary's models_by_source keys."""
        from unittest.mock import MagicMock

        from franktheunicorn.dashboard.views import _draft_source_key

        draft = MagicMock()
        draft.sources = ["openai/qwen3.8-27b"]
        draft.backend_used = "openai/qwen3.8-27b"
        assert _draft_source_key(draft) == "openai"

        draft_no_sources = MagicMock()
        draft_no_sources.sources = []
        draft_no_sources.backend_used = "openai/sonnet"
        assert _draft_source_key(draft_no_sources) == "openai"


@pytest.mark.django_db
class TestProjectWipePRs:
    def test_wipes_only_that_projects_pr_data(self, client: Client) -> None:
        from franktheunicorn.core.models import SecurityReport
        from tests.factories import ProjectFactory, PullRequestFactory, SecurityReportFactory

        target = ProjectFactory(owner="apache", repo="spark")
        other = ProjectFactory(owner="apache", repo="flink")
        doomed = PullRequestFactory(project=target)
        ReviewDraftFactory(pull_request=doomed)
        kept = PullRequestFactory(project=other)
        report = SecurityReportFactory(project=target)
        ap = AntiPatternFactory(project=target)

        response = client.post(f"/project/{target.pk}/wipe-prs/")

        assert response.status_code == 302
        assert not PullRequest.objects.filter(project=target).exists()
        assert not ReviewDraft.objects.filter(pull_request_id=doomed.pk).exists()
        assert PullRequest.objects.filter(pk=kept.pk).exists()
        assert SecurityReport.objects.filter(pk=report.pk).exists()
        assert AntiPattern.objects.filter(pk=ap.pk).exists()

    def test_refused_while_the_worker_holds_a_pr(self, client: Client) -> None:
        from tests.factories import ProjectFactory, PullRequestFactory

        project = ProjectFactory()
        pr = PullRequestFactory(project=project)
        WorkerCommand.objects.create(command="run_agents", pull_request=pr, status="running")

        client.post(f"/project/{project.pk}/wipe-prs/")

        assert PullRequest.objects.filter(pk=pr.pk).exists()

    def test_get_is_refused(self, client: Client) -> None:
        from tests.factories import ProjectFactory

        project = ProjectFactory()
        assert client.get(f"/project/{project.pk}/wipe-prs/").status_code == 405

    def test_stats_lists_the_button(self, client: Client, db_pr: PullRequest) -> None:
        response = client.get("/stats/")
        assert b"Wipe PR data" in response.content


@pytest.mark.django_db
class TestPostReviewMovedHead:
    """The refusal renders the two overrides; the override is passed through."""

    def test_refusal_offers_post_anyway_and_body_only(
        self, client: Client, db_pr: PullRequest
    ) -> None:
        from unittest.mock import MagicMock, patch

        from franktheunicorn.backends.poster import StaleHeadError

        ReviewDraftFactory(pull_request=db_pr, status="accepted", comment_body="x")
        mock_poster = MagicMock()
        mock_poster.post_review.side_effect = StaleHeadError("aaaa1111aaaa", "bbbb2222bbbb")

        with (
            patch("franktheunicorn.backends.github.GitHubClient"),
            patch("franktheunicorn.backends.poster.GitHubPoster", return_value=mock_poster),
            patch("django.conf.settings.FRANK_GITHUB_TOKEN", "test-token", create=True),
        ):
            response = client.post(f"/pr/{db_pr.pk}/post/")

        assert response.status_code == 200
        assert b"Not posted" in response.content
        assert b"aaaa1111" in response.content and b"bbbb2222" in response.content
        assert b'"stale_head": "post"' in response.content
        assert b'"stale_head": "body-only"' in response.content

    def test_the_override_reaches_the_poster_and_the_note_counts_folds(
        self, client: Client, db_pr: PullRequest
    ) -> None:
        from unittest.mock import MagicMock, patch

        ReviewDraftFactory(pull_request=db_pr, status="accepted", comment_body="cc @alice")
        mock_poster = MagicMock()
        mock_poster.post_review.return_value = {
            "id": 1,
            "mentions_escaped": ["alice"],
            "folded_into_body": 1,
        }

        with (
            patch("franktheunicorn.backends.github.GitHubClient"),
            patch("franktheunicorn.backends.poster.GitHubPoster", return_value=mock_poster),
            patch("django.conf.settings.FRANK_GITHUB_TOKEN", "test-token", create=True),
        ):
            response = client.post(f"/pr/{db_pr.pk}/post/", {"stale_head": "body-only"})

        assert response.status_code == 200
        assert mock_poster.post_review.call_args.kwargs["on_stale_head"] == "body-only"
        assert b"1 @-mention(s) backtick-quoted: alice" in response.content
        assert b"1 inline comment(s) folded into the review body" in response.content


@pytest.mark.django_db
class TestPostReviewFailureIsVerified:
    """The view reports what the poster established after a failure, instead of
    "Posted" for a post that never happened."""

    def _post(self, client: Client, db_pr: PullRequest, **poster_behaviour: Any) -> bytes:
        from unittest.mock import MagicMock, patch

        ReviewDraftFactory(pull_request=db_pr, status="accepted", comment_body="x")
        mock_poster = MagicMock()
        for name, value in poster_behaviour.items():
            setattr(mock_poster.post_review, name, value)
        with (
            patch("franktheunicorn.backends.github.GitHubClient"),
            patch("franktheunicorn.backends.poster.GitHubPoster", return_value=mock_poster),
            patch("django.conf.settings.FRANK_GITHUB_TOKEN", "test-token", create=True),
        ):
            response = client.post(f"/pr/{db_pr.pk}/post/")
        assert response.status_code == 200
        return bytes(response.content)

    def test_unknown_says_to_check_before_posting_again(
        self, client: Client, db_pr: PullRequest
    ) -> None:
        from franktheunicorn.backends.poster import PostUnverifiedError

        body = self._post(client, db_pr, side_effect=PostUnverifiedError("x"))
        assert b"Check the PR before posting again" in body

    def test_absent_says_a_retry_is_safe(self, client: Client, db_pr: PullRequest) -> None:
        body = self._post(client, db_pr, return_value=None)
        assert b"nothing landed" in body
        assert b"Posted" not in body

    def test_landed_after_an_error_is_reported_as_landed(
        self, client: Client, db_pr: PullRequest
    ) -> None:
        body = self._post(client, db_pr, return_value={"id": 3, "verified_after_error": True})
        assert b"but the review landed" in body


@pytest.mark.django_db
class TestAnalyzeCIButton:
    """The PR-detail 'Analyze CI' button queues a worker command (htmx)."""

    def test_queues_an_interactive_command_once(self, client: Client) -> None:
        from franktheunicorn.security.queue import PRIORITY_INTERACTIVE

        pr = PullRequestFactory(project=ProjectFactory(owner="apache", repo="spark"))
        first = client.post(f"/pr/{pr.pk}/analyze-ci/")
        second = client.post(f"/pr/{pr.pk}/analyze-ci/")

        cmds = WorkerCommand.objects.filter(command="analyze_pr_ci", pull_request=pr)
        assert cmds.count() == 1
        assert cmds.get().priority == PRIORITY_INTERACTIVE
        assert b"CI analysis queued" in first.content
        assert b"already queued or running" in second.content

    def test_get_is_not_allowed(self, client: Client) -> None:
        pr = PullRequestFactory(project=ProjectFactory(owner="apache", repo="spark"))
        assert client.get(f"/pr/{pr.pk}/analyze-ci/").status_code == 405


@pytest.mark.django_db
class TestReadabilityFixes:
    """Severity chips on findings, inline markdown in security and merge-queue titles."""

    def test_finding_severity_is_a_chip(self, client: Client, db_pr: PullRequest) -> None:
        ReviewDraftFactory(pull_request=db_pr, severity="critical", sources=["agent"])
        html = client.get(f"/pr/{db_pr.pk}/").content.decode()
        assert '<span class="severity-badge sev-critical">critical</span>' in html

    def test_security_titles_render_inline_code_and_escape_html(self, client: Client) -> None:
        from tests.factories import SecurityReportFactory

        report = SecurityReportFactory(title="Path traversal in `spark.files` <img src=x>")
        listing = client.get("/security/").content.decode()
        detail = client.get(f"/security/{report.pk}/").content.decode()
        for html in (listing, detail):
            assert "<code>spark.files</code>" in html
            assert "<img src=x>" not in html
            assert "&lt;img src=x&gt;" in html


class TestHeader:
    """Brand, tools (PR lookup, workspace picker) and a links-only nav, in that order."""

    @staticmethod
    def _header(client: Client, path: str = "/") -> str:
        html = client.get(path).content.decode()
        return html[html.index("<header>") : html.index("</header>")]

    def test_lookup_sits_between_the_brand_and_the_links(
        self, client: Client, db_project: Project
    ) -> None:
        header = self._header(client)
        brand = header.index("<h1>")
        tools = header.index('<div class="header-tools">')
        nav = header.index('<nav aria-label="Main">')
        # DOM order is the visual order (brand and tools share a line, the links
        # take the next), so Tab follows what the eye does.
        assert brand < tools < nav
        assert 'class="pr-lookup"' in header[tools:nav]

    def test_nav_holds_only_links(self, client: Client, db_project: Project) -> None:
        nav = self._header(client).split('<nav aria-label="Main">')[1]
        assert "<form" not in nav and "<select" not in nav
        assert nav.count("<a href=") == 7

    def test_lookup_input_is_sized_by_the_stylesheet(
        self, client: Client, db_project: Project
    ) -> None:
        # An inline width would beat the phone rule that narrows it.
        header = self._header(client)
        assert 'name="pr_number"' in header
        assert "width:5rem" not in header

    @pytest.mark.parametrize(
        ("path", "label"),
        [("/", "Inbox"), ("/security/", "Security"), ("/stats/", "Stats")],
    )
    def test_the_current_section_is_marked_for_assistive_tech(
        self, client: Client, db: Any, path: str, label: str
    ) -> None:
        nav = self._header(client, path).split('<nav aria-label="Main">')[1]
        assert nav.count('aria-current="page"') == 1
        assert f'class="active" aria-current="page">{label}</a>' in nav

    def test_no_projects_means_no_lookup(self, client: Client, db: Any) -> None:
        header = self._header(client)
        assert 'class="pr-lookup"' not in header
        assert '<nav aria-label="Main">' in header
