"""Alert mode — detection and email delivery.

Watches for three conditions:

1. **Working overlap** — someone else raises a PR that matches work the
   operator has in flight: it touches the same files as one of the
   operator's own open PRs, or it matches the project's declared
   ``alerts.working_paths`` / ``alerts.working_keywords``.
2. **Security report waiting** — a ``SecurityReport`` is in the queue
   (status ``new``) or in triage (status ``triaging``).
3. **Branch CI broken** — a CI series on one of a project's own branches
   (master, a release line) went red, and has been dug into
   (``review/branch_ci.py``); and, when ``branch_ci.notify_recovery`` is on,
   the same series going green again. The branch-CI sweep sends these at once
   (``run_branch_ci_alerts``) rather than at the end of the poll cycle. A
   bisect that finishes with an answer (``review/branch_bisect.py``: the
   culprit confirmed, the range narrowed, or the failure not reproducing)
   raises one more, for an incident whose breakage was alerted.

Detection runs from the worker poll cycle (see ``run_alert_sweep``).
Every alert is recorded as an ``Alert`` row — the unique ``dedup_key``
guarantees each PR/report alerts at most once — and all alerts not yet
emailed are batched into a single email per cycle.

Graceful degradation, per project convention: the feature is inert until
the operator sets ``alerts.enabled`` in operator.yaml; with no recipient
(``alerts.email`` falling back to ``digest_email``) alerts are recorded
but no email is sent.
"""

from __future__ import annotations

import logging
import threading
from typing import TYPE_CHECKING

from django.utils import timezone

from franktheunicorn.config.models import ProjectConfig
from franktheunicorn.core.models import (
    Alert,
    BranchCIBisect,
    BranchCIIncident,
    Project,
    PullRequest,
    SecurityReport,
)
from franktheunicorn.scoring.signals import path_matches

if TYPE_CHECKING:
    from collections.abc import Sequence

    from franktheunicorn.config.models import OperatorConfig

logger = logging.getLogger(__name__)

# Security report statuses that mean "waiting for the operator": sitting
# in the queue (new) or actively in triage.
ALERTABLE_REPORT_STATUSES: tuple[str, ...] = ("new", "triaging")

# Cap file lists embedded in reason strings so emails stay readable.
_MAX_REASON_FILES = 5

#: Suspect commits listed in a branch-CI alert.
_MAX_REASON_SUSPECTS = 5

#: Held while pending alerts are read, sent and marked. The poll cycle's sweep
#: and the branch-CI sweep (a bulk-pool thread) both send, and two senders
#: reading the same unsent rows would email them twice.
_send_lock = threading.Lock()


def _format_file_list(files: list[str]) -> str:
    shown = ", ".join(files[:_MAX_REASON_FILES])
    extra = len(files) - _MAX_REASON_FILES
    return f"{shown} (+{extra} more)" if extra > 0 else shown


def _single_line(text: str) -> str:
    """Collapse all whitespace (including CR/LF) into single spaces.

    Alert titles end up in email Subject headers, and Django raises
    BadHeaderError on newlines there — which would strand the alert
    unsent and retried forever.
    """
    return " ".join(text.split())


def find_working_overlap_reasons(pr: PullRequest, project_config: ProjectConfig) -> list[str]:
    """Explain how ``pr`` overlaps the operator's in-flight work.

    Returns human-readable reason strings; empty list means no overlap.
    Checks, in order: file overlap with the operator's own open PRs in
    the same project, ``alerts.working_paths`` matches, and
    ``alerts.working_keywords`` matches in the title/body.
    """
    reasons: list[str] = []
    changed = [f for f in (pr.changed_files or []) if f]
    alerts_config = project_config.alerts

    if changed:
        operator_prs = PullRequest.objects.filter(
            project=pr.project, state="open", is_operator_pr=True
        ).exclude(pk=pr.pk)
        for op_pr in operator_prs:
            overlap = sorted(set(changed) & {f for f in (op_pr.changed_files or []) if f})
            if overlap:
                reasons.append(
                    f"touches files also changed by your open PR #{op_pr.number}"
                    f' ("{op_pr.title}"): {_format_file_list(overlap)}'
                )

        if alerts_config.working_paths:
            matched = sorted(
                f for f in changed if any(path_matches(f, p) for p in alerts_config.working_paths)
            )
            if matched:
                reasons.append(f"touches your working paths: {_format_file_list(matched)}")

    if alerts_config.working_keywords:
        text = f"{pr.title}\n{pr.body}".lower()
        matched_keywords = [kw for kw in alerts_config.working_keywords if kw.lower() in text]
        if matched_keywords:
            reasons.append(f"mentions your working keywords: {', '.join(matched_keywords)}")

    return reasons


