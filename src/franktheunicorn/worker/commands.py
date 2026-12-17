"""Worker-side dispatcher for ``WorkerCommand`` rows queued by the dashboard.

The dashboard never spawns containers itself. Instead, the operator's click
turns into a ``WorkerCommand`` row with ``status="pending"`` and the worker
process picks it up here and runs the heavy work (Docker, LLM calls, git
operations) inside its own container where Docker access is permitted.

Commands supported:
- ``run_dual_tests``: differential test verification on a PR.
- ``run_security_sandbox``: execute a security-report POC in the sandbox.
- ``run_security_triage``: LLM triage of a security report (NVD + two LLM calls).
- ``verify_security_report``: put a coding agent in a checkout and have it read
  the code, once per active branch, to say whether the reported vulnerability is
  actually there. The long one — see ``STUCK_COMMAND_TIMEOUT_SECONDS``.
- ``map_report_versions``: cheap version mapping — git ls-tree of cited files
  on every active release branch, no agent. Minutes for a backlog, not hours.
- ``find_report_introduction``: date the vulnerable code with a git pickaxe walk
  and list the release tags containing that commit. Git only, no agent.
- ``match_security_branches``: fetch origin and tie a branch to every report
  that has none, by matching CVE and finding ids against branch names and commit
  messages. Git only, no agent, and slow — one fetch plus two ``git log`` calls
  per branch per project.
- ``scan_security_fixed``: reverse-apply each report's proposed patch to find the
  ones already fixed. Git only, and proof rather than the cloud recheck's guess.
- ``check_fix_landed`` / ``check_fixes_landed``: for a report that *has* a fix
  branch, is that branch's commit an ancestor of master or a release line, or
  in a release tag? Git only; the per-report form is the detail page's button,
  the targetless form sweeps every project.
- ``check_cve_fixes_landed``: the CVE button's sweep — tie CVE-named branches
  to reports that lack one, then run the landed check. The match half is what
  gives the check half a ref to test for CVE-carrying reports.
- ``run_agents``: force-run the review pipeline on a PR (no trusted-author
  gate, no dedup against existing drafts).
- ``scan_zombie_prs``: the closed-PR follow-up sweep — every JIRA-enabled
  project's closed-but-unmerged PRs, newest first, kept when the JIRA is still
  open and assessed by the model. Bounded per run, resumes from a cursor.
- ``assess_zombie_pr``: the per-PR re-run of that assessment.
- ``scan_fork_setup``: find open PRs whose CI never ran because of the author's
  fork (an ``action_required`` check) or that wait for a maintainer to approve
  their workflow runs, and diagnose them by reading the fork. Forge reads only.
- ``diagnose_fork_setup``: the per-PR re-check of that diagnosis.
- ``scan_branch_ci``: read the completed workflow runs on every project's own
  branches (master, the release lines), open and close incidents, dig into the
  new ones, and send their alerts. Forge reads plus one model call per new
  incident.
- ``retract_stale_comments``: delete posted CI-failure / fork-setup comments
  that no longer apply — the head moved past the commit they were about, CI
  passed, or the fork's setup started working (review/comment_cleanup.py).
- ``dig_branch_ci``: dig into one incident again (``kwargs["incident_id"]``).
- ``bisect_branch_ci``: bisect one incident on the failed part in the test
  runner's container (``kwargs["incident_id"]``, ``kwargs["trigger"]``),
  review/branch_bisect.py. Bulk after a dig, interactive from the button.
"""

from __future__ import annotations

import functools
import logging
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from django.db import transaction
from django.db.models import Case, IntegerField, Value, When
from django.utils import timezone

from franktheunicorn.core.models import WorkerCommand

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.db.models import QuerySet

    from franktheunicorn.backends.base import ForgeClient
    from franktheunicorn.config.models import OperatorConfig, ProjectConfig
    from franktheunicorn.core.models import Project

logger = logging.getLogger(__name__)


class _HasSummary(Protocol):
    """What both sweeps' run objects have in common: one line for a command log."""

    def summary(self) -> str: ...


def _forge_client_for(
    project_config: ProjectConfig, operator_config: OperatorConfig
) -> ForgeClient | None:
    """Best-effort ForgeClient for a project's configured forge.

    Returns None (and process_pr falls back to the changed-files placeholder)
    when no matching forge is registered or the type isn't supported — the
    dashboard trigger must never hard-fail on a diff-fetch setup problem.
    """
    try:
        from franktheunicorn.backends import make_client
        from franktheunicorn.config.resolver import get_forge_entry

        return make_client(get_forge_entry(operator_config, project_config.forge))
    except Exception:
        logger.debug(
            "Could not build forge client for %s; diff falls back to placeholder",
            project_config.full_name,
            exc_info=True,
        )
        return None


#: How many commands one drain will run before handing control back.
#:
#: The drain is called from inside the poll cycle and from the worker's sleep
#: loop, and it used to run the whole backlog: one bulk import with --triage meant
#: a single drain call sat there for a thousand NVD lookups and two thousand LLM
#: calls, during which the poll cycle made no progress and a SIGTERM waited.
#: Bounded, the backlog still drains — across successive drains five seconds
#: apart — and everything else keeps its turn.
MAX_COMMANDS_PER_DRAIN = 20


#: Cost tier per command, the secondary sort key inside a priority band so a
#: cheap command doesn't wait behind an expensive one queued earlier. Lower =
#: claimed first. Tier 0 git-only (minutes, free); tier 1 quick LLM or bounded
#: container (cheap); tier 2 coding agent per branch (real money). Unknown
#: defaults to tier 2 — a new command waits unless marked cheap, the safe
#: surprise. One place this lives, so it can't drift.
_COMMAND_COST_TIER: dict[str, int] = {
    # Tier 0 — git-only, no LLM, no agent.
    "map_report_versions": 0,
    "find_report_introduction": 0,
    "match_security_branches": 0,
    "scan_security_fixed": 0,
    "check_fix_landed": 0,
    "check_fixes_landed": 0,
    "check_cve_fixes_landed": 0,
    "diagnose_fork_setup": 0,
    "scan_fork_setup": 0,
    "retract_stale_comments": 0,
    # Tier 1 — quick LLM or bounded container.
    "run_security_triage": 1,
    "run_security_sandbox": 1,
    "analyze_pr_ci": 1,
    "classify_pr_ci": 1,
    "assess_zombie_pr": 1,
    "scan_zombie_prs": 1,
    "scan_branch_ci": 1,
    "dig_branch_ci": 1,
    "poll_security_rechecks": 1,
    "match_cves_to_reports": 1,
    # Tier 2 — coding agent, real money.
    "verify_security_report": 2,
    "verify_exploit": 2,
    "evaluate_patch": 2,
    "mine_report_hardening": 2,
    "mine_hardening_ideas": 2,
    "confirm_hardening_idea": 2,
    "scan_introduced_cves": 2,
    "scan_security_variants": 2,
    "run_agents": 2,
    "run_dual_tests": 2,
    # A bisect is hours of container runs, not money, but it holds a thread.
    "bisect_branch_ci": 2,
}
_DEFAULT_COMMAND_TIER = 2


