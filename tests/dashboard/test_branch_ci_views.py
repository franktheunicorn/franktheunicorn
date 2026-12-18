"""Tests for the Branch CI pages, their three buttons, and the CI Failures tab's banner."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.messages import get_messages
from django.test import Client

from franktheunicorn.config.models import BranchCIConfig, ProjectConfig, TestExecutionConfig
from franktheunicorn.core.models import (
    BranchCIIncident,
    CICheckHistory,
    OperatorAction,
    Project,
    WorkerCommand,
)
from franktheunicorn.security.queue import PRIORITY_INTERACTIVE
from tests.factories import (
    AlertFactory,
    BranchCIBisectFactory,
    BranchCIIncidentFactory,
    BranchCISeriesFactory,
    CIFailureAssessmentFactory,
    ProjectFactory,
    PullRequestFactory,
)

_VIEWS = "franktheunicorn.dashboard.views"
SQL_JOB = "Run / Build modules: sql"


@pytest.fixture
def project(db: Any) -> Project:
    return ProjectFactory(owner="apache", repo="spark")


def _incident(project: Project, **kwargs: Any) -> BranchCIIncident:
    series = BranchCISeriesFactory(
        project=project,
        branch="master",
        target_branch="branch-3.5",
        event="schedule",
        workflow_name="Build (branch-3.5, Scala 2.13, Hadoop 3, JDK 8)",
        last_conclusion="failure",
    )
    defaults: dict[str, Any] = {
        "series": series,
        "first_bad_sha": "9999999fffff",
        "failing_jobs": [SQL_JOB],
        "dig_status": "dug",
        "summary": "Test failure — likely 1111111aaa by alice",
        "cause": "commit",
        "culprit_sha": "1111111aaaa",
        "suspects": [
            {
                "sha": "1111111aaaa",
                "title": "[SPARK-1] Rework joins",
                "author": "alice",
                "url": "https://github.com/apache/spark/commit/1111111aaaa",
                "score": 3,
                "why": "the log names sql/Join.scala",
            }
        ],
        "root_causes": [
            {
                "jobs": [SQL_JOB],
                "category": "test",
                "cause": "commit",
                "culprit": "1111111aaaa",
                "confidence": "high",
                "summary": "`JoinSuite` fails on the new null handling.",
                "next_step": "Revert it or fix forward.",
                "evidence": "- join nulls *** FAILED ***",
                "source": "llm",
            }
        ],
    }
    defaults.update(kwargs)
    return BranchCIIncidentFactory(**defaults)


def _affected_pr(project: Project, number: int = 4242) -> Any:
    pr = PullRequestFactory(
        project=project,
        number=number,
        base_branch="branch-3.5",
        head_sha="h",
        ci_status="fail",
        ci_checks_sha="h",
        ci_checks=[{"name": "Build", "status": "completed", "conclusion": "failure"}],
    )
    return CIFailureAssessmentFactory(
        pull_request=pr,
        head_sha="h",
        status="classified",
        summary="Tests failed in sql.",
        failures=[{"jobs": [SQL_JOB], "summary": "x", "remediation": "y"}],
    )


@pytest.mark.django_db
class TestList:
    def test_shows_open_incidents_series_and_enabled_projects(
        self, client: Client, project: Project
    ) -> None:
        _incident(project)
        _incident(project, status="resolved", summary="old breakage")
        other = ProjectFactory(owner="holdenk", repo="app")
        BranchCISeriesFactory(project=other, last_conclusion="success")
        configs = {"apache/spark": ProjectConfig(owner="apache", repo="spark")}
        with patch(f"{_VIEWS}._project_configs_by_name", return_value=configs):
            response = client.get("/branch-ci/")
        assert response.status_code == 200
        body = response.content.decode()
        assert "likely 1111111aaa by alice" in body
        # Passed since: listed, but folded away unless asked for.
        assert "old breakage" in body
        assert '<details class="bci-resolved">' in body
        assert "Back to green (1)" in body and "hidden: CI has passed on these since" in body
        assert response.context["resolved_total"] == 1
        assert len(response.context["open_incidents"]) == 1
        assert len(response.context["series"]) == 3
        assert response.context["red_series"] == 2
        assert response.context["enabled_projects"] == ["apache/spark"]

    def test_show_resolved_opens_the_fold(self, client: Client, project: Project) -> None:
        _incident(project, status="resolved", summary="old breakage")
        with patch(f"{_VIEWS}._project_configs_by_name", return_value={}):
            body = client.get("/branch-ci/?show=resolved").content.decode()
        assert '<details class="bci-resolved" open>' in body

    def test_filters_by_project(self, client: Client, project: Project) -> None:
        _incident(project)
        _incident(ProjectFactory(owner="holdenk", repo="app"))
        with patch(f"{_VIEWS}._project_configs_by_name", return_value={}):
            response = client.get("/branch-ci/?project=holdenk/app")
        assert [i.project.full_name for i in response.context["open_incidents"]] == ["holdenk/app"]
        assert response.context["active_project"] == "holdenk/app"

    def test_nothing_enabled_still_renders(self, client: Client, db: Any) -> None:
        off = {"a/b": ProjectConfig(owner="a", repo="b", branch_ci=BranchCIConfig(enabled=False))}
        with patch(f"{_VIEWS}._project_configs_by_name", return_value=off):
            response = client.get("/branch-ci/")
        assert response.status_code == 200
        assert response.context["enabled_projects"] == []

    def test_the_nav_links_to_it(self, client: Client, db: Any) -> None:
        with patch(f"{_VIEWS}._project_configs_by_name", return_value={}):
            response = client.get("/branch-ci/")
        assert 'href="/branch-ci/"' in response.content.decode()


@pytest.mark.django_db
class TestDetail:
    def test_shows_the_dig_the_suspects_the_prs_and_the_alerts(
        self, client: Client, project: Project
    ) -> None:
        incident = _incident(project)
        _affected_pr(project)
        AlertFactory(
            alert_type="branch-ci-failure",
            dedup_key=f"branch-ci:incident:{incident.pk}",
            branch_ci_incident=incident,
            project=project,
            email_sent=True,
        )
        response = client.get(f"/branch-ci/{incident.pk}/")
        assert response.status_code == 200
        body = response.content.decode()
        assert "<code>JoinSuite</code> fails" in body
        assert "high confidence" in body
        assert "[SPARK-1] Rework joins" in body
        assert "the log names sql/Join.scala" in body
        assert "#4242" in body
        assert "Branch CI Broken" in body and "emailed" in body
        assert not response.context["dig_in_flight"]
        assert [v for v, _label in response.context["verdict_choices"]] == [
            "flake",
            "real",
            "wrong-culprit",
        ]

    def test_an_undug_incident_lists_its_jobs(self, client: Client, project: Project) -> None:
        incident = _incident(project, root_causes=[], suspects=[], dig_status="pending")
        response = client.get(f"/branch-ci/{incident.pk}/")
        body = response.content.decode()
        assert "Not dug into yet." in body and SQL_JOB in body

    def test_a_queued_dig_is_shown(self, client: Client, project: Project) -> None:
        incident = _incident(project)
        WorkerCommand.objects.create(command="dig_branch_ci", kwargs={"incident_id": incident.pk})
        response = client.get(f"/branch-ci/{incident.pk}/")
        assert response.context["dig_in_flight"]

    def test_404(self, client: Client, db: Any) -> None:
        assert client.get("/branch-ci/999/").status_code == 404


@pytest.mark.django_db
class TestButtons:
    def test_check_now_queues_a_forced_interactive_sweep(self, client: Client, db: Any) -> None:
        response = client.post("/branch-ci/check/")
        assert response.status_code == 302
        (cmd,) = WorkerCommand.objects.filter(command="scan_branch_ci")
        assert (cmd.priority, cmd.kwargs) == (PRIORITY_INTERACTIVE, {"force": True})
        again = client.post("/branch-ci/check/")
        assert WorkerCommand.objects.filter(command="scan_branch_ci").count() == 1
        texts = [str(m) for m in get_messages(again.wsgi_request)]
        assert any("already queued" in t for t in texts)

    def test_check_now_is_post_only(self, client: Client, db: Any) -> None:
        assert client.get("/branch-ci/check/").status_code == 405

    def test_dig_again_queues_the_incident(self, client: Client, project: Project) -> None:
        incident = _incident(project)
        response = client.post(f"/branch-ci/{incident.pk}/dig/")
        assert response["Location"].endswith(f"/branch-ci/{incident.pk}/")
        (cmd,) = WorkerCommand.objects.filter(command="dig_branch_ci")
        assert cmd.kwargs == {"incident_id": incident.pk}
        client.post(f"/branch-ci/{incident.pk}/dig/")
        assert WorkerCommand.objects.filter(command="dig_branch_ci").count() == 1

    def test_a_verdict_is_recorded_and_teaches_the_history(
        self, client: Client, project: Project
    ) -> None:
        incident = _incident(project)
        response = client.post(
            f"/branch-ci/{incident.pk}/verdict/", {"verdict": "flake", "note": "runner died"}
        )
        assert response.status_code == 302
        incident.refresh_from_db()
        assert (incident.operator_verdict, incident.operator_note) == ("flake", "runner died")
        assert CICheckHistory.objects.get(project=project, check_name=SQL_JOB).flaky_count == 1
        assert OperatorAction.objects.filter(action_type="branch_ci_verdict").exists()
        texts = [str(m) for m in get_messages(response.wsgi_request)]
        assert any("flake history" in t for t in texts)

    def test_an_unknown_verdict_is_refused(self, client: Client, project: Project) -> None:
        incident = _incident(project)
        response = client.post(f"/branch-ci/{incident.pk}/verdict/", {"verdict": "maybe"})
        texts = [str(m) for m in get_messages(response.wsgi_request)]
        assert any("Unknown verdict" in t for t in texts)
        incident.refresh_from_db()
        assert incident.operator_verdict == ""


@pytest.mark.django_db
class TestCIFailuresBanner:
    def test_the_tab_names_the_red_base_branch_and_its_blast_radius(
        self, client: Client, project: Project
    ) -> None:
        incident = _incident(project)
        _affected_pr(project)
        _incident(project, status="resolved", summary="resolved, not shown")
        response = client.get("/?queue=ci-failures")
        assert response.status_code == 200
        body = response.content.decode()
        assert "Red base branch" in body
        assert f"/branch-ci/{incident.pk}/" in body
        assert "<strong>1</strong> PR below red on the same jobs" in body
        assert "resolved, not shown" not in body

    def test_no_banner_when_every_branch_is_green(self, client: Client, project: Project) -> None:
        response = client.get("/?queue=ci-failures")
        assert "Red base branch" not in response.content.decode()

    def test_a_finding_explained_by_an_incident_links_to_it(
        self, client: Client, project: Project
    ) -> None:
        incident = _incident(project)
        row = _affected_pr(project)
        row.failures = [
            {
                "jobs": [SQL_JOB],
                "category": "base-broken",
                "cause": "pre-existing",
                "summary": "Failing on `branch-3.5` itself.",
                "remediation": "Nothing to change.",
                "source": "base",
                "rule": f"branch-ci:{incident.pk}",
            }
        ]
        row.save()
        response = client.get(f"/pr/{row.pull_request.pk}/")
        assert f"/branch-ci/{incident.pk}/" in response.content.decode()


_PC = "franktheunicorn.review.branch_ci._project_config_for"


def _tests_on() -> ProjectConfig:
    return ProjectConfig(
        owner="apache",
        repo="spark",
        tests=TestExecutionConfig(enabled=True, container_image="frank-test:latest"),
    )


@pytest.mark.django_db
class TestBisect:
    def test_without_the_test_runner_the_page_says_what_to_set(
        self, client: Client, project: Project
    ) -> None:
        incident = _incident(project)
        with patch(_PC, return_value=ProjectConfig(owner="apache", repo="spark")):
            body = client.get(f"/branch-ci/{incident.pk}/").content.decode()
        assert "needs tests.enabled" in body
        assert f"/branch-ci/{incident.pk}/bisect/" not in body

    def test_not_bisected_yet_offers_the_button(self, client: Client, project: Project) -> None:
        incident = _incident(project)
        with patch(_PC, return_value=_tests_on()):
            body = client.get(f"/branch-ci/{incident.pk}/").content.decode()
        assert f"/branch-ci/{incident.pk}/bisect/" in body
        assert "Not bisected yet" in body

    def test_a_finished_bisect_shows_its_culprit_command_and_steps(
        self, client: Client, project: Project
    ) -> None:
        incident = _incident(project)
        incident.root_causes[0]["confidence"] = "confirmed"
        incident.save()
        BranchCIBisectFactory(
            incident=incident,
            verdict="confirmed",
            culprit_sha="1111111aaaa",
            culprit_title="[SPARK-1] Rework joins",
            culprit_author="alice",
            runs_used=3,
            range_size=8,
            note="JoinSuite (sql): passes at 0000 and fails at 1111",
            targets=[
                {
                    "label": "JoinSuite (sql)",
                    "kind": "suite",
                    "command": "build/sbt 'sql/testOnly org.apache.spark.sql.JoinSuite'",
                    "jobs": [SQL_JOB],
                    "verdict": "confirmed",
                    "culprit": "1111111aaaa",
                    "candidates": ["c1", "c2"],
                    "steps": [
                        {"sha": "9999999fffff", "outcome": "fail", "why": "failed (exit 1)"},
                        {"sha": "0000000aaaa", "outcome": "pass", "why": "passed", "tail": "ok"},
                    ],
                }
            ],
        )
        with patch(_PC, return_value=_tests_on()):
            response = client.get(f"/branch-ci/{incident.pk}/")
        body = response.content.decode()
        assert "Bisect again" in body
        assert "Confirmed culprit" in body and "[SPARK-1] Rework joins" in body
        assert "sql/testOnly org.apache.spark.sql.JoinSuite" in body
        assert "3/10 runs over 8 commits" in body
        assert "Culprit (confirmed by the bisect)" in body
        [result] = response.context["bisect_results"]
        assert [s.sha for s in result.steps] == ["0000000aaaa", "9999999fffff"]  # newest first

    def test_a_queued_bisect_disables_the_button(self, client: Client, project: Project) -> None:
        incident = _incident(project)
        WorkerCommand.objects.create(
            command="bisect_branch_ci", kwargs={"incident_id": incident.pk}
        )
        with patch(_PC, return_value=_tests_on()):
            response = client.get(f"/branch-ci/{incident.pk}/")
        assert response.context["bisect_in_flight"]
        assert "A bisect is queued or running" in response.content.decode()

    def test_the_button_queues_an_interactive_operator_bisect(
        self, client: Client, project: Project
    ) -> None:
        incident = _incident(project)
        with patch(_PC, return_value=_tests_on()):
            first = client.post(f"/branch-ci/{incident.pk}/bisect/")
            second = client.post(f"/branch-ci/{incident.pk}/bisect/", follow=True)
        assert first.status_code == 302
        cmd = WorkerCommand.objects.get(command="bisect_branch_ci")
        assert cmd.kwargs == {"incident_id": incident.pk, "trigger": "operator"}
        assert cmd.priority == PRIORITY_INTERACTIVE
        texts = [str(m) for m in get_messages(second.wsgi_request)]
        assert any("already queued" in t for t in texts)

    def test_the_button_refuses_without_the_test_runner(
        self, client: Client, project: Project
    ) -> None:
        incident = _incident(project)
        with patch(_PC, return_value=ProjectConfig(owner="apache", repo="spark")):
            response = client.post(f"/branch-ci/{incident.pk}/bisect/", follow=True)
        assert not WorkerCommand.objects.exists()
        assert any("tests.enabled" in str(m) for m in get_messages(response.wsgi_request))