def _record_alert(
    *,
    alert_type: str,
    dedup_key: str,
    title: str,
    reasons: list[str],
    project: Project | None = None,
    pull_request: PullRequest | None = None,
    security_report: SecurityReport | None = None,
    branch_ci_incident: BranchCIIncident | None = None,
    url: str = "",
) -> Alert | None:
    """Create an Alert unless one already exists for ``dedup_key``."""
    alert, created = Alert.objects.get_or_create(
        dedup_key=dedup_key,
        defaults={
            "alert_type": alert_type,
            "title": _single_line(title)[:500],
            "reasons": reasons,
            "project": project,
            "pull_request": pull_request,
            "security_report": security_report,
            "branch_ci_incident": branch_ci_incident,
            "url": url[:500],
        },
    )
    if not created:
        return None
    logger.info("Alert raised [%s]: %s", alert_type, title)
    return alert


def sweep_pr_alerts(
    project_configs: Sequence[object],
    operator_config: OperatorConfig,
) -> list[Alert]:
    """Raise working-overlap alerts for open PRs across alert-enabled projects.

    DB-driven so it covers every ingestion path (poll loop, backfill,
    single-PR ingest). The ``Alert`` dedup ledger keeps re-sweeps cheap
    and idempotent. Returns the newly created alerts.
    """
    if not operator_config.alerts.enabled:
        return []

    created: list[Alert] = []
    for pc in project_configs:
        if not isinstance(pc, ProjectConfig) or not pc.enabled:
            continue
        if not (pc.alerts.enabled and pc.alerts.working_overlap):
            continue
        project = Project.objects.filter(owner=pc.owner, repo=pc.repo).first()
        if project is None:
            continue

        candidates = (
            PullRequest.objects.filter(project=project, state="open", is_operator_pr=False)
            .exclude(alerts__alert_type="working-overlap")
            .order_by("number")
        )
        for pr in candidates:
            try:
                reasons = find_working_overlap_reasons(pr, pc)
            except Exception:
                logger.exception("Working-overlap check failed for PR #%d", pr.number)
                continue
            if not reasons:
                continue
            alert = _record_alert(
                alert_type="working-overlap",
                dedup_key=f"working-overlap:pr:{pr.pk}",
                title=f'{project.full_name}#{pr.number} by {pr.author}: "{pr.title}"',
                reasons=reasons,
                project=project,
                pull_request=pr,
            )
            if alert is not None:
                created.append(alert)
    return created


def sweep_security_report_alerts(
    project_configs: Sequence[object],
    operator_config: OperatorConfig,
) -> list[Alert]:
    """Raise alerts for security reports in the queue or in triage.

    Reports attached to a configured project honour that project's
    ``enabled`` flag and ``alerts`` opt-outs — a disabled project is
    silent here just like everywhere else in the worker. Reports with no
    project (or a project without a config) are governed by the
    operator-level toggle alone. Returns the newly created alerts.
    """
    if not (operator_config.alerts.enabled and operator_config.alerts.security_reports):
        return []

    config_by_project = {
        pc.full_name: pc for pc in project_configs if isinstance(pc, ProjectConfig)
    }

    candidates = (
        SecurityReport.objects.filter(status__in=ALERTABLE_REPORT_STATUSES)
        .exclude(alerts__alert_type="security-report")
        .select_related("project")
        .order_by("created_at")
    )

    created: list[Alert] = []
    for report in candidates:
        if report.project is not None:
            pc = config_by_project.get(report.project.full_name)
            if pc is not None and not (
                pc.enabled and pc.alerts.enabled and pc.alerts.security_reports
            ):
                continue

        where = "in the queue" if report.status == "new" else "in triage"
        # Pasted reports may have no title yet; fall back to the raw text,
        # flattened first so a multi-line paste yields a usable one-liner.
        title_text = _single_line(report.title) or _single_line(report.raw_text)[:80]
        reasons = [f"status: {report.status} ({where})", f"source: {report.source}"]
        if report.assessed_severity and report.assessed_severity != "unknown":
            reasons.append(f"assessed severity: {report.assessed_severity}")
        if report.project is not None:
            reasons.append(f"project: {report.project.full_name}")

        alert = _record_alert(
            alert_type="security-report",
            dedup_key=f"security-report:report:{report.pk}",
            title=f"Security report {where}: {title_text}",
            reasons=reasons,
            project=report.project,
            security_report=report,
        )
        if alert is not None:
            created.append(alert)
    return created