def _tier_annotation(queryset: QuerySet[WorkerCommand]) -> QuerySet[WorkerCommand]:
    """Annotate *queryset* with a ``tier`` for the cost-tier secondary sort."""
    return queryset.annotate(
        tier=Case(
            *(
                When(command=command, then=Value(tier))
                for command, tier in _COMMAND_COST_TIER.items()
            ),
            default=Value(_DEFAULT_COMMAND_TIER),
            output_field=IntegerField(),
        )
    )


#: How long ``poll_security_rechecks`` waits before handing itself back to the
#: queue. The whole point of the re-queue is that the handler stays short, so
#: this is the one sleep it takes — without it the requeued row is claimed
#: immediately and the poll becomes a hot loop against the Cursor API.
_RECHECK_POLL_INTERVAL_SECONDS = 30


def process_pending_commands(
    operator_config: OperatorConfig,
    *,
    limit: int | None = None,
    min_priority: int | None = None,
    max_priority: int | None = None,
    deadline_seconds: float | None = None,
) -> int:
    """Run pending WorkerCommands, best first, up to *limit* of them.

    Returns the number of commands processed (success or failure). Each command
    is claimed atomically by flipping ``pending → running`` inside a transaction
    so two workers can't double-run the same row.

    *min_priority* skips anything below it. That is what makes the worker's
    interactive thread worth having: it must not pick up a bulk row, because a
    bulk row takes exactly as long as the poll cycle it is trying to jump.

    *max_priority* skips anything at or above it (exclusive upper bound). That is
    what makes the bulk pool worth having: a pool thread picks up only bulk work
    (``priority < PRIORITY_INTERACTIVE``) so it never steals a button press the
    interactive thread is meant to answer within seconds. None (the default)
    keeps the old behaviour — no upper bound.

    *deadline_seconds* stops *claiming new commands* once that much wall time
    has passed since the call started. The command already running when the
    deadline hits runs to completion — a budget can only bound starts, not
    finishes — so the drain takes at most *deadline_seconds* plus one command.
    The count budget cannot express that: ``MAX_COMMANDS_PER_DRAIN`` is 20, a
    full re-review run takes minutes to tens of minutes, and a count-budgeted
    drain in the poll sleep window therefore wedges the next poll behind the
    whole backlog. Checked before each claim; None (the default) keeps the
    old behaviour for the drains that have no deadline to respect.

    Re-queries between commands rather than taking one snapshot of the pending
    set up front, and that is the point: a snapshot fixes the running order at
    the moment the drain started, so "Force Run Agents" clicked while a hundred
    imported reports were being triaged went to the *back* of that batch no
    matter what priority it carried. Re-querying means the next command is always
    the best one that exists right now — one extra indexed SELECT per command,
    against work that takes tens of seconds.
    """
    budget = MAX_COMMANDS_PER_DRAIN if limit is None else limit
    deadline = time.monotonic() + deadline_seconds if deadline_seconds is not None else None
    processed = 0
    from franktheunicorn.security.triage import triage_backends_alive

    while processed < budget:
        if deadline is not None and time.monotonic() >= deadline:
            break
        pending = WorkerCommand.objects.filter(status="pending")
        if min_priority is not None:
            pending = pending.filter(priority__gte=min_priority)
        if max_priority is not None:
            pending = pending.filter(priority__lt=max_priority)
        # Circuit breaker: when no triage backend is alive, leave triage
        # commands pending rather than burning through a backlog of them — each
        # would fail identically (403 key / Ollama down) and bill nothing. Other
        # commands (version map, verify, sandbox) keep running; they don't
        # need an LLM. The health check is cheap (a dict lookup) and only
        # excludes one command type, so a healthy worker pays nothing for it.
        if not triage_backends_alive(operator_config):
            pending = pending.exclude(command="run_security_triage")
        # Cost tier is the secondary sort key, after priority and before
        # creation order: within a band, a cheap git-only scan jumps an
        # expensive agent verify that was queued earlier, so the version info
        # lands in minutes instead of after the whole verify backlog. FIFO
        # still orders commands of the same tier (the common case — most
        # queues are one command type).
        cmd_id = (
            _tier_annotation(pending)
            .order_by("-priority", "tier", "created_at")
            .values_list("pk", flat=True)
            .first()
        )
        if cmd_id is None:
            break
        cmd = _claim_command(cmd_id)
        if cmd is None:
            # Another worker took it between the SELECT and the claim. Counted
            # against the budget so a row we keep losing the race for cannot spin
            # this loop — the queue is shared with a second worker only during a
            # restart overlap, but an unbounded retry there is a hang.
            processed += 1
            continue
        started = timezone.now()
        logger.info(
            "WorkerCommand #%d (%s, priority %d) on %s: starting",
            cmd.pk,
            cmd.command,
            cmd.priority,
            _target_label(cmd),
        )
        try:
            _dispatch(cmd, operator_config)
            cmd.status = "completed"
        except Exception as exc:
            logger.exception("WorkerCommand #%d (%s) failed", cmd.pk, cmd.command)
            cmd.status = "failed"
            cmd.error = f"{type(exc).__name__}: {exc}"[:5000]
        except BaseException:
            # SIGTERM arrives as KeyboardInterrupt (see runner). Without this
            # the finally below would persist status="running" forever.
            cmd.status = "failed"
            cmd.error = "Interrupted by worker shutdown"
            raise
        finally:
            cmd.finished_at = timezone.now()
            cmd.save(update_fields=["status", "error", "log", "finished_at"])
            processed += 1
            # At INFO with the elapsed time, because "the button did nothing" is
            # almost always "it ran and took 90 seconds" or "it ran and found
            # nothing", and neither was visible in the log before.
            logger.info(
                "WorkerCommand #%d (%s) %s in %.1fs: %s",
                cmd.pk,
                cmd.command,
                cmd.status,
                (cmd.finished_at - started).total_seconds(),
                (cmd.error or cmd.log or "(no output)").splitlines()[0][:200],
            )
    return processed


