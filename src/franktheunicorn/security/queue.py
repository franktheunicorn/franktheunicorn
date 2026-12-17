"""Queueing for worker commands — security-report triage and the PR buttons.

One door for every caller — the paste form, the dashboard's Triage button, email
ingestion, and the PR detail page's Force Run / Run Dual Tests. All of it is
worker work (LLM calls, NVD lookups, Docker), and whoever asks for it should only
ever be creating a ``WorkerCommand`` row.

Two policies live here rather than at each call site:

* **In-flight dedup**, enforced by a partial unique constraint per target, so a
  double-click is one run rather than two.
* **Priority**, because the queue is shared. A bulk import can put a thousand
  triage rows in it, and a FIFO queue then makes the operator's click wait behind
  all of them.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from django.db import IntegrityError, transaction

from franktheunicorn.core.models import WorkerCommand
from franktheunicorn.security.agent_source import SCOPE_ALL, scope_covers

if TYPE_CHECKING:
    from franktheunicorn.config.models import OperatorConfig
    from franktheunicorn.core.models import Project, PullRequest, SecurityReport

logger = logging.getLogger(__name__)

_IN_FLIGHT_STATUSES = ("pending", "running")

#: Someone is sitting in front of the dashboard waiting for this one.
PRIORITY_INTERACTIVE = 100

#: Queued by ingestion or a bulk import. Nobody is watching; it can wait.
PRIORITY_BULK = 0

#: The worker commands that make up a report's "eval" — triage, the deep
#: verifier, the exploit verifier, and the two git-only scans. The dashboard
#: list/detail show "Queued for eval" off this set the way the PR list shows
#: "Queued for Run" off ``run_agents``, so a report waiting on the worker is
#: distinguishable from one nobody's looked at.
SECURITY_EVAL_COMMANDS: tuple[str, ...] = (
    "run_security_triage",
    "verify_security_report",
    "verify_exploit",
    "evaluate_patch",
    "map_report_versions",
    "find_report_introduction",
)


def in_flight_statuses() -> tuple[str, ...]:
    """The statuses that mean a triage run is already under way.

    Exposed so the dashboard can ask rather than hardcode the two literals in a
    template, where they'd drift out of step with the partial unique constraint
    that enforces them.
    """
    return _IN_FLIGHT_STATUSES


def queue_triage(report: SecurityReport, *, priority: int = PRIORITY_BULK) -> bool:
    """Queue triage for *report* unless a run is already waiting or in flight.

    Returns True if a new command was created.

    Auto-triage and the operator's Triage button are two doors to the same
    work, and the button is the obvious next move on a report whose auto-triage
    hasn't landed yet — so without this, a click (or a double-click) meant two
    NVD lookups and two pairs of LLM calls, with the second overwriting the
    first's verdict.

    Delegates rather than repeating ``queue_command`` with the command name fixed.
    The two had already drifted — different log levels for the same event — which
    is how one copy of a policy in a module whose whole point is to be the single
    door gets fixed and the other doesn't.
    """
    return queue_command("run_security_triage", report=report, priority=priority)


def queue_verification(report: SecurityReport, *, priority: int = PRIORITY_BULK) -> bool:
    """Queue the deep verifier for one report unless a run is already in flight.

    Same door, same dedup, same priority rules as everything else here — a
    verification is minutes of agent time per branch, so a double-click producing
    two of them is worse than for any other command in this queue.
    """
    return queue_command("verify_security_report", report=report, priority=priority)


def queue_exploit_verification(report: SecurityReport, *, priority: int = PRIORITY_BULK) -> bool:
    """Queue the exploit verifier: attempt to reproduce the exploit.

    Sibling of :func:`queue_verification`. Same door, same dedup — a double-click
    is one run, not two agent attempts. Bulk by default (an import ticks the box
    for the whole archive); interactive when the detail-page button presses it.
    """
    return queue_command("verify_exploit", report=report, priority=priority)


def queue_patch_evaluation(report: SecurityReport, *, priority: int = PRIORITY_BULK) -> bool:
    """Queue the patch evaluator: is this proposed patch a good change, security aside?

    Sibling of :func:`queue_exploit_verification`. Same door, same dedup — a
    double-click is one review, not two. Interactive when the detail-page button
    presses it; not bulk by default (no import opts into it yet).
    """
    return queue_command("evaluate_patch", report=report, priority=priority)


def queue_hardening_mine(report: SecurityReport, *, priority: int = PRIORITY_INTERACTIVE) -> bool:
    """Queue mining hardening ideas from one CVE report.

    Interactive by default: the detail-page button. A double-click is one run.
    """
    return queue_command("mine_report_hardening", report=report, priority=priority)


def queue_hardening_sweep(*, priority: int = PRIORITY_BULK, agent_scope: str = SCOPE_ALL) -> bool:
    """Queue the bulk hardening-ideas mine unless one covering this scope is in flight."""
    return queue_targetless("mine_hardening_ideas", priority=priority, agent_scope=agent_scope)


def queue_hardening_confirm(idea_id: int, *, priority: int = PRIORITY_INTERACTIVE) -> bool:
    """Queue a re-confirm that one hardening idea still exists."""
    command = "confirm_hardening_idea"
    in_flight = WorkerCommand.objects.filter(command=command, status__in=_IN_FLIGHT_STATUSES)
    for kwargs in in_flight.values_list("kwargs", flat=True):
        if (kwargs or {}).get("idea_id") == idea_id:
            logger.info("%s already in flight for idea #%s", command, idea_id)
            return False
    WorkerCommand.objects.create(
        command=command,
        priority=priority,
        kwargs={"idea_id": idea_id},
    )
    logger.info("Queued %s for idea #%s (priority %d)", command, idea_id, priority)
    return True


def queue_version_map(report: SecurityReport, *, priority: int = PRIORITY_BULK) -> bool:
    """Queue the cheap version-mapper: cited files and whether the patch applies.

    Git only — no agent — so a 143-report archive is minutes, not thousands of
    hours. Still goes through this door so a double-click is one run.
    """
    return queue_command("map_report_versions", report=report, priority=priority)


def queue_introduction_scan(report: SecurityReport, *, priority: int = PRIORITY_BULK) -> bool:
    """Queue the git-history dating pass: which commit, and which releases have it.

    Git only, like the version mapper — a pickaxe walk per cited path rather than
    an agent. Same door, so a double-click is one run.
    """
    return queue_command("find_report_introduction", report=report, priority=priority)


def queue_fix_landed(report: SecurityReport, *, priority: int = PRIORITY_INTERACTIVE) -> bool:
    """Queue the git ancestry check for one report's fix branch.

    Interactive by default: the caller is the detail page's "Check if landed"
    button and somebody is watching. Git only — a fetch plus a handful of
    merge-base calls — so it is cheap either way, and the dedup keeps a
    double-click one run.
    """
    return queue_command("check_fix_landed", report=report, priority=priority)


def verifier_gate_reason(operator_config: OperatorConfig) -> str:
    """Why the deep verifier (and the version map, which shares its checkout)
    can't run, or "" when they can.

    The two checks ``verifier.enabled`` and a resolvable reviewer, the same two
    zip_import's ``_queue_verifications``/``_queue_git_scan`` make. Lifted here
    so the worker's triage follow-on, the dashboard's bulk re-triage button and
    the two git sweeps get the same answer without each re-deriving it — and
    without queuing a command the worker would no-op on, which is noise that
    reads as "the button did nothing".
    """
    verifier = operator_config.security_triage.verifier
    if not verifier.enabled:
        return (
            "security_triage.verifier.enabled is false in operator.yaml — it defaults "
            "true, so either something set it or the config failed to load and took "
            "every other setting with it (`manage.py show_config` tells those apart)"
        )
    from franktheunicorn.security.verifier import resolve_verifier_reviewer

    if resolve_verifier_reviewer(operator_config, verifier) is None:
        have = ", ".join(rc.name for rc in operator_config.agent_cli_reviewers) or "none"
        return (
            f"no agent_cli_reviewers entry named {verifier.reviewer!r} (configured: "
            f"{have}), so there is no coding-agent CLI / checkout to run"
        )
    return ""


def queue_version_follow_on(
    report: SecurityReport,
    operator_config: OperatorConfig,
    *,
    priority: int = PRIORITY_BULK,
) -> tuple[bool, bool, str]:
    """Queue the cheap version map and the deep verifier for *report*.

    Both answer "where does this hole live across release branches" — the
    version map with git alone (cited files + whether the proposed patch
    applies), the verifier with a coding agent per branch. Used after triage
    rules a report valid-looking (the worker chains it) and from the bulk
    re-triage button for operator-ruled-valid reports that haven't written
    down affected versions.

    Honours the verifier gate (``verifier.enabled`` and a configured reviewer)
    and the project requirement: a report with no project has no repo to check,
    and queuing a command the worker will no-op on is noise in the queue.
    Returns ``(version_map_queued, verify_queued, skipped_reason)`` — the bools
    are False and the reason set when the gate stopped either.
    """
    if report.project_id is None:
        return False, False, "report has no project, so there is no repo to check it against"
    reason = verifier_gate_reason(operator_config)
    if reason:
        return False, False, reason
    version_map_queued = queue_version_map(report, priority=priority)
    verify_queued = queue_verification(report, priority=priority)
    logger.info(
        "Queued version follow-on for report #%d: version_map=%s verify=%s",
        report.pk,
        version_map_queued,
        verify_queued,
    )
    return version_map_queued, verify_queued, ""


def queue_targetless(
    command: str,
    *,
    priority: int = PRIORITY_BULK,
    exclude_pk: int | None = None,
    agent_scope: str = SCOPE_ALL,
) -> bool:
    """Queue a whole-backlog *command* unless one is already waiting or running.

    The targetless half of this module's one policy. Both partial unique
    constraints key on ``(command, target)``, so a command with no target is
    covered by neither and the in-flight check has to be a SELECT — which is fine
    at this rate: one row per button press, not two thousand per import.

    Spelled once because it was spelled three times. ``queue_recheck_poll`` and
    the two git sweeps each re-implemented it, which is exactly what
    ``queue_command`` exists to prevent for targeted commands, and any change to
    the policy had to be made in three places.

    *exclude_pk* is a handler re-queueing itself: its own row is still ``running``
    at that moment and would otherwise count as the in-flight one, so every poll
    after the first would decline and the recheck runs would go unread.

    *agent_scope* narrows the sweep to one source's reports (see
    :mod:`agent_source`) and rides in ``kwargs`` for the handler. "Already in
    flight" then means "a queued run already covers this one": a sweep over
    everything covers any scoped press, and one over every agent covers any one
    agent — but a sweep of agent X's reports says nothing about agent Y's, so
    that press queues. The comparison is in Python because there are at most a
    handful of in-flight rows and SQLite's JSON lookups aren't a dependency this
    codebase takes on (see the CVE filter in the list view).
    """
    in_flight = WorkerCommand.objects.filter(command=command, status__in=_IN_FLIGHT_STATUSES)
    if exclude_pk is not None:
        in_flight = in_flight.exclude(pk=exclude_pk)
    for kwargs in in_flight.values_list("kwargs", flat=True):
        running = (kwargs or {}).get("agent_scope", SCOPE_ALL)
        if scope_covers(running, agent_scope):
            logger.info("%s already in flight (agent scope %s)", command, running)
            return False
    WorkerCommand.objects.create(
        command=command,
        priority=priority,
        # Nothing stored for the default, so a sweep queued without a scope is the
        # same row it always was.
        kwargs={} if agent_scope == SCOPE_ALL else {"agent_scope": agent_scope},
    )
    logger.info("Queued %s (priority %d, agent scope %s)", command, priority, agent_scope)
    return True


def queue_recheck_poll(*, priority: int = PRIORITY_BULK, exclude_pk: int | None = None) -> bool:
    """Queue the wait on launched recheck runs unless one is already in flight."""
    return queue_targetless("poll_security_rechecks", priority=priority, exclude_pk=exclude_pk)


#: The git-only backlog sweeps. Targetless like ``poll_security_rechecks``:
#: each one loops every project, so neither per-target unique constraint applies
#: and the in-flight check has to be a SELECT.
_SWEEP_COMMANDS = (
    "match_security_branches",
    "scan_security_fixed",
    "check_fixes_landed",
    "check_cve_fixes_landed",
)


def queue_branch_sweep(
    command: str, *, priority: int = PRIORITY_BULK, agent_scope: str = SCOPE_ALL
) -> bool:
    """Queue one of the git-only sweeps unless the same one is already in flight.

    They are minutes-to-tens-of-minutes of git per project — a fetch, two
    ``git log`` calls per branch, a checkout per branch group — so they go in at
    :data:`PRIORITY_BULK` even though a person pressed the button. The
    interactive lane exists so a click doesn't queue behind bulk work, and
    parking it behind a 300-branch walk defeats the entire point of having it.
    """
    if command not in _SWEEP_COMMANDS:
        msg = f"queue_branch_sweep only queues {_SWEEP_COMMANDS}, got {command!r}"
        raise ValueError(msg)
    return queue_targetless(command, priority=priority, agent_scope=agent_scope)


def queue_zombie_scan(*, priority: int = PRIORITY_BULK) -> bool:
    """Queue the closed-PR follow-up sweep unless one is already in flight.

    Targetless like the git sweeps and bulk for the same reason: a run is
    pages of GitHub listing, a JIRA fetch per candidate and an LLM call per
    assessment across every JIRA-enabled project, and nobody should have to
    wait behind that for a button they just pressed.
    """
    return queue_targetless("scan_zombie_prs", priority=priority)


def queue_cve_match(project: Project, *, priority: int = PRIORITY_INTERACTIVE) -> bool:
    """Queue the CVE-to-report matcher for one project unless one is in flight.

    Targetless (no report/PR target) but scoped to a project via kwargs, so the
    dedup is "a match run already covers this project" — a second paste while
    the first is running just adds pending rows the running loop picks up, so we
    decline rather than queue a duplicate. Interactive by default: the operator
    pasted and is watching.
    """
    command = "match_cves_to_reports"
    in_flight = WorkerCommand.objects.filter(command=command, status__in=_IN_FLIGHT_STATUSES)
    for kwargs in in_flight.values_list("kwargs", flat=True):
        if (kwargs or {}).get("project_id") == project.pk:
            logger.info("%s already in flight for project %s", command, project.full_name)
            return False
    WorkerCommand.objects.create(
        command=command,
        priority=priority,
        kwargs={"project_id": project.pk},
    )
    logger.info("Queued %s for %s (priority %d)", command, project.full_name, priority)
    return True


def queue_introduced_scan(project: Project, *, priority: int = PRIORITY_BULK) -> bool:
    """Queue the introduced-CVE scan for one project unless one is in flight.

    Targetless (no report/PR target) but scoped to a project via kwargs, like
    :func:`queue_cve_match`. Bulk by default: this is a scheduled check-in,
    nobody is watching, and it's minutes-to-hours of agent time — it goes
    behind the interactive lane so a button press doesn't wait behind it.
    """
    command = "scan_introduced_cves"
    in_flight = WorkerCommand.objects.filter(command=command, status__in=_IN_FLIGHT_STATUSES)
    for kwargs in in_flight.values_list("kwargs", flat=True):
        if (kwargs or {}).get("project_id") == project.pk:
            logger.info("%s already in flight for project %s", command, project.full_name)
            return False
    WorkerCommand.objects.create(
        command=command,
        priority=priority,
        kwargs={"project_id": project.pk},
    )
    logger.info("Queued %s for %s (priority %d)", command, project.full_name, priority)
    return True


def queue_variant_scan(project: Project, *, priority: int = PRIORITY_BULK) -> bool:
    """Queue the variant-analysis scan for one project unless one is in flight.

    Same shape as :func:`queue_introduced_scan`: targetless, scoped to a project
    via kwargs, bulk by default. One agent run per confirmed past CVE, so it's
    longer than the introduced scan — it goes behind the interactive lane.
    """
    command = "scan_security_variants"
    in_flight = WorkerCommand.objects.filter(command=command, status__in=_IN_FLIGHT_STATUSES)
    for kwargs in in_flight.values_list("kwargs", flat=True):
        if (kwargs or {}).get("project_id") == project.pk:
            logger.info("%s already in flight for project %s", command, project.full_name)
            return False
    WorkerCommand.objects.create(
        command=command,
        priority=priority,
        kwargs={"project_id": project.pk},
    )
    logger.info("Queued %s for %s (priority %d)", command, project.full_name, priority)
    return True


def queue_zombie_assessment(pr: PullRequest, *, priority: int = PRIORITY_INTERACTIVE) -> bool:
    """Queue the per-PR zombie re-assessment. Interactive: it is a button on the
    detail page with somebody watching, and one LLM call."""
    return queue_command("assess_zombie_pr", pull_request=pr, priority=priority)


def queue_ci_analysis(pr: PullRequest, *, priority: int = PRIORITY_INTERACTIVE) -> bool:
    """Queue per-PR CI-failure analysis (base comparison + LLM per failure).
    Interactive: the "Analyze CI" button on the detail page."""
    return queue_command("analyze_pr_ci", pull_request=pr, priority=priority)


def queue_ci_failure_classification(pr: PullRequest, *, priority: int = PRIORITY_BULK) -> bool:
    """Queue "classify this PR's CI failure" (review/ci_failure.py) unless one is in flight.

    Bulk by default: the usual caller is the per-cycle pass or the tab's "Find
    failing PRs" button, queueing a batch nobody is watching one by one. The
    per-PR button passes :data:`PRIORITY_INTERACTIVE` — and when its PR is
    already sitting in the bulk lane, that pending row is promoted instead of
    the click being told "already queued" about a run that is behind the whole
    batch. The dedup would otherwise turn the interactive lane into the bulk
    one for exactly the PR somebody is looking at.
    """
    command = "classify_pr_ci"
    if queue_command(command, pull_request=pr, priority=priority):
        return True
    if priority > PRIORITY_BULK:
        promoted = WorkerCommand.objects.filter(
            command=command, pull_request=pr, status="pending", priority__lt=priority
        ).update(priority=priority)
        if promoted:
            logger.info(
                "Promoted the queued %s for PR #%s to priority %d", command, pr.pk, priority
            )
    return False


def queue_fork_setup_diagnosis(pr: PullRequest, *, priority: int = PRIORITY_INTERACTIVE) -> bool:
    """Queue "why didn't this PR's CI run" (review/fork_setup.py) for one PR.

    Interactive by default: the caller is the per-PR Re-check button. A row
    already pending in the bulk lane is promoted rather than reported as queued.
    """
    command = "diagnose_fork_setup"
    if queue_command(command, pull_request=pr, priority=priority):
        return True
    if priority > PRIORITY_BULK:
        WorkerCommand.objects.filter(
            command=command, pull_request=pr, status="pending", priority__lt=priority
        ).update(priority=priority)
    return False


def queue_fork_setup_scan(*, priority: int = PRIORITY_BULK, every_project: bool = False) -> bool:
    """Queue the Fork Setup sweep unless one already in flight covers it.

    Targetless and bulk: a sweep is a runs listing per project and a handful of
    fork reads per candidate. *every_project* is the tab's button — the press is
    the consent, so it covers projects with ``fork_setup.enabled: false`` too; an
    in-flight automatic sweep (only the enabled ones) does not cover that press.
    """
    command = "scan_fork_setup"
    in_flight = WorkerCommand.objects.filter(command=command, status__in=_IN_FLIGHT_STATUSES)
    for kwargs in in_flight.values_list("kwargs", flat=True):
        if not every_project or (kwargs or {}).get("every_project"):
            logger.info("%s already in flight", command)
            return False
    WorkerCommand.objects.create(
        command=command,
        priority=priority,
        kwargs={"every_project": True} if every_project else {},
    )
    logger.info("Queued %s (priority %d, every project: %s)", command, priority, every_project)
    return True


def queue_comment_cleanup(*, priority: int = PRIORITY_BULK) -> bool:
    """Queue the stale-comment sweep (review/comment_cleanup.py) unless one is in flight.

    Targetless and bulk: one or two forge reads per comment the operator
    posted from the CI Failures / Fork Setup tabs, and a delete for each that
    no longer applies.
    """
    return queue_targetless("retract_stale_comments", priority=priority)


def queue_branch_ci_sweep(*, priority: int = PRIORITY_BULK, force: bool = False) -> bool:
    """Queue the branch-CI sweep (review/branch_ci.py) unless one in flight covers it.

    Targetless and bulk: forge reads plus a model call per new incident, on a
    bulk-pool thread so the poll cycle never waits on it. *force* is the
    dashboard's "Check now" — every enabled project, due or not — and an
    in-flight automatic sweep (only the due ones) does not cover that press.
    """
    command = "scan_branch_ci"
    in_flight = WorkerCommand.objects.filter(command=command, status__in=_IN_FLIGHT_STATUSES)
    for kwargs in in_flight.values_list("kwargs", flat=True):
        if not force or (kwargs or {}).get("force"):
            logger.info("%s already in flight", command)
            return False
    WorkerCommand.objects.create(
        command=command, priority=priority, kwargs={"force": True} if force else {}
    )
    logger.info("Queued %s (priority %d, force: %s)", command, priority, force)
    return True


def queue_branch_ci_dig(incident_id: int, *, priority: int = PRIORITY_INTERACTIVE) -> bool:
    """Queue "dig into this branch-CI incident again" unless one is in flight for it."""
    command = "dig_branch_ci"
    in_flight = WorkerCommand.objects.filter(command=command, status__in=_IN_FLIGHT_STATUSES)
    for kwargs in in_flight.values_list("kwargs", flat=True):
        if (kwargs or {}).get("incident_id") == incident_id:
            logger.info("%s already in flight for incident #%d", command, incident_id)
            return False
    WorkerCommand.objects.create(
        command=command, priority=priority, kwargs={"incident_id": incident_id}
    )
    logger.info("Queued %s for incident #%d (priority %d)", command, incident_id, priority)
    return True


def queue_branch_ci_bisect(
    incident_id: int, *, priority: int = PRIORITY_INTERACTIVE, trigger: str = "operator"
) -> bool:
    """Queue a bisect of one branch-CI incident (review/branch_bisect.py) unless one is in flight.

    The automatic one, after the dig, is bulk; the incident page's button is
    interactive. Either way it is hours of container runs on a bulk thread's
    budget, so a second press while one is pending or running is refused.
    """
    command = "bisect_branch_ci"
    in_flight = WorkerCommand.objects.filter(command=command, status__in=_IN_FLIGHT_STATUSES)
    for kwargs in in_flight.values_list("kwargs", flat=True):
        if (kwargs or {}).get("incident_id") == incident_id:
            logger.info("%s already in flight for incident #%d", command, incident_id)
            return False
    WorkerCommand.objects.create(
        command=command,
        priority=priority,
        kwargs={"incident_id": incident_id, "trigger": trigger},
    )
    logger.info(
        "Queued %s for incident #%d (priority %d, %s)", command, incident_id, priority, trigger
    )
    return True


def cancel_pending_for_reports(report_ids: list[int]) -> int:
    """Drop pending worker jobs for *report_ids* before the reports themselves go.

    CASCADE on report delete would get them eventually, but a worker can claim a
    pending row in the gap and then spend an NVD lookup or an agent run on a
    report that no longer exists. Deleting the pending rows first is the cancel.
    Running ones are already claimed — those finish or fail on the missing row.

    Returns how many command rows were deleted.
    """
    if not report_ids:
        return 0
    deleted, _ = WorkerCommand.objects.filter(
        security_report_id__in=report_ids,
        status="pending",
    ).delete()
    if deleted:
        logger.info("Cancelled %d pending worker command(s) for dropped report(s)", deleted)
    return deleted


def queue_command(
    command: str,
    report: SecurityReport | None = None,
    *,
    pull_request: PullRequest | None = None,
    priority: int = PRIORITY_BULK,
) -> bool:
    """Queue *command* for a report or a PR unless one is already in flight.

    Exactly one of *report* / *pull_request* is the target. Both partial unique
    constraints — ``unique_inflight_command_per_report`` and
    ``unique_inflight_command_per_pr`` — cover ``(command, target)`` for *every*
    command type, so a double-click is one run: ``security_report_sandbox``
    creating a WorkerCommand directly was an uncaught IntegrityError and a 500 on
    the second click, and ``run_agents`` had no constraint at all, so five
    impatient clicks were five sequential 30-120s pipeline runs. This is the door
    CLAUDE.md's "never straight to WorkerCommand" rule wants to be structural
    rather than conventional.

    *priority* orders the queue; see :data:`PRIORITY_INTERACTIVE`.
    """
    if (report is None) == (pull_request is None):
        msg = "queue_command needs exactly one of report / pull_request"
        raise ValueError(msg)
    target = f"report #{report.pk}" if report is not None else f"PR #{pull_request.pk}"  # type: ignore[union-attr]
    # The constraint is the check. There used to be a pre-flight SELECT here to
    # avoid relying on an IntegrityError for the common case, and it cost more than
    # it saved: a bulk import calls this on a row it created microseconds earlier,
    # which cannot have a command, so a 2000-entry archive with --triage ran 2000
    # provably-empty SELECTs inside the single write transaction the design is
    # built around. The semantics are identical either way — already-in-flight
    # returns False from the constraint just as it did from the query.
    try:
        with transaction.atomic():
            WorkerCommand.objects.create(
                command=command,
                security_report=report,
                pull_request=pull_request,
                priority=priority,
            )
    except IntegrityError as exc:
        if not _is_inflight_conflict(exc):
            # Not a duplicate — a foreign key to a row deleted between page render
            # and POST, a NOT NULL violation, anything else. Reporting those as
            # "already queued" sent the operator off to reload forever waiting for
            # a run that was never created, with the real error discarded.
            logger.exception("Could not queue %s for %s", command, target)
            raise
        logger.info("%s already queued for %s", command, target)
        return False
    # The success case was the only one with no line: a click produced nothing
    # in any log until the worker claimed the row, which made "the button did
    # nothing" and "the worker isn't running" indistinguishable from here.
    logger.info("Queued %s for %s (priority %d)", command, target, priority)
    return True


#: The two partial unique constraints whose violation genuinely means
#: "already in flight". Matched by name where the driver gives us one, and by the
#: column pair where it doesn't — SQLite reports
#: ``UNIQUE constraint failed: core_workercommand.command,
#: core_workercommand.pull_request_id`` with no constraint name at all.
_INFLIGHT_CONSTRAINTS = (
    "unique_inflight_command_per_report",
    "unique_inflight_command_per_pr",
)


def _is_inflight_conflict(exc: IntegrityError) -> bool:
    """Whether *exc* is one of our in-flight constraints rather than any old clash."""
    message = str(exc)
    if any(name in message for name in _INFLIGHT_CONSTRAINTS):
        return True
    # SQLite's nameless form: a UNIQUE failure naming both columns of the pair.
    return (
        "UNIQUE constraint failed" in message
        and "command" in message
        and ("pull_request_id" in message or "security_report_id" in message)
    )


def queue_triage_if_enabled(
    report: SecurityReport, operator_config: OperatorConfig | None = None
) -> bool:
    """Queue triage for *report* only when the operator turned auto-triage on.

    Two settings — ``enabled`` and ``auto_triage`` — and each ingest door was
    spelling the check out for itself: the paste form tested both, the email
    poller tested only ``auto_triage`` and relied on an early return higher up
    for the other. That worked, but it left the next door (this zip import) to
    rediscover which halves it needed. One helper, one answer.

    Loads the operator config when the caller doesn't already have it.
    """
    triage_config = _resolve(operator_config).security_triage
    if not triage_config.enabled or not triage_config.auto_triage:
        # A gate that stops configured work says so, naming the setting that
        # changes it — the silent version of this is "reports sit in new
        # forever and nobody knows why". The callers are the trickle paths
        # (paste form, inbox poll), so one line per report is affordable.
        logger.info(
            "Not auto-triaging report #%d: security_triage.enabled=%s, "
            "security_triage.auto_triage=%s (both in operator.yaml).",
            report.pk,
            triage_config.enabled,
            triage_config.auto_triage,
        )
        return False
    return queue_triage(report, priority=PRIORITY_BULK)


def queue_triage_on_request(
    report: SecurityReport,
    operator_config: OperatorConfig | None = None,
    *,
    priority: int = PRIORITY_BULK,
) -> bool:
    """Queue triage because the operator asked for it, not because ingest did.

    *priority* is the caller's, not this function's: the bulk importer asks on
    the operator's behalf for a thousand reports at once (bulk), while the
    detail page's Triage button is one report with someone watching
    (:data:`PRIORITY_INTERACTIVE`). Defaults to bulk, because the loud caller is
    the import.

    Ungated, deliberately. Both settings describe *automatic* behaviour:
    ``auto_triage`` is "triage things as they arrive", and ``enabled`` switches on
    the machinery that makes them arrive (inbox polling, ingest hooks). Neither
    answers "the operator is looking at this report and pressed the button".

    Gating this on ``enabled`` looked like a consistency win and was a real
    regression: it defaults to False and ``config/examples/operator.yaml`` ships
    the whole ``security_triage:`` block commented out, so on the install the
    documented setup actually produces, the button became a permanent no-op
    pointing at a key that is not in the operator's file — while the security
    page, the paste form and the nav link all stayed reachable. A visible button
    on a page you navigated to is the consent. Callers still check
    ``llm_backends``, which is what genuinely has to be there.
    """
    del operator_config  # nothing to gate on; kept for call-site symmetry
    return queue_triage(report, priority=priority)


def _resolve(operator_config: OperatorConfig | None) -> OperatorConfig:
    """The caller's config, or a freshly loaded one.

    Callers in a loop should pass their own: ``get_operator_config`` is not
    cached, so leaving this to re-read per report reparses the YAML every time
    and lets a mid-import edit split-brain the archive.
    """
    if operator_config is not None:
        return operator_config
    from franktheunicorn.config.loader import get_operator_config

    return get_operator_config()