def alert_email_recipient(operator_config: OperatorConfig) -> str:
    """Resolve the alert email recipient (alerts.email, then digest_email)."""
    return operator_config.alerts.email.strip() or operator_config.digest_email.strip()


def render_alert_email_text(alerts: Sequence[Alert]) -> str:
    """Render alerts as a plain-text email body."""
    type_labels = dict(Alert.ALERT_TYPE_CHOICES)
    lines: list[str] = [
        f"frank the unicorn spotted {len(alerts)} thing(s) that need your attention:",
        "",
    ]
    for alert in alerts:
        lines.append(f"[{type_labels.get(alert.alert_type, alert.alert_type)}] {alert.title}")
        lines.extend(f"  - {reason}" for reason in alert.reasons)
        if alert.url:
            lines.append(f"  {alert.url}")
        elif alert.pull_request is not None and alert.pull_request.url:
            lines.append(f"  {alert.pull_request.url}")
        lines.append("")
    return "\n".join(lines)


def send_pending_alert_emails(operator_config: OperatorConfig) -> int:
    """Email all not-yet-sent alerts as one batched message.

    Returns the number of alerts emailed. Skips silently (alerts stay
    recorded, marked unsent) when no recipient is configured; they are
    picked up by a later sweep once email is configured. One sender at a
    time (``_send_lock``), so the cycle and the branch-CI sweep never email
    the same alert twice.
    """
    with _send_lock:
        return _send_pending_alert_emails(operator_config)


def _send_pending_alert_emails(operator_config: OperatorConfig) -> int:
    from django.conf import settings
    from django.core.mail import send_mail

    if not operator_config.alerts.enabled:
        return 0

    pending = list(
        Alert.objects.filter(email_sent=False).select_related("pull_request").order_by("created_at")
    )
    if not pending:
        return 0

    recipient = alert_email_recipient(operator_config)
    if not recipient:
        logger.info(
            "%d alert(s) recorded but no alert email configured "
            "(set alerts.email or digest_email). Skipping send.",
            len(pending),
        )
        return 0

    if len(pending) == 1:
        # Defensively flatten the title: a newline in an email Subject
        # raises BadHeaderError, stranding the alert unsent forever.
        subject = f"[frank alert] {_single_line(pending[0].title)}"
    else:
        subject = f"[frank alert] {len(pending)} new alerts"

    try:
        send_mail(
            subject=subject,
            message=render_alert_email_text(pending),
            from_email=getattr(settings, "DEFAULT_FROM_EMAIL", "frank@localhost"),
            recipient_list=[recipient],
            fail_silently=False,
        )
    except Exception:
        logger.exception("Failed to send alert email to %s", recipient)
        return 0

    now = timezone.now()
    for alert in pending:
        alert.email_sent = True
        alert.emailed_at = now
    Alert.objects.bulk_update(pending, ["email_sent", "emailed_at"])
    logger.info("Alert email sent to %s (%d alert(s))", recipient, len(pending))
    return len(pending)


def _branch_ci_enabled_for(pc: ProjectConfig | None, operator_config: OperatorConfig) -> bool:
    """Alert for this project's branch CI? Only a project still configured and watched:
    an incident left behind by a project since removed, or with ``branch_ci`` since
    turned off, is history on the dashboard, not news."""
    if not (operator_config.alerts.enabled and operator_config.alerts.branch_ci):
        return False
    return (
        pc is not None
        and pc.enabled
        and pc.branch_ci.enabled
        and pc.alerts.enabled
        and pc.alerts.branch_ci
    )