def _target_label(cmd: WorkerCommand) -> str:
    if cmd.pull_request is not None:
        return f"{cmd.pull_request.project} #{cmd.pull_request.number}"
    if cmd.security_report is not None:
        return f"report #{cmd.security_report.pk}"
    return "(no target)"


def requeue_interrupted_commands() -> int:
    """Reset commands stranded in ``running`` by a dead worker back to pending.

    Called once at worker startup, *after* the single-instance flock is held —
    at that point no other worker can legitimately own a running command, so
    anything still marked ``running`` was orphaned by a crash/kill and would
    otherwise stay in-flight forever (the worker is required to be safe to
    kill and restart).
    """
    stale = WorkerCommand.objects.filter(status="running")
    count = stale.update(status="pending", started_at=None)
    if count:
        logger.info("Requeued %d WorkerCommand row(s) orphaned by a previous worker.", count)
    return count


#: How long a command may sit in ``running`` before this worker calls it hung.
#:
#: Sized off the longest legitimate handler, which is ``verify_security_report``:
#: ``verifier.timeout_seconds`` (1800 by default) times ``max_branches`` + 1, plus
#: a clone of something the size of Spark before any of that. Four branches at the
#: defaults is two hours of agent time alone, so a three-hour ceiling would fail
#: runs that were about to succeed — and the cost of being wrong in that direction
#: is losing work, where being wrong in the other direction just means a hung row
#: sits a few hours longer than it had to.
#:
#: If you raise ``verifier.timeout_seconds`` or ``max_branches`` much past the
#: defaults, raise this too.
STUCK_COMMAND_TIMEOUT_SECONDS = 6 * 60 * 60


def fail_stuck_commands(now: datetime | None = None) -> int:
    """Fail commands still ``running`` long past any plausible handler.

    The gap ``requeue_interrupted_commands`` leaves. That one reasons — correctly
    — that a ``running`` row at *startup* was orphaned by a crash, and it is the
    only thing that clears one. So a handler that hangs rather than crashing, in a
    worker that stays up, leaves its row ``running`` forever: the in-flight
    constraint then dedups every later click on that target, the operator is told
    "Reused in-flight" each time, and nothing will ever finish it. ``started_at``
    was already being recorded and nothing read it.

    Failed rather than requeued, deliberately. Requeueing would hand the same
    command straight back to the same handler that just hung on it and dedup would
    hide the loop; a failed row clears the constraint, shows the operator an error
    they can act on, and leaves re-running it their decision.
    """
    reference = now or timezone.now()
    cutoff = reference - timedelta(seconds=STUCK_COMMAND_TIMEOUT_SECONDS)
    stuck = WorkerCommand.objects.filter(
        status="running", started_at__isnull=False, started_at__lt=cutoff
    )
    # Named before the update, because afterwards the queryset is empty and the
    # log line is the only record of which target was abandoned.
    doomed = [(cmd.pk, cmd.command, _target_label(cmd)) for cmd in stuck]
    if not doomed:
        return 0
    hours = STUCK_COMMAND_TIMEOUT_SECONDS // 3600
    count = stuck.update(
        status="failed",
        error=(
            f"No result after {hours}h — the worker gave up on it. "
            "The handler hung rather than failing; re-run it if you still want it."
        ),
        # `reference`, not a fresh now(): the parameter exists so a caller (a test,
        # a backfill) can pin the clock, and reading it for the cutoff while
        # stamping from the real clock made it half-honoured.
        finished_at=reference,
    )
    for pk, command, target in doomed:
        logger.warning(
            "WorkerCommand #%d (%s for %s) sat in 'running' for over %dh and has been "
            "failed. Until now that row would have deduped every retry of the same "
            "command, silently.",
            pk,
            command,
            target,
            hours,
        )
    return count


def _claim_command(cmd_id: int) -> WorkerCommand | None:
    """Atomically transition a command from pending → running.

    Returns the locked row, or ``None`` if another worker already grabbed it.
    The conditional UPDATE (``WHERE status='pending'``) is the whole guarantee
    on SQLite, where ``select_for_update`` is a no-op and the multi-threaded
    bulk pool can have N threads racing for the same row; on Postgres it is
    belt-and-suspenders with the row lock. The rowcount tells us who won.
    """
    with transaction.atomic():
        updated = WorkerCommand.objects.filter(pk=cmd_id, status="pending").update(
            status="running", started_at=timezone.now()
        )
        if updated != 1:
            return None
        return WorkerCommand.objects.get(pk=cmd_id)


