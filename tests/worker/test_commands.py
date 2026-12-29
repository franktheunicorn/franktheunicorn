"""Tests for the worker-side WorkerCommand dispatcher."""

from __future__ import annotations

import logging
import time
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from franktheunicorn.core.models import PullRequest, SecurityReport, WorkerCommand
from franktheunicorn.worker.commands import _dispatch, process_pending_commands
from tests.factories import (
    ProjectFactory,
    PullRequestFactory,
    SecurityReportFactory,
    WorkerCommandFactory,
    make_operator_config,
)


@pytest.mark.django_db
class TestProcessPendingCommands:
    def test_no_pending_returns_zero(self) -> None:
        operator_config = MagicMock()
        assert process_pending_commands(operator_config) == 0

    def test_dual_tests_dispatches_to_test_runner(self, db_pr: PullRequest) -> None:
        operator_config = MagicMock()

        cmd = WorkerCommand.objects.create(
            command="run_dual_tests",
            pull_request=db_pr,
        )

        mock_pc = MagicMock()
        mock_pc.tests.enabled = True
        mock_runner = MagicMock()
        mock_test_run = MagicMock(pk=42, differential_verdict="good")
        mock_runner.run_differential_test.return_value = mock_test_run

        with (
            patch(
                "franktheunicorn.config.loader.get_project_config",
                return_value=mock_pc,
            ),
            patch(
                "franktheunicorn.worker.test_runner.TestRunner",
                return_value=mock_runner,
            ),
        ):
            processed = process_pending_commands(operator_config)

        assert processed == 1
        cmd.refresh_from_db()
        assert cmd.status == "completed"
        assert cmd.error == ""
        assert cmd.started_at is not None
        assert cmd.finished_at is not None
        assert "verdict=good" in cmd.log
        mock_runner.run_differential_test.assert_called_once()
        # The worker forces the run regardless of trusted-author gate.
        _, kwargs = mock_runner.run_differential_test.call_args
        assert kwargs.get("force") is True

    def test_dual_tests_failure_marks_command_failed(self, db_pr: PullRequest) -> None:
        operator_config = MagicMock()
        cmd = WorkerCommand.objects.create(
            command="run_dual_tests",
            pull_request=db_pr,
        )
        mock_pc = MagicMock()
        mock_pc.tests.enabled = True
        mock_runner = MagicMock()
        mock_runner.run_differential_test.side_effect = RuntimeError("docker exploded")

        with (
            patch(
                "franktheunicorn.config.loader.get_project_config",
                return_value=mock_pc,
            ),
            patch(
                "franktheunicorn.worker.test_runner.TestRunner",
                return_value=mock_runner,
            ),
        ):
            processed = process_pending_commands(operator_config)

        assert processed == 1
        cmd.refresh_from_db()
        assert cmd.status == "failed"
        assert "docker exploded" in cmd.error
        assert cmd.finished_at is not None

    def test_dual_tests_rejects_when_tests_disabled(self, db_pr: PullRequest) -> None:
        operator_config = MagicMock()
        cmd = WorkerCommand.objects.create(
            command="run_dual_tests",
            pull_request=db_pr,
        )
        mock_pc = MagicMock()
        mock_pc.tests.enabled = False
        with patch(
            "franktheunicorn.config.loader.get_project_config",
            return_value=mock_pc,
        ):
            process_pending_commands(operator_config)

        cmd.refresh_from_db()
        assert cmd.status == "failed"
        assert "not enabled" in cmd.error

    def test_run_agents_dispatches_to_process_pr(self, db_pr: PullRequest) -> None:
        operator_config = MagicMock()
        cmd = WorkerCommand.objects.create(
            command="run_agents",
            pull_request=db_pr,
        )
        mock_pc = MagicMock()

        seen: dict[str, Any] = {}

        def fake_process_pr(
            pr,
            project_config,
            opc,
            repo_path=None,
            *,
            forge_client=None,
            force,
            log_lines,
            disabled_backends,
        ):
            seen["disabled"] = disabled_backends
            seen["repo_path"] = repo_path
            seen["force"] = force
            log_lines.append("ran agent A")
            return [MagicMock(), MagicMock(), MagicMock()]

        fresh_clone = Path("/repos/apache/spark")
        with (
            patch(
                "franktheunicorn.config.loader.get_project_config",
                return_value=mock_pc,
            ),
            patch(
                "franktheunicorn.worker.runner.process_pr",
                side_effect=fake_process_pr,
            ),
            # The handler fetches the project's clone before reviewing. Left
            # unpatched that is a real `git clone` of apache/spark into data/repos.
            patch(
                "franktheunicorn.worker.commands._ensure_fresh_repo", return_value=fresh_clone
            ) as ensure_fresh_repo,
            # A force-run must skip what the boot preflight disabled.
            patch("franktheunicorn.review.backends.preflight._disabled_at_boot", frozenset({0})),
        ):
            process_pending_commands(operator_config)

        cmd.refresh_from_db()
        assert cmd.status == "completed"
        assert "3 finding" in cmd.log
        assert seen["disabled"] == frozenset({0})
        # Reviewed against the clone it just refreshed, like the poll path.
        ensure_fresh_repo.assert_called_once_with("apache", "spark")
        assert seen["repo_path"] == fresh_clone
        assert seen["force"] is True

    def test_security_sandbox_dispatch(self) -> None:
        operator_config = MagicMock()
        project = ProjectFactory(owner="acme", repo="widgets")
        report = SecurityReportFactory(project=project, title="CVE thing", raw_text="")
        cmd = WorkerCommand.objects.create(
            command="run_security_sandbox",
            security_report=report,
        )

        mock_result = MagicMock(verdict="safe", output="all good")
        with patch(
            "franktheunicorn.security.sandbox.run_poc_in_sandbox",
            return_value=mock_result,
        ):
            process_pending_commands(operator_config)

        cmd.refresh_from_db()
        report.refresh_from_db()
        assert cmd.status == "completed"
        assert report.sandbox_requested is True
        assert report.sandbox_verdict == "safe"
        assert report.sandbox_result == "all good"

    def test_security_triage_dispatch(self) -> None:
        """The dashboard queues triage; the worker is what actually runs it."""
        operator_config = MagicMock()
        project = ProjectFactory(owner="acme", repo="widgets")
        report = SecurityReportFactory(project=project, title="XSS in UI", raw_text="...")
        cmd = WorkerCommand.objects.create(
            command="run_security_triage",
            security_report=report,
        )
        mock_pc = MagicMock()

        def fake_triage(rpt, project_config, opc):
            assert project_config is mock_pc
            SecurityReport.objects.filter(pk=rpt.pk).update(
                assessed_severity="medium", status="triaged"
            )
            return rpt

        with (
            patch("franktheunicorn.config.loader.get_project_config", return_value=mock_pc),
            patch("franktheunicorn.security.triage.triage_report", side_effect=fake_triage),
        ):
            processed = process_pending_commands(operator_config)

        assert processed == 1
        cmd.refresh_from_db()
        assert cmd.status == "completed"
        # The log reflects the *stored* outcome, not the pre-triage row.
        assert "severity='medium'" in cmd.log
        assert "status='triaged'" in cmd.log

    def test_security_triage_without_report_fails(self, db_pr: PullRequest) -> None:
        operator_config = MagicMock()
        cmd = WorkerCommand.objects.create(command="run_dual_tests", pull_request=db_pr)
        WorkerCommand.objects.filter(pk=cmd.pk).update(
            command="run_security_triage", pull_request=None
        )

        process_pending_commands(operator_config)

        cmd.refresh_from_db()
        assert cmd.status == "failed"
        assert "requires a security_report" in cmd.error

    def test_security_triage_failure_marks_command_failed(self) -> None:
        operator_config = MagicMock()
        project = ProjectFactory(owner="acme", repo="widgets")
        report = SecurityReportFactory(project=project, title="thing", raw_text="")
        cmd = WorkerCommand.objects.create(
            command="run_security_triage",
            security_report=report,
        )

        with (
            patch("franktheunicorn.config.loader.get_project_config", return_value=None),
            patch(
                "franktheunicorn.security.triage.triage_report",
                side_effect=RuntimeError("llm exploded"),
            ),
        ):
            process_pending_commands(operator_config)

        cmd.refresh_from_db()
        assert cmd.status == "failed"
        assert "llm exploded" in cmd.error

    def test_security_triage_works_without_project(self) -> None:
        """A report pasted with no project attached still triages."""
        operator_config = MagicMock()
        report = SecurityReportFactory(title="orphan report", raw_text="")
        cmd = WorkerCommand.objects.create(
            command="run_security_triage",
            security_report=report,
        )

        with patch(
            "franktheunicorn.security.triage.triage_report", return_value=report
        ) as mock_triage:
            process_pending_commands(operator_config)

        cmd.refresh_from_db()
        assert cmd.status == "completed"
        assert mock_triage.call_args.args[1] is None

    def test_verify_exploit_dispatch(self) -> None:
        """The dashboard queues exploit verification; the worker runs it."""
        operator_config = MagicMock()
        project = ProjectFactory(owner="acme", repo="widgets")
        report = SecurityReportFactory(project=project, title="RCE via RPC", raw_text="...")
        cmd = WorkerCommand.objects.create(
            command="verify_exploit",
            security_report=report,
        )

        from franktheunicorn.security.exploit_verify import ExploitRun

        fake_run = ExploitRun(
            verdict="reproduced", branch="master", confidence=0.8, summary="Fired."
        )
        with patch(
            "franktheunicorn.security.exploit_verify.verify_exploit", return_value=fake_run
        ) as mock_verify:
            processed = process_pending_commands(operator_config)

        assert processed == 1
        cmd.refresh_from_db()
        assert cmd.status == "completed"
        assert "reproduced" in cmd.log
        mock_verify.assert_called_once_with(report, operator_config)

    def test_verify_exploit_decline_is_logged_at_info(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A gate that stops configured work logs why, at a level someone sees."""
        operator_config = MagicMock()
        report = SecurityReportFactory(title="orphan", raw_text="")
        cmd = WorkerCommand.objects.create(
            command="verify_exploit",
            security_report=report,
        )

        from franktheunicorn.security.exploit_verify import ExploitRun

        declined = ExploitRun(error="security_triage.exploit_verify.enabled is false")
        with (
            patch("franktheunicorn.security.exploit_verify.verify_exploit", return_value=declined),
            caplog.at_level(logging.INFO, logger="franktheunicorn.worker.commands"),
        ):
            process_pending_commands(operator_config)

        cmd.refresh_from_db()
        assert cmd.status == "completed"
        assert any("exploit_verify.enabled" in r.getMessage() for r in caplog.records)

    def test_evaluate_patch_dispatch(self) -> None:
        """The dashboard queues patch evaluation; the worker runs it."""
        operator_config = MagicMock()
        project = ProjectFactory(owner="acme", repo="widgets")
        report = SecurityReportFactory(
            project=project, title="Tighten foo validation", raw_text="...", proposed_patch="..."
        )
        cmd = WorkerCommand.objects.create(
            command="evaluate_patch",
            security_report=report,
        )

        from franktheunicorn.security.patch_eval import PatchEvalRun

        fake_run = PatchEvalRun(
            verdict="good",
            summary="A clean refactor on its merits.",
            raw_output="{...}",
            patch_assessment="correct and minimal",
            draft_ticket="SPARK-12345: Tighten foo validation",
            confidence=0.8,
        )
        with patch(
            "franktheunicorn.security.patch_eval.evaluate_patch", return_value=fake_run
        ) as mock_eval:
            processed = process_pending_commands(operator_config)

        assert processed == 1
        cmd.refresh_from_db()
        assert cmd.status == "completed"
        assert "good" in cmd.log
        mock_eval.assert_called_once_with(report, operator_config)

    def test_evaluate_patch_decline_is_logged_at_info(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A gate that stops configured work logs why, at a level someone sees."""
        operator_config = MagicMock()
        report = SecurityReportFactory(title="orphan", raw_text="")
        cmd = WorkerCommand.objects.create(
            command="evaluate_patch",
            security_report=report,
        )

        from franktheunicorn.security.patch_eval import PatchEvalRun

        declined = PatchEvalRun(error="security_triage.patch_eval.enabled is false")
        with (
            patch("franktheunicorn.security.patch_eval.evaluate_patch", return_value=declined),
            caplog.at_level(logging.INFO, logger="franktheunicorn.worker.commands"),
        ):
            process_pending_commands(operator_config)

        cmd.refresh_from_db()
        assert cmd.status == "completed"
        assert any("patch_eval.enabled" in r.getMessage() for r in caplog.records)

    def test_scan_introduced_cves_dispatch(self) -> None:
        """The scheduler queues a per-project introduced-CVE scan; the worker runs it."""
        operator_config = MagicMock()
        project = ProjectFactory(owner="apache", repo="spark")
        cmd = WorkerCommand.objects.create(
            command="scan_introduced_cves",
            kwargs={"project_id": project.pk},
        )

        from franktheunicorn.security.introduced_scan import IntroducedScanResult

        fake = IntroducedScanResult(
            cadence="daily",
            commit_range="last 2 day(s)",
            branch="master",
            commit="deadbeefcafe",
            agent="claude-code",
            duration_seconds=1.0,
            findings=[],
            finding_count=0,
            verified_count=0,
            raw_output="",
        )
        with patch(
            "franktheunicorn.security.introduced_scan.scan_project_for_introduced_cves",
            return_value=fake,
        ) as mock_scan:
            processed = process_pending_commands(operator_config)

        assert processed == 1
        cmd.refresh_from_db()
        assert cmd.status == "completed"
        assert "0 finding" in cmd.log
        mock_scan.assert_called_once()
        called_project = mock_scan.call_args.args[0]
        assert called_project.pk == project.pk
        assert mock_scan.call_args.args[1] is operator_config

    def test_scan_introduced_cves_decline_is_logged_at_info(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A declined scan (disabled, bad reviewer, etc.) is a successful command with a reason."""
        operator_config = MagicMock()
        project = ProjectFactory(owner="apache", repo="spark")
        cmd = WorkerCommand.objects.create(
            command="scan_introduced_cves",
            kwargs={"project_id": project.pk},
        )

        from franktheunicorn.security.introduced_scan import IntroducedScanResult

        declined = IntroducedScanResult(error="introduced_scan.enabled is false")
        with (
            patch(
                "franktheunicorn.security.introduced_scan.scan_project_for_introduced_cves",
                return_value=declined,
            ),
            caplog.at_level(logging.INFO, logger="franktheunicorn.worker.commands"),
        ):
            process_pending_commands(operator_config)

        cmd.refresh_from_db()
        assert cmd.status == "completed"
        assert any("introduced_scan.enabled" in r.getMessage() for r in caplog.records)

    def test_unknown_command_marked_failed(self, db_pr: PullRequest) -> None:
        operator_config = MagicMock()
        cmd = WorkerCommand.objects.create(
            command="run_dual_tests",  # use a valid choice for the field
            pull_request=db_pr,
        )
        # Bypass model validation by raw-updating the command field to a
        # value the dispatcher doesn't know about. Simulates a future
        # command type rolled out before the worker is upgraded.
        WorkerCommand.objects.filter(pk=cmd.pk).update(command="unknown_thing")

        process_pending_commands(operator_config)

        cmd.refresh_from_db()
        assert cmd.status == "failed"
        assert "Unknown WorkerCommand" in cmd.error

    def test_already_running_command_is_skipped(self, db_pr: PullRequest) -> None:
        operator_config = MagicMock()
        # A command already in flight must not be re-claimed mid-run by
        # select_for_update. (Rows orphaned by a *dead* worker are recovered
        # separately: requeue_interrupted_commands runs at worker startup.)
        cmd = WorkerCommand.objects.create(
            command="run_dual_tests",
            pull_request=db_pr,
        )
        WorkerCommand.objects.filter(pk=cmd.pk).update(status="running")

        with patch("franktheunicorn.worker.commands._dispatch") as mock_dispatch:
            process_pending_commands(operator_config)

        mock_dispatch.assert_not_called()

    def test_requeue_interrupted_commands(self, db_pr: PullRequest) -> None:
        from franktheunicorn.worker.commands import requeue_interrupted_commands

        orphaned = WorkerCommand.objects.create(
            command="run_dual_tests",
            pull_request=db_pr,
        )
        WorkerCommand.objects.filter(pk=orphaned.pk).update(status="running")
        # A different command, because unique_inflight_command_per_pr forbids two
        # in-flight rows of one kind per PR — which is the point of it.
        done = WorkerCommand.objects.create(
            command="run_agents",
            pull_request=db_pr,
        )
        WorkerCommand.objects.filter(pk=done.pk).update(status="completed")

        count = requeue_interrupted_commands()

        assert count == 1
        orphaned.refresh_from_db()
        done.refresh_from_db()
        assert orphaned.status == "pending"
        assert orphaned.started_at is None
        assert done.status == "completed"

    def test_keyboard_interrupt_marks_command_failed(self, db_pr: PullRequest) -> None:
        """SIGTERM (KeyboardInterrupt) mid-dispatch must not strand the row
        in status="running" — the worker converts SIGTERM to
        KeyboardInterrupt, which except Exception does not catch."""
        import pytest

        operator_config = MagicMock()
        cmd = WorkerCommand.objects.create(
            command="run_dual_tests",
            pull_request=db_pr,
        )

        with (
            patch(
                "franktheunicorn.worker.commands._dispatch",
                side_effect=KeyboardInterrupt,
            ),
            pytest.raises(KeyboardInterrupt),
        ):
            process_pending_commands(operator_config)

        cmd.refresh_from_db()
        assert cmd.status == "failed"
        assert "Interrupted" in cmd.error
        assert cmd.finished_at is not None

    def test_processes_in_creation_order(self, db_pr: PullRequest) -> None:
        operator_config = MagicMock()
        first = WorkerCommand.objects.create(command="run_dual_tests", pull_request=db_pr)
        second = WorkerCommand.objects.create(command="run_agents", pull_request=db_pr)

        order: list[int] = []

        def record(cmd, _opc):
            order.append(cmd.pk)

        with patch("franktheunicorn.worker.commands._dispatch", side_effect=record):
            process_pending_commands(operator_config)

        assert order == [first.pk, second.pk]


@pytest.mark.django_db
class TestCommandPriority:
    """A shared FIFO queue makes the operator wait behind every bulk import.

    One archive imported with --triage is a thousand run_security_triage rows, at
    an NVD lookup plus two LLM calls each. Force Run Agents is a click with
    someone watching, and it used to land behind all of them.
    """

    def test_interactive_runs_before_bulk(self, db_pr: PullRequest) -> None:
        from franktheunicorn.security.queue import PRIORITY_INTERACTIVE

        operator_config = MagicMock()
        bulk = [
            WorkerCommand.objects.create(
                command="run_security_triage", security_report=SecurityReportFactory()
            )
            for _ in range(3)
        ]
        clicked = WorkerCommand.objects.create(
            command="run_agents", pull_request=db_pr, priority=PRIORITY_INTERACTIVE
        )

        order: list[int] = []
        with patch(
            "franktheunicorn.worker.commands._dispatch",
            side_effect=lambda cmd, _opc: order.append(cmd.pk),
        ):
            process_pending_commands(operator_config)

        assert order[0] == clicked.pk, "the click goes first"
        assert sorted(order[1:]) == sorted(c.pk for c in bulk)

    def test_a_click_mid_drain_jumps_the_rest_of_the_batch(self, db_pr: PullRequest) -> None:
        """The drain used to snapshot the pending set up front, which fixed the
        running order at the moment it started — so a click that arrived while a
        backlog was draining went to the back of it whatever its priority."""
        from franktheunicorn.security.queue import PRIORITY_INTERACTIVE

        operator_config = MagicMock()
        bulk = [
            WorkerCommand.objects.create(
                command="run_security_triage", security_report=SecurityReportFactory()
            )
            for _ in range(4)
        ]
        clicked: list[int] = []
        order: list[int] = []

        def record(cmd, _opc):
            order.append(cmd.pk)
            if len(order) == 1:
                # The operator clicks Force Run while the first bulk item runs.
                row = WorkerCommand.objects.create(
                    command="run_agents", pull_request=db_pr, priority=PRIORITY_INTERACTIVE
                )
                clicked.append(row.pk)

        with patch("franktheunicorn.worker.commands._dispatch", side_effect=record):
            process_pending_commands(operator_config)

        assert order[1] == clicked[0], "next up, not last"
        assert len(order) == len(bulk) + 1

    def test_a_drain_is_bounded_so_the_poll_cycle_keeps_its_turn(self) -> None:
        """An unbounded drain sat in one call for a thousand triage runs, during
        which the cycle made no progress and a SIGTERM waited."""
        from franktheunicorn.worker.commands import MAX_COMMANDS_PER_DRAIN

        operator_config = MagicMock()
        for _ in range(MAX_COMMANDS_PER_DRAIN + 5):
            WorkerCommand.objects.create(
                command="run_security_triage", security_report=SecurityReportFactory()
            )

        with patch("franktheunicorn.worker.commands._dispatch"):
            processed = process_pending_commands(operator_config)

        assert processed == MAX_COMMANDS_PER_DRAIN
        assert WorkerCommand.objects.filter(status="pending").count() == 5

    def test_deadline_stops_claiming_new_commands(self) -> None:
        """A count budget cannot express "hand the worker back after N seconds":
        a re-review sweep is 20 minutes per row, and a 20-row count-budgeted
        drain in the poll sleep window wedges the next poll behind the whole
        backlog. The deadline bounds *starts*, so the drain takes at most the
        budget plus one command that overruns it."""
        operator_config = MagicMock()
        for _ in range(4):
            WorkerCommand.objects.create(
                command="run_security_triage", security_report=SecurityReportFactory()
            )

        def slow_dispatch(cmd: WorkerCommand, _op: Any) -> None:
            time.sleep(0.25)

        with (
            patch("franktheunicorn.worker.commands._dispatch", side_effect=slow_dispatch),
            patch("franktheunicorn.security.triage.triage_backends_alive", return_value=True),
        ):
            processed = process_pending_commands(operator_config, deadline_seconds=0.1)

        # The first claim starts before the deadline; the 0.25s run blows past
        # it, and the second claim must not happen.
        assert processed == 1
        assert WorkerCommand.objects.filter(status="pending").count() == 3

    def test_deadline_none_keeps_the_count_budget(self) -> None:
        operator_config = MagicMock()
        for _ in range(3):
            WorkerCommand.objects.create(
                command="run_security_triage", security_report=SecurityReportFactory()
            )
        with patch("franktheunicorn.worker.commands._dispatch"):
            processed = process_pending_commands(operator_config)
        assert processed == 3

    def test_the_backlog_still_drains_across_calls(self) -> None:
        operator_config = MagicMock()
        for _ in range(3):
            WorkerCommand.objects.create(
                command="run_security_triage", security_report=SecurityReportFactory()
            )

        with patch("franktheunicorn.worker.commands._dispatch"):
            process_pending_commands(operator_config, limit=2)
            process_pending_commands(operator_config, limit=2)

        assert WorkerCommand.objects.filter(status="pending").count() == 0


@pytest.mark.django_db
class TestCommandCostTier:
    """Within a priority band, a cheap command jumps an expensive one queued
    earlier — so a bulk import's git-only version scans (minutes, free) don't
    sit behind the whole agent-verify backlog (hours, real money). FIFO still
    orders commands of the same tier."""

    def test_cheap_scan_jumps_expensive_verify_queued_earlier(self) -> None:
        """The pain case: verify_security_report queued first, map_report_versions
        queued after. Without the tier key, FIFO runs verify first and the
        version info waits behind the whole verify backlog."""
        operator_config = MagicMock()
        report = SecurityReportFactory()
        # Same priority (bulk), verify queued first.
        WorkerCommand.objects.create(
            command="verify_security_report", security_report=report, priority=0
        )
        WorkerCommand.objects.create(
            command="map_report_versions", security_report=report, priority=0
        )

        order: list[str] = []

        def record(cmd: WorkerCommand, _opc: Any) -> None:
            order.append(cmd.command)

        with patch("franktheunicorn.worker.commands._dispatch", side_effect=record):
            process_pending_commands(operator_config)

        assert order == ["map_report_versions", "verify_security_report"]

    def test_fifo_holds_within_the_same_tier(self) -> None:
        """Two expensive commands keep creation order — the tier key only
        separates tiers, it doesn't replace FIFO within one."""
        operator_config = MagicMock()
        first = WorkerCommand.objects.create(
            command="run_dual_tests", pull_request=PullRequestFactory(), priority=0
        )
        second = WorkerCommand.objects.create(
            command="run_agents", pull_request=PullRequestFactory(), priority=0
        )

        order: list[int] = []

        with patch(
            "franktheunicorn.worker.commands._dispatch",
            side_effect=lambda cmd, _opc: order.append(cmd.pk),
        ):
            process_pending_commands(operator_config)

        assert order == [first.pk, second.pk]

    def test_priority_still_beats_tier(self) -> None:
        """An interactive (priority 100) expensive command still beats a bulk
        (priority 0) cheap one — tier is only the secondary key."""
        from franktheunicorn.security.queue import PRIORITY_INTERACTIVE

        operator_config = MagicMock()
        report = SecurityReportFactory()
        cheap_bulk = WorkerCommand.objects.create(
            command="map_report_versions", security_report=report, priority=0
        )
        clicked = WorkerCommand.objects.create(
            command="run_agents", pull_request=PullRequestFactory(), priority=PRIORITY_INTERACTIVE
        )

        order: list[int] = []

        with patch(
            "franktheunicorn.worker.commands._dispatch",
            side_effect=lambda cmd, _opc: order.append(cmd.pk),
        ):
            process_pending_commands(operator_config)

        assert order[0] == clicked.pk, "the click goes first, tier notwithstanding"
        assert order[1] == cheap_bulk.pk

    def test_unknown_command_defaults_to_expensive_tier(self) -> None:
        """A command not in the tier dict waits (tier 2), so a known cheap
        command queued after it still jumps it."""
        operator_config = MagicMock()
        report = SecurityReportFactory()
        WorkerCommand.objects.create(command="some-new-command", security_report=report, priority=0)
        WorkerCommand.objects.create(
            command="map_report_versions", security_report=report, priority=0
        )

        order: list[str] = []

        def record(cmd: WorkerCommand, _opc: Any) -> None:
            order.append(cmd.command)

        with patch("franktheunicorn.worker.commands._dispatch", side_effect=record):
            process_pending_commands(operator_config)

        assert order == ["map_report_versions", "some-new-command"]


@pytest.mark.django_db
class TestInFlightDedup:
    """Force Run Agents is a 30-120s pipeline behind a button that says "reload in
    a few minutes", so an impatient operator used to queue a run per click."""

    def test_a_second_click_does_not_queue_a_second_run(self, db_pr: PullRequest) -> None:
        from franktheunicorn.security.queue import queue_command

        assert queue_command("run_agents", pull_request=db_pr) is True
        assert queue_command("run_agents", pull_request=db_pr) is False
        assert WorkerCommand.objects.filter(command="run_agents").count() == 1

    def test_a_different_command_on_the_same_pr_is_fine(self, db_pr: PullRequest) -> None:
        from franktheunicorn.security.queue import queue_command

        assert queue_command("run_agents", pull_request=db_pr) is True
        assert queue_command("run_dual_tests", pull_request=db_pr) is True

    def test_the_same_command_on_another_pr_is_fine(self, db_pr: PullRequest) -> None:
        from franktheunicorn.security.queue import queue_command

        other = PullRequestFactory(project=db_pr.project, number=db_pr.number + 1)

        assert queue_command("run_agents", pull_request=db_pr) is True
        assert queue_command("run_agents", pull_request=other) is True

    def test_a_finished_run_does_not_block_a_new_one(self, db_pr: PullRequest) -> None:
        from franktheunicorn.security.queue import queue_command

        queue_command("run_agents", pull_request=db_pr)
        WorkerCommand.objects.filter(command="run_agents").update(status="completed")

        assert queue_command("run_agents", pull_request=db_pr) is True

    def test_exactly_one_target_is_required(self, db_pr: PullRequest) -> None:
        from franktheunicorn.security.queue import queue_command

        with pytest.raises(ValueError, match="exactly one"):
            queue_command("run_agents")
        with pytest.raises(ValueError, match="exactly one"):
            queue_command("run_agents", SecurityReportFactory(), pull_request=db_pr)


@pytest.mark.django_db
class TestConcurrentClaim:
    """The multi-threaded bulk pool can have N threads racing for the same row.

    ``select_for_update`` is a no-op on SQLite (first-class here), so the claim
    has to be a conditional UPDATE — ``WHERE status='pending'`` — with the
    rowcount deciding who won. A second claim after the row left ``pending``
    gets None, which is what makes N pool threads safe: the loser sees the
    status flip and backs off. (A true two-thread race is hard to test under
    pytest-django's per-test transaction wrapping — the threads write through
    their own connections and the outer test transaction's snapshot is what
    locks — so this pins the property the claim has to hold, not the wiring.)
    """

    def test_a_second_claim_after_the_first_flipped_to_running_is_none(
        self, db_pr: PullRequest
    ) -> None:
        from franktheunicorn.worker.commands import _claim_command

        cmd = WorkerCommand.objects.create(command="run_dual_tests", pull_request=db_pr)
        first = _claim_command(cmd.pk)
        assert first is not None
        assert first.status == "running"

        # The row is no longer pending, so the conditional UPDATE matches
        # zero rows — this is the loser's view in the race.
        assert _claim_command(cmd.pk) is None

    def test_a_second_claim_after_completion_is_none(self, db_pr: PullRequest) -> None:
        from franktheunicorn.worker.commands import _claim_command

        cmd = WorkerCommand.objects.create(command="run_dual_tests", pull_request=db_pr)
        assert _claim_command(cmd.pk) is not None
        WorkerCommand.objects.filter(pk=cmd.pk).update(status="completed")
        assert _claim_command(cmd.pk) is None

    def test_a_claim_on_a_missing_row_is_none(self) -> None:
        from franktheunicorn.worker.commands import _claim_command

        assert _claim_command(999_999) is None


class TestForgeClientFor:
    """``_forge_client_for`` builds the project's forge client for the dashboard
    "Force Run Agents" path, or returns None when the forge can't be resolved —
    a diff-fetch setup problem must never hard-fail the trigger."""

    def test_builds_client_for_registered_forge(self) -> None:
        from franktheunicorn.backends.github import GitHubClient
        from franktheunicorn.config.models import (
            ForgeRegistryEntry,
            OperatorConfig,
            ProjectConfig,
        )
        from franktheunicorn.worker.commands import _forge_client_for

        oc = OperatorConfig(forges=[ForgeRegistryEntry(name="github", type="github", token="t")])
        pc = ProjectConfig(owner="acme", repo="widgets", forge="github")

        assert isinstance(_forge_client_for(pc, oc), GitHubClient)

    def test_returns_none_for_unregistered_forge(self) -> None:
        from franktheunicorn.config.models import OperatorConfig, ProjectConfig
        from franktheunicorn.worker.commands import _forge_client_for

        oc = OperatorConfig(forges=[])
        pc = ProjectConfig(owner="acme", repo="widgets", forge="ghe-internal")

        assert _forge_client_for(pc, oc) is None


class TestMidCycleDrain:
    """``_drain_worker_commands`` keeps operator-triggered work responsive.

    Without it, a queued security triage waits for the whole poll cycle to
    finish, which on a busy repo is minutes — while the dashboard promises
    "within seconds".
    """

    @pytest.mark.django_db
    def test_drains_pending_commands(self) -> None:
        from franktheunicorn.worker import runner

        operator_config = MagicMock()
        # django_db because the drain now also sweeps commands stuck in 'running'
        # before claiming new ones, which is a real query.
        with patch(
            "franktheunicorn.worker.commands.process_pending_commands",
            return_value=2,
        ) as mock_process:
            runner._drain_worker_commands(operator_config)

        mock_process.assert_called_once_with(
            operator_config, min_priority=None, deadline_seconds=None
        )

    @pytest.mark.django_db
    def test_the_drain_sweeps_stuck_commands_before_claiming_new_ones(self) -> None:
        """Order matters: a row stuck in 'running' dedups every retry of that
        command, so it has to be cleared before the queue is asked for work."""
        from franktheunicorn.worker import runner

        with (
            patch("franktheunicorn.worker.commands.fail_stuck_commands") as mock_sweep,
            patch(
                "franktheunicorn.worker.commands.process_pending_commands", return_value=0
            ) as mock_process,
        ):
            runner._drain_worker_commands(MagicMock())

        mock_sweep.assert_called_once()
        assert mock_sweep.call_count == 1
        mock_process.assert_called_once()

    def test_no_operator_config_is_a_noop(self) -> None:
        from franktheunicorn.worker import runner

        with patch("franktheunicorn.worker.commands.process_pending_commands") as mock_process:
            runner._drain_worker_commands(None)

        mock_process.assert_not_called()

    @pytest.mark.django_db
    def test_cycle_drains_even_with_nothing_to_poll(self) -> None:
        """The steady state is an empty poll, and that's when this matters.

        With the unchanged-PR skip, poll_project returns [] for every project,
        so a drain that only ran per-PR would never fire — while the cycle
        still does the mention scan, the backfill and the alert sweep.
        """
        from franktheunicorn.config.models import OperatorConfig
        from franktheunicorn.worker import runner

        operator_config = OperatorConfig(github_username="holdenk")
        with patch.object(runner, "_drain_worker_commands") as mock_drain:
            runner._run_cycle({}, [], "holdenk", operator_config)

        assert mock_drain.call_count >= 1
        assert mock_drain.call_args.args == (operator_config,)

    def test_failure_does_not_abort_the_poll(self) -> None:
        from franktheunicorn.worker import runner

        with patch(
            "franktheunicorn.worker.commands.process_pending_commands",
            side_effect=RuntimeError("db locked"),
        ):
            runner._drain_worker_commands(MagicMock())  # must not raise


@pytest.mark.django_db
class TestBackfillEligibility:
    """A skipped PR with no drafts must stay reviewable.

    The poller's unchanged-PR skip means process_pr never sees it, so if the
    backfill also excludes it, nothing reviews it until upstream moves.
    """

    def test_skipped_pr_without_drafts_reaches_the_backfill(self) -> None:
        from franktheunicorn.config.models import ProjectConfig
        from franktheunicorn.worker import runner

        pr = PullRequestFactory(
            project=ProjectFactory(owner="apache", repo="spark"),
            number=42,
            title="ingested by lookup_pr, never reviewed",
            state="open",
            base_sha="a" * 40,
            score_breakdown={"x": 1},
        )
        pc = ProjectConfig(owner="apache", repo="spark")

        seen: list[int] = []

        def fake_process_pr(pr_arg, *args: Any, **kwargs: Any):
            seen.append(pr_arg.pk)
            return []

        with (
            patch("franktheunicorn.config.loader.get_project_config", return_value=pc),
            patch("franktheunicorn.worker.runner.process_pr", side_effect=fake_process_pr),
        ):
            runner._backfill_unreviewed_prs(
                already_polled_pks=set(),  # the poll skipped it, so it isn't here
                project_configs=[pc],
                operator_config=None,
                disabled_backends=frozenset(),
                diff_http=MagicMock(),
            )

        assert seen == [pr.pk]

    def test_backfill_receives_the_projects_clone(self) -> None:
        """Without a repo_path the backfill's agent CLIs skip and every
        backfilled PR records no-checkout forever — a phantom dark backend
        indistinguishable from a real outage."""
        from pathlib import Path

        from franktheunicorn.config.models import ProjectConfig
        from franktheunicorn.worker import runner

        PullRequestFactory(
            project=ProjectFactory(owner="apache", repo="spark"),
            number=43,
            title="backfill needs the clone",
            state="open",
            base_sha="a" * 40,
            score_breakdown={"x": 1},
        )
        pc = ProjectConfig(owner="apache", repo="spark")

        paths: list[object] = []

        def fake_process_pr(pr_arg, *args: Any, **kwargs: Any):
            paths.append(kwargs.get("repo_path"))
            return []

        with (
            patch("franktheunicorn.config.loader.get_project_config", return_value=pc),
            patch("franktheunicorn.worker.runner.process_pr", side_effect=fake_process_pr),
        ):
            runner._backfill_unreviewed_prs(
                already_polled_pks=set(),
                project_configs=[pc],
                operator_config=None,
                disabled_backends=frozenset(),
                diff_http=MagicMock(),
                repo_paths={"apache/spark": Path("/repos/apache/spark")},
            )

        assert paths == [Path("/repos/apache/spark")]


@pytest.mark.django_db
class TestStuckCommands:
    """The gap requeue_interrupted_commands leaves.

    That one clears rows orphaned by a *crash*, and only at startup. A handler that
    hangs in a worker that stays up left its row 'running' forever, and the
    in-flight constraint then deduped every retry of that command — the operator was
    told "Reused in-flight" for a run that would never finish. started_at was
    already recorded and nothing read it.
    """

    def _running(self, *, age_seconds: int) -> WorkerCommand:
        report = SecurityReportFactory()
        cmd = WorkerCommand.objects.create(
            command="run_security_triage", security_report=report, status="running"
        )
        WorkerCommand.objects.filter(pk=cmd.pk).update(
            started_at=timezone.now() - timedelta(seconds=age_seconds)
        )
        cmd.refresh_from_db()
        return cmd

    def test_a_command_running_past_the_timeout_is_failed(self) -> None:
        from franktheunicorn.worker.commands import (
            STUCK_COMMAND_TIMEOUT_SECONDS,
            fail_stuck_commands,
        )

        cmd = self._running(age_seconds=STUCK_COMMAND_TIMEOUT_SECONDS + 60)

        assert fail_stuck_commands() == 1

        cmd.refresh_from_db()
        assert cmd.status == "failed"
        assert "gave up" in cmd.error
        assert cmd.finished_at is not None

    def test_a_command_inside_the_timeout_is_left_alone(self) -> None:
        from franktheunicorn.worker.commands import (
            STUCK_COMMAND_TIMEOUT_SECONDS,
            fail_stuck_commands,
        )

        cmd = self._running(age_seconds=STUCK_COMMAND_TIMEOUT_SECONDS - 60)

        assert fail_stuck_commands() == 0

        cmd.refresh_from_db()
        assert cmd.status == "running"

    def test_failing_it_frees_the_button_again(self) -> None:
        """The point of the whole thing: the in-flight constraint dedups against
        pending/running, so until that row moves the operator's click does nothing."""
        from franktheunicorn.security import queue
        from franktheunicorn.worker.commands import (
            STUCK_COMMAND_TIMEOUT_SECONDS,
            fail_stuck_commands,
        )

        cmd = self._running(age_seconds=STUCK_COMMAND_TIMEOUT_SECONDS + 60)
        report = cmd.security_report
        assert report is not None
        assert queue.queue_triage(report) is False  # deduped against the hung row

        fail_stuck_commands()

        assert queue.queue_triage(report) is True

    def test_a_row_with_no_started_at_is_not_swept(self) -> None:
        """Belt and braces: requeue_interrupted_commands nulls started_at when it
        requeues, and a pending row is not this function's business."""
        from franktheunicorn.worker.commands import fail_stuck_commands

        report = SecurityReportFactory()
        cmd = WorkerCommand.objects.create(
            command="run_security_triage", security_report=report, status="running"
        )
        WorkerCommand.objects.filter(pk=cmd.pk).update(started_at=None)

        assert fail_stuck_commands() == 0

    def test_it_names_the_target_in_the_log(self, caplog: Any) -> None:
        """The queryset is empty afterwards, so the log line is the only record of
        which target got abandoned."""
        from franktheunicorn.worker.commands import (
            STUCK_COMMAND_TIMEOUT_SECONDS,
            fail_stuck_commands,
        )

        cmd = self._running(age_seconds=STUCK_COMMAND_TIMEOUT_SECONDS + 60)

        with caplog.at_level(logging.WARNING):
            fail_stuck_commands()

        assert f"#{cmd.pk}" in caplog.text
        assert "run_security_triage" in caplog.text


@pytest.mark.django_db
class TestInteractiveDrain:
    """The interactive thread must not get stuck behind the bulk backlog."""

    def test_min_priority_skips_bulk_rows(self, db_pr: PullRequest) -> None:
        from franktheunicorn.security.queue import PRIORITY_BULK, PRIORITY_INTERACTIVE

        # Separate PRs: the queue's in-flight dedup allows one pending row per
        # (command, target), so both rows on one PR is not a reachable state.
        bulk = WorkerCommand.objects.create(
            command="run_dual_tests", pull_request=db_pr, priority=PRIORITY_BULK
        )
        interactive = WorkerCommand.objects.create(
            command="run_dual_tests",
            pull_request=PullRequestFactory(project=db_pr.project, number=db_pr.number + 1),
            priority=PRIORITY_INTERACTIVE,
        )

        with patch("franktheunicorn.worker.commands._dispatch") as dispatch:
            processed = process_pending_commands(MagicMock(), min_priority=PRIORITY_INTERACTIVE)

        assert processed == 1
        ran = [call.args[0].pk for call in dispatch.call_args_list]
        assert ran == [interactive.pk]
        bulk.refresh_from_db()
        assert bulk.status == "pending"

    def test_max_priority_skips_interactive_rows(self, db_pr: PullRequest) -> None:
        """The bulk pool's max_priority is an exclusive upper bound: it claims
        bulk rows but never steals a button press from the interactive thread."""
        from franktheunicorn.security.queue import PRIORITY_BULK, PRIORITY_INTERACTIVE

        bulk = WorkerCommand.objects.create(
            command="run_dual_tests", pull_request=db_pr, priority=PRIORITY_BULK
        )
        interactive = WorkerCommand.objects.create(
            command="run_dual_tests",
            pull_request=PullRequestFactory(project=db_pr.project, number=db_pr.number + 1),
            priority=PRIORITY_INTERACTIVE,
        )

        with patch("franktheunicorn.worker.commands._dispatch") as dispatch:
            processed = process_pending_commands(MagicMock(), max_priority=PRIORITY_INTERACTIVE)

        assert processed == 1
        ran = [call.args[0].pk for call in dispatch.call_args_list]
        assert ran == [bulk.pk]
        interactive.refresh_from_db()
        assert interactive.status == "pending"

    def test_mid_cycle_drain_forwards_its_filters(self, db_pr: PullRequest) -> None:
        """The in-cycle drains pass min_priority (interactive) and the sleep
        window passes deadline_seconds (bulk, bounded); neither is optional in
        the wiring, so a regression here shows up as starvation again."""
        from franktheunicorn.security.queue import PRIORITY_INTERACTIVE
        from franktheunicorn.worker.runner import _drain_worker_commands

        with (
            patch("franktheunicorn.worker.commands.fail_stuck_commands"),
            patch("franktheunicorn.worker.commands.process_pending_commands") as process,
        ):
            _drain_worker_commands(MagicMock(), min_priority=PRIORITY_INTERACTIVE)
            _drain_worker_commands(MagicMock(), deadline_seconds=300)
            _drain_worker_commands(None)  # no config: no call at all

        first, second = process.call_args_list[:2]
        assert first.kwargs["min_priority"] == PRIORITY_INTERACTIVE
        assert second.kwargs["deadline_seconds"] == 300
        assert process.call_count == 2

    def test_each_pass_closes_its_connection_then_the_event_stops_the_loop(self) -> None:
        """A per-thread SQLite handle left open sits across the cycle's writes."""
        import threading

        from franktheunicorn.security.queue import PRIORITY_INTERACTIVE
        from franktheunicorn.worker.runner import _interactive_drain_loop

        stop = threading.Event()

        def _once(*_a: Any, **_k: Any) -> int:
            stop.set()
            return 0

        with (
            patch(
                "franktheunicorn.worker.commands.process_pending_commands", side_effect=_once
            ) as drain,
            patch("django.db.connection.close") as close,
        ):
            _interactive_drain_loop(MagicMock(), stop)

        assert drain.call_count == 1
        assert drain.call_args.kwargs["min_priority"] == PRIORITY_INTERACTIVE
        assert close.call_count == 1

    def test_a_failing_command_does_not_kill_the_thread(self) -> None:
        """This thread dying silently is worse than the delay it exists to fix."""
        import threading

        from franktheunicorn.worker.runner import _interactive_drain_loop

        stop = threading.Event()
        calls: list[int] = []

        def _boom(*_a: Any, **_k: Any) -> int:
            calls.append(1)
            if len(calls) >= 2:
                stop.set()
            msg = "database is locked"
            raise RuntimeError(msg)

        with (
            patch("franktheunicorn.worker.commands.process_pending_commands", side_effect=_boom),
            patch("franktheunicorn.worker.runner.INTERACTIVE_POLL_SECONDS", 0),
            patch("django.db.connection.close"),
        ):
            _interactive_drain_loop(MagicMock(), stop)

        assert len(calls) == 2


class TestPollSecurityRechecks:
    """The handler stays short and hands the waiting back to the queue.

    It is queued at PRIORITY_INTERACTIVE, and the runner gives that priority a
    dedicated thread precisely so a click does not sit behind bulk work. The old
    handler blocked in a poll loop until ``recheck_timeout_seconds`` — 3600 by
    default, nearly all of it asleep — which parked that thread for the hour.
    """

    @pytest.mark.django_db
    def test_runs_still_going_are_re_queued(self) -> None:
        cmd = WorkerCommand.objects.create(command="poll_security_rechecks", status="running")
        with (
            patch(
                "franktheunicorn.security.recheck.poll_rechecks",
                return_value=(0, 0, 2),
            ),
            patch("franktheunicorn.worker.commands.time.sleep") as mock_sleep,
        ):
            _dispatch(cmd, make_operator_config())
        assert "2 still running" in cmd.log
        assert "re-queued" in cmd.log
        # Its own running row must not count as the in-flight poll, or every pass
        # after the first would decline and the runs would go unread.
        assert WorkerCommand.objects.filter(
            command="poll_security_rechecks", status="pending"
        ).exists()
        # One sleep, so the requeued row is not claimed instantly in a hot loop.
        assert mock_sleep.called

    @pytest.mark.django_db
    def test_a_finished_batch_is_not_re_queued(self) -> None:
        cmd = WorkerCommand.objects.create(command="poll_security_rechecks", status="running")
        with (
            patch(
                "franktheunicorn.security.recheck.poll_rechecks",
                return_value=(3, 1, 0),
            ),
            patch("franktheunicorn.worker.commands.time.sleep") as mock_sleep,
        ):
            _dispatch(cmd, make_operator_config())
        assert "3 finished, 1 failed" in cmd.log
        assert "re-queued" not in cmd.log
        assert not mock_sleep.called
        assert not WorkerCommand.objects.filter(
            command="poll_security_rechecks", status="pending"
        ).exists()

    @pytest.mark.django_db
    def test_nothing_launched_says_so(self) -> None:
        cmd = WorkerCommand.objects.create(command="poll_security_rechecks", status="running")
        with patch(
            "franktheunicorn.security.recheck.poll_rechecks",
            return_value=(0, 0, 0),
        ):
            _dispatch(cmd, make_operator_config())
        assert "nothing to wait on" in cmd.log


class TestGitSweepHandlers:
    """The two targetless git sweeps. One command, every project.

    Targetless because the expensive part — the fetch and the branch walk — is
    per project, and one command per report would pay for it several hundred
    times over.
    """

    @pytest.mark.django_db
    def test_the_branch_sweep_covers_every_project_and_logs_each(self) -> None:
        from franktheunicorn.security.branch_scan import BranchMatchRun
        from tests.factories import ProjectFactory, SecurityReportFactory

        first, second = ProjectFactory(), ProjectFactory()
        SecurityReportFactory(project=first)
        SecurityReportFactory(project=second)
        cmd = WorkerCommand.objects.create(command="match_security_branches", status="running")

        with patch(
            "franktheunicorn.security.branch_scan.match_fix_branches",
            side_effect=lambda p, _c, **_kw: BranchMatchRun(project=p.full_name, applied=1),
        ) as matcher:
            _dispatch(cmd, make_operator_config())

        assert matcher.call_count == 2
        assert first.full_name in cmd.log
        assert second.full_name in cmd.log
        # Not by accident: a stub that raised would also log the project names.
        assert "the sweep raised" not in cmd.log

    @pytest.mark.django_db
    def test_a_scoped_sweep_covers_only_that_agents_projects_and_passes_the_scope(self) -> None:
        from franktheunicorn.security.branch_scan import BranchMatchRun
        from tests.factories import ProjectFactory, SecurityReportFactory

        agents, persons = ProjectFactory(), ProjectFactory()
        SecurityReportFactory(project=agents, source_agent="xbow")
        SecurityReportFactory(project=persons, source_agent="")
        cmd = WorkerCommandFactory(
            command="match_security_branches", status="running", kwargs={"agent_scope": "xbow"}
        )

        with patch(
            "franktheunicorn.security.branch_scan.match_fix_branches",
            side_effect=lambda p, _c, **_kw: BranchMatchRun(project=p.full_name, applied=1),
        ) as matcher:
            _dispatch(cmd, make_operator_config())

        assert matcher.call_count == 1
        assert matcher.call_args.args[0] == agents
        assert matcher.call_args.kwargs == {"agent_scope": "xbow"}
        assert persons.full_name not in cmd.log

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        ("command", "target"),
        [
            ("scan_security_fixed", "franktheunicorn.security.branch_scan.scan_already_fixed"),
            ("check_fixes_landed", "franktheunicorn.security.fix_landed.check_project_fixes"),
            ("check_cve_fixes_landed", "franktheunicorn.security.fix_landed.check_cve_fixes"),
        ],
    )
    def test_every_sweep_hands_its_scope_to_the_per_project_function(
        self, command: str, target: str
    ) -> None:
        """Not just the branch match: a handler that dropped the kwarg would sweep
        the whole project while the flash said one agent's reports."""
        from franktheunicorn.security.branch_scan import BranchMatchRun
        from tests.factories import SecurityReportFactory

        SecurityReportFactory(source_agent="xbow")
        cmd = WorkerCommandFactory(
            command=command, status="running", kwargs={"agent_scope": "xbow"}
        )

        with patch(
            target,
            side_effect=lambda p, _c, **_kw: BranchMatchRun(project=p.full_name),
        ) as sweep:
            _dispatch(cmd, make_operator_config())

        assert sweep.call_count == 1
        assert sweep.call_args.kwargs == {"agent_scope": "xbow"}

    @pytest.mark.django_db
    def test_a_scope_that_does_not_parse_sweeps_nothing(self) -> None:
        """Refused, never widened to every report."""
        from tests.factories import SecurityReportFactory

        SecurityReportFactory()
        cmd = WorkerCommandFactory(
            command="scan_security_fixed", status="running", kwargs={"agent_scope": "&&&"}
        )

        with patch("franktheunicorn.security.branch_scan.scan_already_fixed") as scanner:
            _dispatch(cmd, make_operator_config())

        assert not scanner.called
        assert "doesn't parse" in cmd.log

    @pytest.mark.django_db
    def test_a_scope_with_no_reports_says_so_with_the_scope(self) -> None:
        from tests.factories import SecurityReportFactory

        SecurityReportFactory(source_agent="")
        cmd = WorkerCommandFactory(
            command="check_fixes_landed", status="running", kwargs={"agent_scope": "xbow"}
        )

        with patch("franktheunicorn.security.fix_landed.check_project_fixes") as checker:
            _dispatch(cmd, make_operator_config())

        assert not checker.called
        assert "(reports from agent xbow)" in cmd.log

    @pytest.mark.django_db
    def test_the_fixed_sweep_covers_every_project(self) -> None:
        from franktheunicorn.security.branch_scan import FixedScanRun
        from tests.factories import ProjectFactory, SecurityReportFactory

        project = ProjectFactory()
        SecurityReportFactory(project=project)
        cmd = WorkerCommand.objects.create(command="scan_security_fixed", status="running")

        with patch(
            "franktheunicorn.security.branch_scan.scan_already_fixed",
            side_effect=lambda p, _c, **_kw: FixedScanRun(project=p.full_name, fixed=2),
        ) as scanner:
            _dispatch(cmd, make_operator_config())

        assert scanner.call_count == 1
        assert "2 likely fixed" in cmd.log

    @pytest.mark.django_db
    def test_one_project_raising_keeps_the_others_results(self) -> None:
        """The whole comprehension used to be evaluated before `cmd.log` was
        assigned, so project 57 of 60 raising lost the 56 that had finished. The
        sweeps promise they never raise; nothing enforces that, and a promise is
        not a reason to throw away an hour of git."""
        from franktheunicorn.security.branch_scan import BranchMatchRun
        from tests.factories import ProjectFactory, SecurityReportFactory

        good, bad = ProjectFactory(), ProjectFactory()
        SecurityReportFactory(project=good)
        SecurityReportFactory(project=bad)
        cmd = WorkerCommand.objects.create(command="match_security_branches", status="running")

        def _one_explodes(project: Any, _config: Any, **_kw: Any) -> BranchMatchRun:
            if project.pk == bad.pk:
                raise OSError("prepare_repo blew up")
            return BranchMatchRun(project=project.full_name, applied=1)

        with patch(
            "franktheunicorn.security.branch_scan.match_fix_branches", side_effect=_one_explodes
        ):
            _dispatch(cmd, make_operator_config())

        assert good.full_name in cmd.log
        assert "the sweep raised" in cmd.log

    @pytest.mark.django_db
    def test_an_empty_backlog_says_so_rather_than_looking_like_a_clean_sweep(self) -> None:
        """Zero projects and zero findings must not read the same."""
        cmd = WorkerCommand.objects.create(command="match_security_branches", status="running")

        with patch("franktheunicorn.security.branch_scan.match_fix_branches") as matcher:
            _dispatch(cmd, make_operator_config())

        assert not matcher.called
        assert "no project has an open security report" in cmd.log


class TestFixLandedHandlers:
    @pytest.mark.django_db
    def test_the_per_report_handler_logs_the_verdict(self) -> None:
        report = SecurityReportFactory(fix_branch_sha="abc123")
        cmd = WorkerCommand.objects.create(
            command="check_fix_landed", security_report=report, status="running"
        )

        with patch(
            "franktheunicorn.security.fix_landed.check_fix_landed",
            return_value="merged: tested the fix agent's branch tip abc123",
        ) as checker:
            _dispatch(cmd, make_operator_config())

        checker.assert_called_once()
        assert f"report #{report.pk}" in cmd.log
        assert "merged" in cmd.log

    @pytest.mark.django_db
    def test_the_per_report_handler_requires_a_target(self) -> None:
        cmd = WorkerCommand.objects.create(command="check_fix_landed", status="running")

        with pytest.raises(ValueError, match="requires a security_report target"):
            _dispatch(cmd, make_operator_config())

    @pytest.mark.django_db
    def test_the_sweep_covers_every_project(self) -> None:
        from franktheunicorn.security.fix_landed import FixLandedRun

        first, second = ProjectFactory(), ProjectFactory()
        SecurityReportFactory(project=first)
        SecurityReportFactory(project=second)
        cmd = WorkerCommand.objects.create(command="check_fixes_landed", status="running")

        with patch(
            "franktheunicorn.security.fix_landed.check_project_fixes",
            side_effect=lambda p, _c, **_kw: FixLandedRun(project=p.full_name, merged=1),
        ) as checker:
            _dispatch(cmd, make_operator_config())

        assert checker.call_count == 2
        assert first.full_name in cmd.log
        assert second.full_name in cmd.log

    @pytest.mark.django_db
    def test_an_empty_backlog_says_so_rather_than_looking_like_a_clean_sweep(self) -> None:
        cmd = WorkerCommand.objects.create(command="check_fixes_landed", status="running")

        with patch("franktheunicorn.security.fix_landed.check_project_fixes") as checker:
            _dispatch(cmd, make_operator_config())

        assert not checker.called
        assert "no project has an open security report" in cmd.log

    @pytest.mark.django_db
    def test_the_cve_sweep_covers_every_project(self) -> None:
        from franktheunicorn.security.fix_landed import CveFixLandedRun

        first, second = ProjectFactory(), ProjectFactory()
        SecurityReportFactory(project=first, matched_cve_id="CVE-2026-11111")
        SecurityReportFactory(project=second, matched_cve_id="CVE-2026-22222")
        cmd = WorkerCommand.objects.create(command="check_cve_fixes_landed", status="running")

        with patch(
            "franktheunicorn.security.fix_landed.check_cve_fixes",
            side_effect=lambda p, _c, **_kw: CveFixLandedRun(
                project=p.full_name, match_summary="matched", landed_summary="checked"
            ),
        ) as checker:
            _dispatch(cmd, make_operator_config())

        assert checker.call_count == 2
        assert first.full_name in cmd.log
        assert second.full_name in cmd.log

    @pytest.mark.django_db
    def test_the_cve_sweep_on_an_empty_backlog_says_so(self) -> None:
        cmd = WorkerCommand.objects.create(command="check_cve_fixes_landed", status="running")

        with patch("franktheunicorn.security.fix_landed.check_cve_fixes") as checker:
            _dispatch(cmd, make_operator_config())

        assert not checker.called
        assert "no project has an open security report" in cmd.log


@pytest.mark.django_db
class TestRecordAgentRunMergesFreshState:
    """``record_agent_run`` merges onto the stored dict, not the loaded one.

    The agent runs between loading the PR and recording the result — the diff
    fetch, the LLM calls, the CLI runs. The poll cycle marks runs stale in that
    window, and merging onto the stale in-memory copy wrote those flags back
    off, so a push stopped re-reviewing every other source.
    """

    def test_a_stale_mark_set_during_the_run_survives(self, db_pr: PullRequest) -> None:
        from franktheunicorn.worker.runner import record_agent_run

        db_pr.agent_runs = {
            "claude": {"status": "ok", "findings": 1, "head_sha": "a" * 40},
            "llm": {"status": "ok", "findings": 2, "head_sha": "a" * 40},
        }
        db_pr.head_sha = "b" * 40
        db_pr.save(update_fields=["agent_runs", "head_sha"])
        loaded = PullRequest.objects.get(pk=db_pr.pk)

        # The poller sees the push while the claude run is still going.
        PullRequest.objects.filter(pk=db_pr.pk).update(
            agent_runs={
                "claude": {"status": "ok", "findings": 1, "head_sha": "a" * 40, "stale": True},
                "llm": {"status": "ok", "findings": 2, "head_sha": "a" * 40, "stale": True},
            }
        )

        record_agent_run(loaded, "claude", status="ok", findings=3)

        runs = PullRequest.objects.get(pk=db_pr.pk).agent_runs
        # This reviewer just ran against the new head, so it is current...
        assert runs["claude"]["head_sha"] == "b" * 40
        assert "stale" not in runs["claude"]
        # ...and the others keep the mark that says they are not.
        assert runs["llm"]["stale"] is True


@pytest.mark.django_db
class TestZombieCommands:
    def test_scan_sweeps_every_jira_project(self, db_pr: PullRequest) -> None:
        from franktheunicorn.review.zombie import ZombieScanRun

        operator_config = MagicMock()
        cmd = WorkerCommand.objects.create(command="scan_zombie_prs")
        project = db_pr.project

        def fake_scan(proj: Any, opc: Any) -> ZombieScanRun:
            return ZombieScanRun(project=proj.full_name, examined=3, candidates=1, assessed=1)

        with (
            patch("franktheunicorn.review.zombie.zombie_projects", return_value=[(project, None)]),
            patch("franktheunicorn.review.zombie.scan_project", side_effect=fake_scan),
        ):
            process_pending_commands(operator_config)

        cmd.refresh_from_db()
        assert cmd.status == "completed"
        assert "apache/spark: examined 3 closed PR(s)" in cmd.log
        assert "1 new zombie(s)" in cmd.log

    def test_scan_with_no_jira_project_completes_with_the_reason(self) -> None:
        cmd = WorkerCommand.objects.create(command="scan_zombie_prs")
        with patch("franktheunicorn.review.zombie.zombie_projects", return_value=[]):
            process_pending_commands(MagicMock())
        cmd.refresh_from_db()
        assert cmd.status == "completed"
        assert "jira.enabled" in cmd.log

    def test_assess_dispatches_to_assess_pr(self, db_pr: PullRequest) -> None:
        cmd = WorkerCommand.objects.create(command="assess_zombie_pr", pull_request=db_pr)
        with patch(
            "franktheunicorn.review.zombie.assess_pr", return_value="verdict=revive: fine"
        ) as assess:
            process_pending_commands(MagicMock())
        cmd.refresh_from_db()
        assert cmd.status == "completed"
        assert cmd.log == "verdict=revive: fine"
        assert assess.call_args[0][0] == db_pr

    def test_assess_requires_a_pr(self) -> None:
        cmd = WorkerCommand.objects.create(command="assess_zombie_pr")
        process_pending_commands(MagicMock())
        cmd.refresh_from_db()
        assert cmd.status == "failed"
        assert "requires a pull_request" in cmd.error

    def test_classify_ci_dispatches_to_classify_pr(self, db_pr: PullRequest) -> None:
        cmd = WorkerCommand.objects.create(command="classify_pr_ci", pull_request=db_pr)
        operator_config = MagicMock()
        with patch(
            "franktheunicorn.review.ci_failure.classify_pr",
            return_value="PR #1: 1 failed job(s) -> 1 cause(s) [rule 1]: Style / lint check",
        ) as classify_pr:
            process_pending_commands(operator_config)
        cmd.refresh_from_db()
        assert cmd.status == "completed"
        assert "Style / lint check" in cmd.log
        assert classify_pr.call_args[0] == (db_pr, operator_config)

    def test_classify_ci_requires_a_pr(self) -> None:
        cmd = WorkerCommand.objects.create(command="classify_pr_ci")
        process_pending_commands(MagicMock())
        cmd.refresh_from_db()
        assert cmd.status == "failed"
        assert "requires a pull_request" in cmd.error

    def test_classify_ci_is_a_cheap_command(self) -> None:
        """Tier 1: one model call at most, so it is claimed ahead of the agent runs."""
        from franktheunicorn.worker.commands import _COMMAND_COST_TIER

        assert _COMMAND_COST_TIER["classify_pr_ci"] == 1