def branch_ci_failure_reasons(incident: BranchCIIncident) -> list[str]:
    """What the breakage alert says: where, since when, the dig, the suspects, the PRs hit."""
    from franktheunicorn.review.branch_ci import affected_assessments, causes_from

    series = incident.series
    reasons: list[str] = []
    builds = f" (builds {series.tested_branch})" if series.tested_branch != series.branch else ""
    reasons.append(
        f"workflow: {series.workflow_name or series.workflow_path} on {series.branch}"
        f"{builds}, {series.event} runs"
    )
    first = f"first red run: {incident.first_bad_sha[:10]}"
    if incident.first_bad_at is not None:
        first += f" at {incident.first_bad_at:%Y-%m-%d %H:%M} UTC"
    if incident.first_bad_run_url:
        first += f" — {incident.first_bad_run_url}"
    reasons.append(first)
    if incident.red_runs > 1:
        reasons.append(f"red {incident.red_runs} runs in a row")
    if incident.last_good_sha:
        good = f"last green: {incident.last_good_sha[:10]}"
        if incident.last_good_at is not None:
            good += f" at {incident.last_good_at:%Y-%m-%d %H:%M} UTC"
        reasons.append(good)
    jobs = [str(j) for j in incident.failing_jobs]
    if jobs:
        reasons.append(f"failed jobs: {_format_file_list(jobs)}")
    by_sha = {str(s.get("sha") or ""): s for s in incident.suspects if isinstance(s, dict)}
    for cause in causes_from(incident.root_causes):
        line = f"{cause.label}"
        if cause.cause == "flake":
            line += " — looks like a flake"
        elif cause.culprit:
            suspect = by_sha.get(cause.culprit, {})
            line += f" — likely {cause.culprit[:10]}"
            if suspect.get("author"):
                line += f" by {suspect.get('author')}"
            if suspect.get("title"):
                line += f' ("{_single_line(str(suspect.get("title")))[:100]}")'
            if cause.confidence:
                line += f", {cause.confidence} confidence"
        line += f": {_single_line(cause.summary)[:400]}"
        if cause.next_step:
            line += f" Next: {_single_line(cause.next_step)[:300]}"
        reasons.append(line)
    if incident.dig_status != "dug":
        reasons.append(
            "not dug into yet"
            + (f" ({incident.dig_error})" if incident.dig_error else "")
            + "; the dashboard shows the dig when it lands"
        )
    elif incident.dig_error:
        reasons.append(f"dig note: {incident.dig_error}")
    suspects = [s for s in incident.suspects if isinstance(s, dict)]
    if suspects:
        shown = "; ".join(
            f"{str(s.get('sha') or '')[:10]} {_single_line(str(s.get('title') or ''))[:80]}"
            f" ({s.get('author') or '?'})"
            for s in suspects[:_MAX_REASON_SUSPECTS]
        )
        extra = len(suspects) - _MAX_REASON_SUSPECTS
        reasons.append(
            f"{len(suspects)} commit(s) since green: {shown}"
            + (f" (+{extra} more)" if extra > 0 else "")
        )
    if incident.suspects_note:
        reasons.append(f"suspects: {incident.suspects_note}")
    affected = affected_assessments(incident)
    if affected:
        numbers = ", ".join(f"#{row.pull_request.number}" for row in affected[:8])
        reasons.append(
            f"{len(affected)} open PR(s) in the CI Failures queue are red on the same "
            f"jobs: {numbers}" + (" ..." if len(affected) > 8 else "")
        )
    return reasons