def _dispatch(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    """Route a claimed command to its handler. Mutates ``cmd.log`` on success."""
    handlers = {
        "run_dual_tests": _run_dual_tests,
        "run_security_sandbox": _run_security_sandbox,
        "run_security_triage": _run_security_triage,
        "verify_security_report": _verify_security_report,
        "verify_exploit": _verify_exploit,
        "evaluate_patch": _evaluate_patch,
        "mine_report_hardening": _mine_report_hardening,
        "mine_hardening_ideas": _mine_hardening_ideas,
        "confirm_hardening_idea": _confirm_hardening_idea,
        "map_report_versions": _map_report_versions,
        "find_report_introduction": _find_report_introduction,
        "poll_security_rechecks": _poll_security_rechecks,
        "match_security_branches": _match_security_branches,
        "scan_security_fixed": _scan_security_fixed,
        "check_fix_landed": _check_fix_landed,
        "check_fixes_landed": _check_fixes_landed,
        "check_cve_fixes_landed": _check_cve_fixes_landed,
        "run_agents": _run_agents,
        "scan_zombie_prs": _scan_zombie_prs,
        "assess_zombie_pr": _assess_zombie_pr,
        "analyze_pr_ci": _analyze_pr_ci,
        "classify_pr_ci": _classify_pr_ci,
        "diagnose_fork_setup": _diagnose_fork_setup,
        "scan_fork_setup": _scan_fork_setup,
        "scan_branch_ci": _scan_branch_ci,
        "retract_stale_comments": _retract_stale_comments,
        "dig_branch_ci": _dig_branch_ci,
        "bisect_branch_ci": _bisect_branch_ci,
        "match_cves_to_reports": _match_cves_to_reports,
        "scan_introduced_cves": _scan_introduced_cves,
        "scan_security_variants": _scan_security_variants,
    }
    handler = handlers.get(cmd.command)
    if handler is None:
        msg = f"Unknown WorkerCommand command={cmd.command!r}"
        raise ValueError(msg)
    handler(cmd, operator_config)


def _resolve_repo_path(owner: str, repo: str) -> Path | None:
    """Return the local checkout path for a project, if it exists."""
    from django.conf import settings

    repos_dir = getattr(settings, "FRANK_REPOS_DIR", "")
    if not repos_dir:
        return None
    candidate = Path(repos_dir) / owner / repo
    return candidate if candidate.is_dir() else None


def _ensure_fresh_repo(owner: str, repo: str) -> Path | None:
    """Clone-or-fetch the local checkout, falling back to whatever is on disk.

    A fetch failure is not a reason to abandon the run: a stale tree still gives
    better blame and context than none. It says so, at WARNING, because a review
    against a stale tree can report a finding the PR already fixed.
    """
    from django.conf import settings

    repos_dir = getattr(settings, "FRANK_REPOS_DIR", "")
    if not repos_dir:
        return None
    try:
        from franktheunicorn.worker.repo_manager import ensure_repo

        fresh = ensure_repo(Path(repos_dir), owner, repo)
    except Exception:
        logger.warning("Could not refresh the %s/%s clone (see DEBUG)", owner, repo, exc_info=True)
        fresh = None
    if fresh is not None:
        return fresh
    stale = _resolve_repo_path(owner, repo)
    if stale is not None:
        logger.warning(
            "Using the existing %s/%s clone without a fresh fetch; findings may refer to "
            "code the PR has already changed.",
            owner,
            repo,
        )
    return stale


def _run_dual_tests(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    if cmd.pull_request is None:
        msg = "run_dual_tests requires a pull_request target"
        raise ValueError(msg)

    from franktheunicorn.config.loader import get_project_config
    from franktheunicorn.worker.test_runner import TestRunner

    pr = cmd.pull_request
    project_config = get_project_config(pr.project.full_name)
    if project_config is None:
        msg = f"No project config for {pr.project.full_name}"
        raise ValueError(msg)
    if not project_config.tests.enabled:
        msg = "Differential tests are not enabled for this project"
        raise ValueError(msg)

    repo_path = _resolve_repo_path(pr.project.owner, pr.project.repo)

    runner = TestRunner()
    test_run = runner.run_differential_test(pr, project_config, repo_path=repo_path, force=True)
    cmd.log = (
        f"TestRun id={test_run.pk} verdict={test_run.differential_verdict or '<pending>'}"
        if test_run is not None
        else "Test run produced no result"
    )


def _run_security_sandbox(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    if cmd.security_report is None:
        msg = "run_security_sandbox requires a security_report target"
        raise ValueError(msg)

    from franktheunicorn.security.sandbox import run_poc_in_sandbox

    report = cmd.security_report
    repo_path: Path | None = None
    project = report.project
    if project is not None:
        repo_path = _resolve_repo_path(project.owner, project.repo)

    result = run_poc_in_sandbox(report, repo_path=repo_path)
    report.sandbox_requested = True
    report.sandbox_verdict = result.verdict
    report.sandbox_result = result.output
    report.save(
        update_fields=[
            "sandbox_requested",
            "sandbox_verdict",
            "sandbox_result",
            "updated_at",
        ]
    )
    cmd.log = f"Sandbox verdict={result.verdict}"


def _run_security_triage(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    if cmd.security_report is None:
        msg = "run_security_triage requires a security_report target"
        raise ValueError(msg)

    from franktheunicorn.config.loader import get_project_config
    from franktheunicorn.security.triage import triage_report

    report = cmd.security_report
    project = report.project
    project_config = get_project_config(project.full_name) if project is not None else None

    triage_report(report, project_config, operator_config)
    report.refresh_from_db()
    cmd.log = f"Triage complete: severity={report.assessed_severity!r} status={report.status!r}"

    # The version follow-on: triage ruled the report valid-looking, so now go
    # find where the hole lives across release branches — the cheap git version
    # map first, then the deep coding-agent verifier. Skipped for invalid and
    # expected-behavior verdicts (no hole to map) and for inconclusive ones
    # (no point spending the agent runs on a maybe). Gated on the verifier
    # config inside queue_version_follow_on, so a deployment with the verifier
    # off queues nothing rather than fanning out no-op commands. The status
    # check is defense-in-depth: triage only stages "valid" when the operator
    # didn't rule mid-run, but a stale auto_triage_status from a prior run could
    # survive an operator "invalid" verdict set through a path that didn't clear
    # it — so don't bill agent runs on a report the operator ruled not-a-vuln.
    # ``fixed_in_branch`` for the same reason as the status check, and it is the
    # cheaper thing to check: the operator recording which branch carries the fix
    # says the question this fan-out answers — which versions are affected, is it
    # still there — has already been settled by hand. By hand is the operative
    # part, hence has_confirmed_branch: branch_scan writes the same column off a
    # branch name, and nothing about that settles anything. A bulk re-triage queued
    # before that happens arrives after it, so the guard has to be here and not
    # only at the button.
    if (
        report.auto_triage_status == "valid"
        and report.status in ("new", "triaging", "valid")
        and not report.has_confirmed_branch
    ):
        from franktheunicorn.security.queue import queue_version_follow_on

        vm, verify, skipped = queue_version_follow_on(report, operator_config)
        if skipped:
            logger.info(
                "Did not queue version follow-on for report #%d after triage: %s",
                report.pk,
                skipped,
            )
        else:
            cmd.log += f" follow-on: version_map={vm} verify={verify}"

    # The "verify if fixed" step: a report that already has a fix branch
    # (frank's agent pushed one, the operator typed one, or branch_scan tied
    # one) gets the fix-landed check queued automatically, so the operator
    # sees "did the fix land upstream?" without pressing the button. Not the
    # complement of the version follow-on above — both can fire when the fix
    # agent pushed a branch (fix_branch set) but the operator hasn't vouched
    # (has_confirmed_branch False): the version map asks "where does the hole
    # live across versions", fix-landed asks "did this branch's fix land".
    # Git only, so it is cheap; gating on a branch existing keeps no-op
    # commands out of the queue.
    branch_desc = report.fix_branch or report.fix_branch_sha or "<confirmed>"
    if (
        report.auto_triage_status == "valid"
        and report.status in ("new", "triaging", "valid")
        and (report.fix_branch or report.fix_branch_sha or report.has_confirmed_branch)
    ):
        from franktheunicorn.security.queue import queue_fix_landed

        queued = queue_fix_landed(report)
        if queued:
            cmd.log += " follow-on: fix_landed"
            logger.info(
                "Queued fix-landed check for report #%d after triage (branch=%s)",
                report.pk,
                branch_desc,
            )


def _verify_security_report(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    """Send one report to the deep verifier: is the vulnerability actually there?

    Runs here rather than in the request for the same reason the sandbox does —
    it is minutes of agent time per branch, on a checkout it may have to fetch
    first — and the whole outcome goes into ``cmd.log`` so the operator can see
    what happened even when every branch came back "unclear".
    """
    if cmd.security_report is None:
        msg = "verify_security_report requires a security_report target"
        raise ValueError(msg)

    from franktheunicorn.security.verifier import verify_report

    run = verify_report(cmd.security_report, operator_config)
    lines = [run.summary()]
    for result in run.results:
        confidence = f" confidence={result.confidence:.2f}" if result.confidence is not None else ""
        lines.append(f"  {result.branch}: {result.verdict}{confidence} ({result.agent})")
    cmd.log = "\n".join(lines)
    if run.error:
        # A gate declining is not a crash, so this stays a successful command with
        # a log that says why nothing happened — the alternative is a red "failed"
        # for `enabled: false`, which sends the operator hunting for a bug.
        logger.info(
            "Verification for report #%s did not run: %s", cmd.security_report.pk, run.error
        )


def _verify_exploit(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    """Attempt to reproduce one report's exploit: does it actually fire?

    Sibling of the deep verifier that answers a different question. The deep
    verifier reads the code and says whether the vulnerability is there; this
    puts a coding agent in the checkout and asks it to set up the preconditions,
    run the PoC, and observe. One agent run on the default branch, not per-branch.
    """
    if cmd.security_report is None:
        msg = "verify_exploit requires a security_report target"
        raise ValueError(msg)

    from franktheunicorn.security.exploit_verify import verify_exploit

    run = verify_exploit(cmd.security_report, operator_config)
    cmd.log = run.summary_line()
    if run.error:
        logger.info(
            "Exploit verification for report #%s did not run: %s",
            cmd.security_report.pk,
            run.error,
        )


def _evaluate_patch(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    """Evaluate the proposed patch on its merits, security aside.

    Third sibling of the deep verifier and the exploit verifier. This puts a
    read-only coding agent in the checkout on the default branch and asks it
    whether the patch is a good change setting aside whether it fixes a security
    hole, and drafts a JIRA-style ticket for the non-security version of it.
    One agent run, one branch.
    """
    if cmd.security_report is None:
        msg = "evaluate_patch requires a security_report target"
        raise ValueError(msg)

    from franktheunicorn.security.patch_eval import evaluate_patch

    run = evaluate_patch(cmd.security_report, operator_config)
    cmd.log = run.summary_line()
    if run.error:
        logger.info(
            "Patch evaluation for report #%s did not run: %s",
            cmd.security_report.pk,
            run.error,
        )


def _mine_report_hardening(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    """Mine ordinary hardening ideas from one CVE report."""
    if cmd.security_report is None:
        msg = "mine_report_hardening requires a security_report target"
        raise ValueError(msg)

    from franktheunicorn.security.hardening_ideas import mine_report

    run = mine_report(cmd.security_report, operator_config)
    cmd.log = run.summary_line()
    if run.error:
        logger.info(
            "Hardening mine for report #%s: %s",
            cmd.security_report.pk,
            run.error,
        )


def _mine_hardening_ideas(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    """Bulk mine: unscanned CVE reports in the queued agent scope."""
    from franktheunicorn.security.agent_source import SCOPE_ALL, parse_scope, scope_suffix
    from franktheunicorn.security.hardening_ideas import mine_backlog

    raw = (cmd.kwargs or {}).get("agent_scope", SCOPE_ALL)
    scope = parse_scope(raw) if isinstance(raw, str) else None
    if scope is None:
        cmd.log = f"hardening sweep: agent_scope {raw!r} doesn't parse; nothing mined"
        logger.warning("%s (command #%s)", cmd.log, cmd.pk)
        return
    result = mine_backlog(operator_config, agent_scope=scope)
    cmd.log = f"{result.summary_line()}{scope_suffix(scope)}"
    if result.errors:
        cmd.log += "; " + "; ".join(result.errors[:5])


def _confirm_hardening_idea(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    """Re-confirm that one HardeningIdea still exists in the tree."""
    from franktheunicorn.core.models import HardeningIdea
    from franktheunicorn.security.hardening_ideas import confirm_idea

    idea_id = (cmd.kwargs or {}).get("idea_id")
    if not isinstance(idea_id, int):
        msg = "confirm_hardening_idea requires kwargs.idea_id"
        raise ValueError(msg)
    idea = HardeningIdea.objects.filter(pk=idea_id).select_related("project").first()
    if idea is None:
        cmd.log = f"hardening confirm: idea #{idea_id} gone"
        return
    note = confirm_idea(idea, operator_config)
    cmd.log = f"hardening confirm for idea #{idea_id}: {note}"


def _poll_security_rechecks(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    """One pass over the launched batch-recheck runs, re-queued while any remain.

    Short on purpose: this command is queued at PRIORITY_INTERACTIVE, and a
    handler that blocks for the recheck timeout parks the lane that exists so a
    click doesn't wait behind bulk work. One pass costs a status read per run,
    then it hands the waiting back to the queue.
    """
    from franktheunicorn.security.queue import PRIORITY_INTERACTIVE, queue_recheck_poll
    from franktheunicorn.security.recheck import poll_rechecks

    finished, failed, still = poll_rechecks(operator_config)
    if not finished and not failed and not still:
        cmd.log = "recheck poll: no launched runs — nothing to wait on"
        return
    cmd.log = f"recheck poll: {finished} finished, {failed} failed, {still} still running"
    if still:
        # Sleep one interval before handing it back, or the requeued command is
        # claimed immediately and this becomes a hot loop of API reads.
        time.sleep(_RECHECK_POLL_INTERVAL_SECONDS)
        requeued = queue_recheck_poll(priority=PRIORITY_INTERACTIVE, exclude_pk=cmd.pk)
        cmd.log += "; re-queued" if requeued else "; another poll is already queued"


def _map_report_versions(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    """Map cited files onto every active release branch. Git only, no agent."""
    if cmd.security_report is None:
        msg = "map_report_versions requires a security_report target"
        raise ValueError(msg)

    from franktheunicorn.security.version_map import map_report_versions

    run = map_report_versions(cmd.security_report, operator_config)
    lines = [run.summary()]
    for result in run.results:
        lines.append(f"  {result.branch}: {result.verdict} ({result.agent})")
    cmd.log = "\n".join(lines)
    if run.error:
        logger.info(
            "Version mapping for report #%s did not run: %s", cmd.security_report.pk, run.error
        )


def _find_report_introduction(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    """Date the vulnerable code from git history and list the releases with it."""
    if cmd.security_report is None:
        msg = "find_report_introduction requires a security_report target"
        raise ValueError(msg)

    from franktheunicorn.security.introduced import find_introduction, persist_introduction

    run = find_introduction(cmd.security_report, operator_config)
    persist_introduction(cmd.security_report, run)
    lines = [run.summary()]
    for origin in run.origins:
        lines.append(f"  {origin.path}: {origin.error or origin.commit[:12]}")
    cmd.log = "\n".join(lines)
    if run.error:
        logger.info(
            "Introduction scan for report #%s did not run: %s",
            cmd.security_report.pk,
            run.error,
        )


def _sweep_log(
    cmd: WorkerCommand,
    projects: list[Project],
    sweep: Callable[[Project, OperatorConfig], _HasSummary],
    operator_config: OperatorConfig,
) -> str:
    """Run *sweep* over every project, keeping what finished when one doesn't.

    Per project rather than one comprehension, because the comprehension was
    evaluated in full before ``cmd.log`` was assigned: project 57 of 60 raising
    — an OSError out of ``prepare_repo``, a database error from an ``.update()``
    — left the command failed with an empty log and the 56 finished projects'
    results thrown away. The sweeps' docstrings promise they never raise; nothing
    enforces that, and a promise is not a reason to lose an hour of git.

    ``cmd.log`` is written as we go as well as returned, so a sweep killed
    mid-run still shows what it got through.
    """
    lines: list[str] = []
    for project in projects:
        try:
            lines.append(sweep(project, operator_config).summary())
        except Exception:
            logger.exception("Sweep failed for %s; continuing with the rest", project.full_name)
            lines.append(f"{project.full_name}: the sweep raised — see the worker log")
        cmd.log = "\n".join(lines)
    return "\n".join(lines)


def _sweep_scope(cmd: WorkerCommand) -> str | None:
    """The agent scope a sweep was queued with (``kwargs["agent_scope"]``).

    None for one that doesn't parse, which the handler refuses rather than
    widening: a sweep queued for one agent's reports must not run over the whole
    backlog because its row was hand-edited or written by a newer version.
    """
    from franktheunicorn.security.agent_source import SCOPE_ALL, parse_scope

    raw = (cmd.kwargs or {}).get("agent_scope", SCOPE_ALL)
    return parse_scope(raw) if isinstance(raw, str) else None


def _scoped_projects(cmd: WorkerCommand, label: str) -> tuple[str, list[Project]] | None:
    """The scope and the projects a sweep covers, or None after logging why none."""
    from franktheunicorn.security.agent_source import scope_suffix
    from franktheunicorn.security.branch_scan import projects_with_open_reports

    scope = _sweep_scope(cmd)
    if scope is None:
        cmd.log = (
            f"{label}: agent_scope {cmd.kwargs.get('agent_scope')!r} doesn't parse; nothing swept"
        )
        logger.warning("%s (command #%s)", cmd.log, cmd.pk)
        return None
    projects = projects_with_open_reports(scope)
    if not projects:
        cmd.log = f"{label}: no project has an open security report{scope_suffix(scope)}"
        return None
    return scope, projects


def _match_security_branches(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    """Fetch origin and tie a fix branch to every report that hasn't got one.

    Targetless: it sweeps every project with an open report, because the
    expensive part (the fetch, the branch walk) is per project and doing it once
    per report would be the same work several hundred times.
    """
    from franktheunicorn.security.branch_scan import match_fix_branches

    scoped = _scoped_projects(cmd, "branch match")
    if scoped is None:
        return
    scope, projects = scoped
    sweep = functools.partial(match_fix_branches, agent_scope=scope)
    cmd.log = _sweep_log(cmd, projects, sweep, operator_config)


def _scan_security_fixed(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    """Reverse-apply proposed patches to find the reports a fix already landed for."""
    from franktheunicorn.security.branch_scan import scan_already_fixed

    scoped = _scoped_projects(cmd, "fixed-scan")
    if scoped is None:
        return
    scope, projects = scoped
    sweep = functools.partial(scan_already_fixed, agent_scope=scope)
    cmd.log = _sweep_log(cmd, projects, sweep, operator_config)


def _check_fix_landed(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    """The detail page's "Check if landed" button: one report, git ancestry."""
    if cmd.security_report is None:
        msg = "check_fix_landed requires a security_report target"
        raise ValueError(msg)

    from franktheunicorn.security.fix_landed import check_fix_landed

    note = check_fix_landed(cmd.security_report, operator_config)
    cmd.log = f"fix-landed check for report #{cmd.security_report.pk}: {note}"


def _check_fixes_landed(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    """Sweep every project: did the branches the backlog knows about land upstream?

    Targetless for the same reason the other sweeps are — the fetch is per
    project, and per report it would be the same fetch several hundred times.
    """
    from franktheunicorn.security.fix_landed import check_project_fixes

    scoped = _scoped_projects(cmd, "fix-landed check")
    if scoped is None:
        return
    scope, projects = scoped
    sweep = functools.partial(check_project_fixes, agent_scope=scope)
    cmd.log = _sweep_log(cmd, projects, sweep, operator_config)


def _check_cve_fixes_landed(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    """The CVE button: tie CVE-named branches, then test whether fixes landed.

    One press, both halves, in the only order that works — the match is what
    gives the landed check a ref to test for a CVE-carrying report that had
    no branch recorded.
    """
    from franktheunicorn.security.fix_landed import check_cve_fixes

    scoped = _scoped_projects(cmd, "cve fix-landed check")
    if scoped is None:
        return
    scope, projects = scoped
    sweep = functools.partial(check_cve_fixes, agent_scope=scope)
    cmd.log = _sweep_log(cmd, projects, sweep, operator_config)


def _run_agents(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    if cmd.pull_request is None:
        msg = "run_agents requires a pull_request target"
        raise ValueError(msg)

    from franktheunicorn.config.loader import get_project_config
    from franktheunicorn.review.backends.preflight import disabled_at_boot
    from franktheunicorn.worker.runner import (
        agent_review_sources,
        agent_threads_enabled,
        forget_agent_runs,
        process_pr,
    )

    pr = cmd.pull_request
    project_config = get_project_config(pr.project.full_name)
    if project_config is None:
        msg = f"No project config for {pr.project.full_name}"
        raise ValueError(msg)

    # Pass the local clone like the scheduled path does — without it,
    # blame/repo context and local-mode CLI tools are silently skipped and
    # "Force Run Agents" produces a weaker review than the poll cycle.
    #
    # ensure_repo, not _resolve_repo_path: that one only checks the directory is
    # there, so a force-run reviewed whatever the last poll happened to leave in
    # the tree. The poll path fetches first and this is the path where freshness
    # matters most — the operator clicked it because the PR just changed.
    repo_path = _ensure_fresh_repo(pr.project.owner, pr.project.repo)

    # Build the project's ForgeClient so the diff is fetched from the
    # configured forge (matching the poll path), not hard-coded public GitHub.
    forge_client = _forge_client_for(project_config, operator_config)

    log_lines: list[str] = []
    drafts = process_pr(
        pr,
        project_config,
        operator_config,
        repo_path=repo_path,
        force=True,
        log_lines=log_lines,
        forge_client=forge_client,
        # Without it a force-run calls every backend preflight already disabled.
        disabled_backends=disabled_at_boot(),
    )
    summary = f"Generated {len(drafts)} finding(s)"
    if agent_threads_enabled(operator_config):
        # The agent reviewers have their own threads (worker_pool.agent_concurrency)
        # and minutes per PR; this lane ran the LLM side. Leave the agents owed so
        # the next free agent thread redoes them rather than holding this lane.
        handed = agent_review_sources(operator_config)
        forget_agent_runs(pr, handed)
        if handed:
            summary += (
                f"; agent reviewer(s) {', '.join(sorted(handed))} queued for the agent threads"
            )
    if log_lines:
        joined = "\n".join(log_lines[-50:])  # cap log size
        cmd.log = f"{summary}\n{joined}"
    else:
        cmd.log = summary


def _scan_zombie_prs(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    """The Zombie Queue sweep: closed-unmerged PRs whose JIRA is still open.

    Targetless and per project like the git sweeps — the listing is per
    project, and the cursor it resumes from is per project.
    """
    from franktheunicorn.review.zombie import scan_project, zombie_projects

    projects = [project for project, _config in zombie_projects()]
    if not projects:
        cmd.log = (
            "zombie scan: no enabled project has jira.enabled and jira.server set, so there "
            "is no ticket to check a closed PR against"
        )
        logger.info(cmd.log)
        return
    cmd.log = _sweep_log(cmd, projects, scan_project, operator_config)


def _assess_zombie_pr(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    """The detail page's "Re-assess" button: one PR, one LLM call."""
    if cmd.pull_request is None:
        msg = "assess_zombie_pr requires a pull_request target"
        raise ValueError(msg)

    from franktheunicorn.review.zombie import assess_pr

    cmd.log = assess_pr(cmd.pull_request, operator_config)


def _analyze_pr_ci(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    """The detail page's "Analyze CI" button: base comparison + LLM per failure.

    The button is an explicit "really look at this", so it runs the LLM layer
    whenever a backend is configured, independent of the project's auto
    ``ci_analysis_llm`` flag (the auto path stays gated). Re-runs merge
    readiness so the new verdicts land in the queue immediately.
    """
    if cmd.pull_request is None:
        msg = "analyze_pr_ci requires a pull_request target"
        raise ValueError(msg)

    from franktheunicorn.config.loader import get_project_config
    from franktheunicorn.scoring.ci_analysis import analyze_pr_ci
    from franktheunicorn.scoring.merge_readiness import refresh_merge_readiness

    pr = cmd.pull_request
    project_config = get_project_config(pr.project.full_name)
    if project_config is None:
        cmd.log = "no project config; CI analysis skipped"
        return

    client = _forge_client_for(project_config, operator_config)
    from franktheunicorn.config.model_routing import routed_backend

    backend = routed_backend(operator_config, "ci_analysis") or (
        operator_config.llm_backends[0] if operator_config.llm_backends else None
    )
    diff = ""
    if client is not None and backend is not None:
        try:
            diff = client.get_pull_request_diff(pr.project.owner, pr.project.repo, pr.number)
        except Exception:
            diff = ""

    analysis = analyze_pr_ci(
        pr, client, backend_config=backend, use_llm=backend is not None, diff=diff, refresh=True
    )
    pr.save(update_fields=["ci_analysis"])
    refresh_merge_readiness(pr, project_config, operator_config.github_username or "")

    if not analysis:
        cmd.log = "no failing checks to analyze"
        return
    verdicts = analysis.get("verdicts", {})
    base = analysis.get("base_failing", [])
    cmd.log = f"CI analysis: {len(verdicts)} verdict(s); also failing on base: {base or 'none'}"


def _classify_pr_ci(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    """Classify one PR's CI failure and draft the comment for its author.

    Queued by the CI Failures tab, the detail page's button, or the per-cycle
    pass of a project with ``ci_failure.enabled``. Rules first, a model only
    for what no rule explains; nothing is posted (review/ci_failure.py).
    """
    if cmd.pull_request is None:
        msg = "classify_pr_ci requires a pull_request target"
        raise ValueError(msg)

    from franktheunicorn.review.ci_failure import classify_pr

    cmd.log = classify_pr(cmd.pull_request, operator_config)


def _diagnose_fork_setup(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    """Read one PR's fork and say why its CI never ran (review/fork_setup.py)."""
    if cmd.pull_request is None:
        msg = "diagnose_fork_setup requires a pull_request target"
        raise ValueError(msg)

    from franktheunicorn.review.fork_setup import diagnose_pr

    cmd.log = diagnose_pr(cmd.pull_request, operator_config)


def _scan_fork_setup(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    """The Fork Setup sweep: projects with ``fork_setup.enabled``, or every one on a press."""
    from django.conf import settings

    from franktheunicorn.config.loader import load_project_configs
    from franktheunicorn.review.fork_setup import scan

    every = bool((cmd.kwargs or {}).get("every_project"))
    configs = load_project_configs(getattr(settings, "FRANK_PROJECTS_DIR", ""))
    results = scan(configs, operator_config, every_project=every)
    if not results:
        cmd.log = "fork setup: no project to sweep" + (
            "" if every else " (none sets fork_setup.enabled and has a forge client)"
        )
        logger.info(cmd.log)
        return
    cmd.log = "\n".join(r.summary() for r in results)


def _retract_stale_comments(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    """Delete posted CI-failure / fork-setup comments that no longer apply."""
    from franktheunicorn.review.comment_cleanup import sweep

    result = sweep(operator_config)
    cmd.log = result.summary()
    if result.removed or result.failed or result.no_client:
        logger.info(cmd.log)


def _scan_branch_ci(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    """The branch-CI sweep: due projects, or every one with ``kwargs["force"]``."""
    from django.conf import settings

    from franktheunicorn.alerts.service import run_branch_ci_alerts
    from franktheunicorn.config.loader import load_project_configs
    from franktheunicorn.review.branch_ci import sweep

    force = bool((cmd.kwargs or {}).get("force"))
    configs = load_project_configs(getattr(settings, "FRANK_PROJECTS_DIR", ""))
    results = sweep(configs, operator_config, force=force)
    emailed = run_branch_ci_alerts(configs, operator_config)
    if not results:
        cmd.log = "branch CI: no project due" + (
            "" if force else " (or none has branch_ci.enabled)"
        )
        logger.info(cmd.log)
        return
    lines = [r.summary() for r in results]
    if emailed:
        lines.append(f"emailed {emailed} alert(s)")
    cmd.log = "\n".join(lines)


def _dig_branch_ci(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    """Dig into one branch-CI incident again (the incident page's button)."""
    from franktheunicorn.core.models import BranchCIIncident
    from franktheunicorn.review.branch_ci import redig

    incident_id = (cmd.kwargs or {}).get("incident_id")
    if not isinstance(incident_id, int):
        msg = "dig_branch_ci requires kwargs.incident_id"
        raise ValueError(msg)
    incident = BranchCIIncident.objects.select_related("series", "project").get(pk=incident_id)
    cmd.log = redig(incident, operator_config)


def _bisect_branch_ci(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    """Bisect one branch-CI incident on the failed part, then raise its alert."""
    from django.conf import settings

    from franktheunicorn.alerts.service import run_branch_ci_alerts
    from franktheunicorn.config.loader import load_project_configs
    from franktheunicorn.core.models import BranchCIIncident
    from franktheunicorn.review.branch_bisect import bisect_incident

    kwargs = cmd.kwargs or {}
    incident_id = kwargs.get("incident_id")
    if not isinstance(incident_id, int):
        msg = "bisect_branch_ci requires kwargs.incident_id"
        raise ValueError(msg)
    incident = BranchCIIncident.objects.select_related("series", "project").get(pk=incident_id)
    repo_path = _ensure_fresh_repo(incident.project.owner, incident.project.repo)
    trigger = "auto" if kwargs.get("trigger") == "auto" else "operator"
    cmd.log = bisect_incident(incident, operator_config, repo_path=repo_path, trigger=trigger)
    emailed = run_branch_ci_alerts(
        load_project_configs(getattr(settings, "FRANK_PROJECTS_DIR", "")), operator_config
    )
    if emailed:
        cmd.log += f"\nemailed {emailed} alert(s)"


def _match_cves_to_reports(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    """The CVE-match page's Match button: tie pasted CVE ids to backlog reports.

    Targetless (no report/PR target) but scoped to a project via ``kwargs``.
    Loops every pending TentativeCveMatch for that project, one agent call per
    CVE. A gate declining is a successful command with a log that says why, not
    a red "failed" — same as the verifier.
    """
    project_id = (cmd.kwargs or {}).get("project_id")
    if project_id is None:
        msg = "match_cves_to_reports requires a project_id in kwargs"
        raise ValueError(msg)

    from franktheunicorn.core.models import Project

    project = Project.objects.filter(pk=project_id).first()
    if project is None:
        cmd.log = f"project_id={project_id} no longer exists; nothing to match"
        return

    from franktheunicorn.security.cve_paste_match import match_pending_for_project

    run = match_pending_for_project(project, operator_config)
    cmd.log = run.summary()
    if run.error:
        logger.info("CVE matching for %s did not run: %s", project.full_name, run.error)
    elif run.notes:
        cmd.log += "; " + "; ".join(run.notes)


def _scan_introduced_cves(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    """The scheduled introduced-CVE scan: did recent changes introduce a new CVE?

    Targetless (no report/PR target) but scoped to a project via ``kwargs``,
    like ``_match_cves_to_reports``. Walks the project's recent changes (last
    ``lookback_days`` on daily, diff from the last final release tag on
    weekly/monthly), asks a coding agent whether any introduce a new CVE given
    the project's prior accepted/rejected CVE reports as context, files each
    finding as a SecurityReport with source="introduced-scan", and queues
    exploit verification on each. A gate declining is a successful command with
    a log that says why, not a red "failed" — same as the verifier.
    """
    project_id = (cmd.kwargs or {}).get("project_id")
    if project_id is None:
        msg = "scan_introduced_cves requires a project_id in kwargs"
        raise ValueError(msg)

    from franktheunicorn.core.models import Project

    project = Project.objects.filter(pk=project_id).first()
    if project is None:
        cmd.log = f"project_id={project_id} no longer exists; nothing to scan"
        return

    from franktheunicorn.security.introduced_scan import scan_project_for_introduced_cves

    result = scan_project_for_introduced_cves(project, operator_config)
    cmd.log = result.summary()
    if result.error:
        logger.info("Introduced scan for %s did not run: %s", project.full_name, result.error)


def _scan_security_variants(cmd: WorkerCommand, operator_config: OperatorConfig) -> None:
    """The variant-analysis scan: find siblings of a known CVE elsewhere.

    Targetless, scoped to a project via kwargs, like _scan_introduced_cves.
    A gate declining is a successful command with a log that says why.
    """
    project_id = (cmd.kwargs or {}).get("project_id")
    if project_id is None:
        msg = "scan_security_variants requires a project_id in kwargs"
        raise ValueError(msg)

    from franktheunicorn.core.models import Project

    project = Project.objects.filter(pk=project_id).first()
    if project is None:
        cmd.log = f"project_id={project_id} no longer exists; nothing to scan"
        return

    from franktheunicorn.security.variant_scan import scan_project_for_variants

    result = scan_project_for_variants(project, operator_config)
    cmd.log = result.summary()
    if result.error:
        logger.info("Variant scan for %s did not run: %s", project.full_name, result.error)
