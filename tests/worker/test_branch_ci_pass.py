"""The branch-CI worker commands, their queue helpers, and the scheduler that
queues the sweep from the main thread's turns."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from franktheunicorn.config.models import BranchCIConfig, ProjectConfig
from franktheunicorn.core.models import WorkerCommand
from franktheunicorn.review import branch_ci
from franktheunicorn.review.branch_ci import SweepResult
from franktheunicorn.security.queue import (
    PRIORITY_BULK,
    PRIORITY_INTERACTIVE,
    queue_branch_ci_dig,
    queue_branch_ci_sweep,
)
from franktheunicorn.worker import runner
from franktheunicorn.worker.commands import _COMMAND_COST_TIER, process_pending_commands
from tests.factories import (
    BranchCIIncidentFactory,
    BranchCISeriesFactory,
    ProjectFactory,
    WorkerCommandFactory,
)

SPARK = ProjectConfig(owner="apache", repo="spark")


@pytest.fixture(autouse=True)
def _fresh_clocks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner, "_last_branch_ci_check", float("-inf"))
    monkeypatch.setattr(branch_ci, "_last_swept", {})


@pytest.mark.django_db
class TestQueue:
    def test_one_sweep_in_flight_and_a_forced_press_is_not_covered(self) -> None:
        assert queue_branch_ci_sweep()
        assert not queue_branch_ci_sweep()
        assert queue_branch_ci_sweep(priority=PRIORITY_INTERACTIVE, force=True)
        assert not queue_branch_ci_sweep(force=True)
        assert not queue_branch_ci_sweep()  # the forced one covers an automatic one
        rows = list(WorkerCommand.objects.order_by("pk").values_list("priority", "kwargs"))
        assert rows == [(PRIORITY_BULK, {}), (PRIORITY_INTERACTIVE, {"force": True})]

    def test_a_finished_sweep_does_not_block_the_next(self) -> None:
        WorkerCommandFactory(command="scan_branch_ci", status="completed")
        assert queue_branch_ci_sweep()

    def test_dig_dedups_per_incident(self) -> None:
        assert queue_branch_ci_dig(1)
        assert not queue_branch_ci_dig(1)
        assert queue_branch_ci_dig(2)
        (first, _second) = WorkerCommand.objects.order_by("pk")
        assert (first.command, first.priority, first.kwargs) == (
            "dig_branch_ci",
            PRIORITY_INTERACTIVE,
            {"incident_id": 1},
        )


@pytest.mark.django_db
class TestSchedule:
    def test_queues_once_for_a_due_project_and_waits_a_minute(self) -> None:
        runner._schedule_branch_ci([SPARK, "junk"])
        runner._schedule_branch_ci([SPARK])  # within the minute: not even looked at
        (cmd,) = WorkerCommand.objects.filter(command="scan_branch_ci")
        assert (cmd.priority, cmd.kwargs) == (PRIORITY_BULK, {})

    def test_nothing_enabled_or_due_queues_nothing(self) -> None:
        off = ProjectConfig(owner="a", repo="b", branch_ci=BranchCIConfig(enabled=False))
        runner._schedule_branch_ci([off])
        assert not WorkerCommand.objects.exists()

        project = ProjectFactory(owner="apache", repo="spark")
        branch_ci._mark_swept(project, branch_ci.timezone.now())
        runner._last_branch_ci_check = float("-inf")
        runner._schedule_branch_ci([SPARK])
        assert not WorkerCommand.objects.exists()

    def test_a_queueing_failure_does_not_take_the_cycle_down(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with patch(
            "franktheunicorn.security.queue.queue_branch_ci_sweep", side_effect=RuntimeError("db")
        ):
            runner._schedule_branch_ci([SPARK])
        assert "Could not schedule the branch-CI sweep" in caplog.text

    def test_the_cycle_schedules_it(self, operator_config: Any) -> None:
        with (
            patch.object(runner, "_schedule_branch_ci") as schedule,
            patch("franktheunicorn.alerts.service.run_alert_sweep"),
            patch.object(runner, "_fetch_dependency_changelogs_for_cycle"),
            patch.object(runner, "_run_shepherding_pass"),
            patch.object(runner, "_poll_security_emails"),
            patch.object(runner, "_scan_operator_prs"),
            patch.object(runner, "_backfill_unreviewed_prs"),
        ):
            runner._run_cycle({}, [], "holdenk", operator_config)
        assert schedule.call_args_list[0].args == ([],)


@pytest.mark.django_db
class TestCommands:
    @pytest.mark.parametrize("kwargs", [{}, {"force": True}])
    def test_scan_sweeps_then_alerts(self, kwargs: dict[str, Any]) -> None:
        cmd = WorkerCommandFactory(command="scan_branch_ci", kwargs=kwargs)
        operator_config = MagicMock()
        with (
            patch("franktheunicorn.config.loader.load_project_configs", return_value=[SPARK]),
            patch(
                "franktheunicorn.review.branch_ci.sweep",
                return_value=[SweepResult(project="apache/spark", branches=["master"], series=2)],
            ) as sweep,
            patch("franktheunicorn.alerts.service.run_branch_ci_alerts", return_value=1) as alerts,
        ):
            process_pending_commands(operator_config)
        cmd.refresh_from_db()
        assert cmd.status == "completed"
        assert "apache/spark: 1 branch(es), 2 series" in cmd.log
        assert "emailed 1 alert(s)" in cmd.log
        assert sweep.call_args.kwargs == {"force": bool(kwargs)}
        assert alerts.call_args.args == ([SPARK], operator_config)

    def test_scan_with_nothing_due_says_so(self, caplog: pytest.LogCaptureFixture) -> None:
        cmd = WorkerCommandFactory(command="scan_branch_ci")
        with (
            caplog.at_level(logging.INFO),
            patch("franktheunicorn.review.branch_ci.sweep", return_value=[]),
            patch("franktheunicorn.alerts.service.run_branch_ci_alerts", return_value=0),
        ):
            process_pending_commands(MagicMock())
        cmd.refresh_from_db()
        assert cmd.log.startswith("branch CI: no project due")

    def test_dig_dispatches_to_redig(self) -> None:
        incident = BranchCIIncidentFactory(series=BranchCISeriesFactory())
        cmd = WorkerCommandFactory(command="dig_branch_ci", kwargs={"incident_id": incident.pk})
        with patch(
            "franktheunicorn.review.branch_ci.redig", return_value="incident #1: dug"
        ) as redig:
            process_pending_commands(MagicMock())
        cmd.refresh_from_db()
        assert (cmd.status, cmd.log) == ("completed", "incident #1: dug")
        assert redig.call_args.args[0] == incident

    def test_dig_requires_an_incident(self) -> None:
        cmd = WorkerCommandFactory(command="dig_branch_ci")
        process_pending_commands(MagicMock())
        cmd.refresh_from_db()
        assert cmd.status == "failed"
        assert "requires kwargs.incident_id" in cmd.error

    def test_both_are_cheap_tier(self) -> None:
        assert _COMMAND_COST_TIER["scan_branch_ci"] == 1
        assert _COMMAND_COST_TIER["dig_branch_ci"] == 1