def sweep_branch_ci_alerts(
    project_configs: Sequence[object],
    operator_config: OperatorConfig,
) -> list[Alert]:
    """Raise breakage and recovery alerts for branch-CI incidents.

    A breakage alerts once the incident has been dug into (or the dig was at
    least tried, so a forge hiccup never holds an alert back for more than a
    sweep) and the series has been red ``branch_ci.min_failed_runs`` times.
    A recovery alerts only for an incident whose breakage was alerted.
    """
    if not (operator_config.alerts.enabled and operator_config.alerts.branch_ci):
        return []
    config_by_project = {
        pc.full_name: pc for pc in project_configs if isinstance(pc, ProjectConfig)
    }
    created: list[Alert] = []

    breaking = (
        BranchCIIncident.objects.filter(status="open", alerted=False)
        .select_related("series", "project")
        .order_by("created_at")
    )
    for incident in breaking:
        pc = config_by_project.get(incident.project.full_name)
        if not _branch_ci_enabled_for(pc, operator_config):
            continue
        if pc is None or incident.red_runs < pc.branch_ci.min_failed_runs:
            continue
        if incident.dig_status != "dug" and incident.dig_attempts < 1:
            continue
        series = incident.series
        what = f": {incident.summary}" if incident.summary else ""
        alert = _record_alert(
            alert_type="branch-ci-failure",
            dedup_key=f"branch-ci:incident:{incident.pk}",
            title=(
                f"{incident.project.full_name} {series.tested_branch} is red — "
                f"{series.workflow_name or series.workflow_path}{what}"
            ),
            reasons=branch_ci_failure_reasons(incident),
            project=incident.project,
            branch_ci_incident=incident,
            url=incident.latest_bad_run_url or incident.first_bad_run_url,
        )
        BranchCIIncident.objects.filter(pk=incident.pk).update(alerted=True)
        if alert is not None:
            created.append(alert)

    created.extend(_sweep_bisect_alerts(config_by_project, operator_config))

    recovered = (
        BranchCIIncident.objects.filter(status="resolved", alerted=True)
        .exclude(alerts__alert_type="branch-ci-recovered")
        .select_related("series", "project")
        .order_by("resolved_at")
    )
    for incident in recovered:
        pc = config_by_project.get(incident.project.full_name)
        if not _branch_ci_enabled_for(pc, operator_config):
            continue
        if pc is None or not pc.branch_ci.notify_recovery:
            continue
        series = incident.series
        duration = ""
        if incident.resolved_at is not None and incident.first_bad_at is not None:
            hours = (incident.resolved_at - incident.first_bad_at).total_seconds() / 3600
            duration = f" after {hours:.1f}h" if hours < 72 else f" after {hours / 24:.1f} days"
        reasons = [
            f"green again at {incident.resolved_sha[:10]}"
            + (f" — {incident.resolved_run_url}" if incident.resolved_run_url else ""),
            f"red since {incident.first_bad_sha[:10]} ({incident.red_runs} red run(s))",
        ]
        if incident.culprit_sha:
            reasons.append(f"the dig had blamed {incident.culprit_sha[:10]}")
        alert = _record_alert(
            alert_type="branch-ci-recovered",
            dedup_key=f"branch-ci-recovered:incident:{incident.pk}",
            title=(
                f"{incident.project.full_name} {series.tested_branch} is green again{duration}"
                f" — {series.workflow_name or series.workflow_path}"
            ),
            reasons=reasons,
            project=incident.project,
            branch_ci_incident=incident,
            url=incident.resolved_run_url,
        )
        if alert is not None:
            created.append(alert)
    return created


def branch_ci_bisect_title(bisect: BranchCIBisect) -> str:
    incident = bisect.incident
    series = incident.series
    where = f"{incident.project.full_name} {series.tested_branch}"
    workflow = series.workflow_name or series.workflow_path
    match bisect.verdict:
        case "confirmed":
            who = f" by {bisect.culprit_author}" if bisect.culprit_author else ""
            what = f' ("{bisect.culprit_title}")' if bisect.culprit_title else ""
            return (
                f"{where}: bisect confirmed {bisect.culprit_sha[:10]}{what}{who} broke {workflow}"
            )
        case "narrowed":
            return f"{where}: bisect narrowed the {workflow} breakage down"
        case "not-reproduced":
            return f"{where}: the {workflow} failure did not reproduce in a bisect (a flake?)"
        case _:
            return f"{where}: the {workflow} failure reproduces before its range too"


def branch_ci_bisect_reasons(bisect: BranchCIBisect) -> list[str]:
    """What the bisect alert says: per narrowed command, what ran where and what it found."""
    from franktheunicorn.review.branch_bisect import results_from

    reasons = [
        f"{bisect.runs_used} run(s) over {bisect.range_size} commit(s) "
        f"({bisect.good_sha[:10] or '?'}..{bisect.bad_sha[:10]})"
    ]
    for result in results_from(bisect.targets):
        line = f"{result.target.label} — {result.verdict}: {_single_line(result.note)[:400]}"
        if result.candidates:
            line += f" Candidates: {', '.join(c[:10] for c in result.candidates[:8])}"
            if len(result.candidates) > 8:
                line += f" (+{len(result.candidates) - 8} more)"
        reasons.append(line)
        reasons.append(f"  ran: {_single_line(result.target.command)[:300]}")
        if result.steps:
            reasons.append(
                "  steps: " + ", ".join(f"{s.sha[:10]} {s.outcome}" for s in result.steps)
            )
    return reasons


def _sweep_bisect_alerts(
    config_by_project: dict[str, ProjectConfig], operator_config: OperatorConfig
) -> list[Alert]:
    from franktheunicorn.review.branch_bisect import ANSWERS

    created: list[Alert] = []
    done = (
        BranchCIBisect.objects.filter(
            status="done", verdict__in=sorted(ANSWERS), incident__alerted=True
        )
        .select_related("incident__series", "incident__project")
        .order_by("finished_at")
    )
    raised = set(
        Alert.objects.filter(alert_type="branch-ci-bisected").values_list("dedup_key", flat=True)
    )
    for bisect in done:
        key = f"branch-ci-bisected:bisect:{bisect.pk}"
        if key in raised:
            continue
        incident = bisect.incident
        pc = config_by_project.get(incident.project.full_name)
        if not _branch_ci_enabled_for(pc, operator_config):
            continue
        if pc is None or not pc.branch_ci.bisect.notify:
            continue
        project = incident.project
        url = (
            f"https://github.com/{project.owner}/{project.repo}/commit/{bisect.culprit_sha}"
            if bisect.culprit_sha
            else incident.first_bad_run_url
        )
        alert = _record_alert(
            alert_type="branch-ci-bisected",
            dedup_key=key,
            title=branch_ci_bisect_title(bisect),
            reasons=branch_ci_bisect_reasons(bisect),
            project=project,
            branch_ci_incident=incident,
            url=url,
        )
        if alert is not None:
            created.append(alert)
    return created


def run_branch_ci_alerts(
    project_configs: Sequence[object],
    operator_config: OperatorConfig | None,
) -> int:
    """Raise the branch-CI alerts and send the email now. Never raises.

    Called by the branch-CI sweep (a bulk-pool thread) so a broken master is
    in the operator's inbox within a sweep, not at the end of a poll cycle
    that runs for hours on Spark. Logs, at INFO, why nothing went out when
    alert mode is off — an incident on the dashboard that nobody was told
    about is the thing this exists to prevent.
    """
    if operator_config is None:
        return 0
    if not (operator_config.alerts.enabled and operator_config.alerts.branch_ci):
        pending = BranchCIIncident.objects.filter(status="open", alerted=False).count()
        if pending:
            logger.info(
                "Branch CI: %d open incident(s) not alerted — set alerts.enabled (and "
                "alerts.email or digest_email) in operator.yaml to be emailed%s",
                pending,
                "" if operator_config.alerts.branch_ci else " (alerts.branch_ci is false)",
            )
        return 0
    try:
        created = sweep_branch_ci_alerts(project_configs, operator_config)
        if created:
            logger.info("Branch CI: %d alert(s) raised", len(created))
        return send_pending_alert_emails(operator_config)
    except Exception:
        logger.exception("Branch-CI alert sweep failed")
        return 0


def run_alert_sweep(
    project_configs: Sequence[object],
    operator_config: OperatorConfig | None,
) -> None:
    """Detect new alerts and send the batched email. Never raises.

    Called once per worker poll cycle, after PR polling and security
    email ingestion, so both alert sources see this cycle's data.
    """
    if operator_config is None or not operator_config.alerts.enabled:
        return
    try:
        new_pr_alerts = sweep_pr_alerts(project_configs, operator_config)
        new_report_alerts = sweep_security_report_alerts(project_configs, operator_config)
        new_branch_alerts = sweep_branch_ci_alerts(project_configs, operator_config)
        if new_pr_alerts or new_report_alerts or new_branch_alerts:
            logger.info(
                "Alert sweep: %d working-overlap, %d security-report, %d branch-CI alert(s) raised",
                len(new_pr_alerts),
                len(new_report_alerts),
                len(new_branch_alerts),
            )
        send_pending_alert_emails(operator_config)
    except Exception:
        logger.exception("Alert sweep failed")
