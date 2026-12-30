"""
Dashboard views — server-rendered HTML with htmx interactivity.

Function-based views. No SPA, no React. htmx for all dynamic updates.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, TypedDict
from urllib.parse import urlencode

if TYPE_CHECKING:
    from collections.abc import Sequence

    from franktheunicorn.config.models import OperatorConfig, ProjectConfig
    from franktheunicorn.core.models import BranchCIIncident
    from franktheunicorn.security.sheet_sync import SheetImportResult
    from franktheunicorn.security.zip_import import ZipImportResult

from django.contrib import messages
from django.db import transaction
from django.db.models import Case, Count, F, IntegerField, Max, Min, Q, QuerySet, Sum, Value, When
from django.db.models.expressions import OrderBy
from django.http import HttpRequest, HttpResponse, StreamingHttpResponse

# StreamingHttpResponse is not an HttpResponse — both descend from
# HttpResponseBase — so the streaming CSV view is annotated with the base.
from django.http.response import HttpResponseBase
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from django.views.decorators.http import require_POST

from franktheunicorn.config.models import AttentionConfig
from franktheunicorn.core.committers import committers_for_pr
from franktheunicorn.core.models import (
    CI_BAD_BASE_QUEUE,
    CI_FAILURES_QUEUE,
    CI_FLAKES_QUEUE,
    FORK_SETUP_QUEUE,
    ZOMBIE_QUEUE,
    AgentFeedback,
    AgentVibe,
    AntiPattern,
    CICheckHistory,
    CIFailureAssessment,
    CostRecord,
    DependencyChange,
    EmailScanRecord,
    ForkSetupAssessment,
    HardeningIdea,
    IntroducedBug,
    MergeReadinessFeedback,
    OperatorAction,
    Project,
    PullRequest,
    ReviewDraft,
    SecurityRecheckRun,
    SecurityReport,
    SecurityTriageFeedback,
    SecurityTriageGuidance,
    TentativeCveMatch,
    TestRun,
    WorkerCommand,
    ZombieAssessment,
    ZombieScanState,
)
from franktheunicorn.scoring.attention import (
    SEEKING_REVIEW_QUEUE,
    SMALL_OLD_QUEUE,
    seeking_review_q,
    small_old_q,
)
from franktheunicorn.scoring.merge_readiness import (
    ALMOST_READY_QUEUE,
    LISTED_VERDICTS,
    READINESS_UPDATE_FIELDS,
    build_rebase_request,
    learned_rules_summary,
    record_merge_feedback,
    refresh_merge_readiness,
    refresh_review_and_ci_state,
)
from franktheunicorn.scoring.reviewer_standing import Reviewer, merge_intent_reviewer, reviewers
from franktheunicorn.security import agent_source
from franktheunicorn.security.queue import SECURITY_EVAL_COMMANDS, in_flight_statuses

logger = logging.getLogger(__name__)

#: The "Security Findings" tab key. Not a ``PullRequest.queue`` value —
#: like ``ALMOST_READY_QUEUE`` it cuts across the routing queues, filtering
#: open PRs that have at least one security-category line finding (the
#: ``security`` / ``security-context`` LLM checks). A PR can be in the
#: ``review`` queue AND have security findings, so it shows under both tabs.
SECURITY_FINDINGS_QUEUE = "security-findings"

#: The "Approved w/ Critical" tab key. Also not a ``PullRequest.queue`` value:
#: it filters open PRs flagged by review/approved_critical.py — a committer
#: has approved (so it is probably about to merge) and a reviewer found a
#: critical-severity draft. Rare by design; every row deserves a look today.
APPROVED_CRITICAL_QUEUE = "approved-critical"

#: The "Areas of Interest" tab key. Not a ``PullRequest.queue`` value: it
#: filters open PRs on ``PullRequest.areas_of_interest``, the project's
#: ``review_areas_of_interest`` entries the PR's files, title, description or
#: labels matched (scoring/areas.py). A PR stays in whatever queue it was
#: routed to as well — touching the transpiler does not stop a PR being from a
#: new contributor.
AREAS_OF_INTEREST_QUEUE = "areas-of-interest"

#: The "My Team" tab key. Not a ``PullRequest.queue`` value either: it filters
#: open PRs on their author, against ``team.members`` in operator.yaml, so a
#: teammate's PR shows here as well as wherever it was routed.
MY_TEAM_QUEUE = "my-team"

#: The three CI-failure tabs and the ``CIFailureAssessment.lane`` each lists.
#: One set of rows (review/ci_failure.py) split on whether anything is the
#: author's to change: ``ci-failures`` keeps the real, the unclear and the
#: not-yet-read; of the rest, ``ci-bad-base`` the ones red because the base
#: branch was (rebase once it is fixed) and ``ci-flakes`` the plain flakes.
CI_FAILURE_LANES: dict[str, str] = {
    CI_FAILURES_QUEUE: CIFailureAssessment.LANE_REAL,
    CI_BAD_BASE_QUEUE: CIFailureAssessment.LANE_BASE,
    CI_FLAKES_QUEUE: CIFailureAssessment.LANE_FLAKE,
}

#: The "Small & Old" and "Asking for Review" tab keys (scoring/attention.py)
#: are not ``PullRequest.queue`` values either. Both filter open PRs on who has
#: looked and who has asked, against the clock at page load: a small diff
#: opened long ago that no reviewer has touched, and a PR whose author keeps
#: asking for eyes with nobody answering.

#: The tab bar's groups, in display order. Seventeen flat tabs wrapped to three
#: rows on a laptop and five on a phone, with nothing to say which belonged
#: together; each QUEUE_TABS entry names its group, and group_queue_tabs() lays
#: them out. The labels are short on purpose: they share a line with the tabs.
QUEUE_TAB_GROUPS: list[tuple[str, str]] = [
    ("review", "To review"),
    ("merge", "Merge"),
    ("ci", "CI"),
    ("mine", "Mine"),
    ("triage", "Triage"),
]

# Queue definitions for the tab bar, listed group by group in display order.
# "almost-ready" is not a PullRequest.queue value: it cuts across the
# moderation queues (a new contributor's PR can be almost ready) and is
# filtered on merge_readiness_verdict instead.
QUEUE_TABS: list[dict[str, str]] = [
    {"key": "review", "label": "Review", "group": "review"},
    # Open PRs touching one of the project's areas of interest, wherever they
    # were routed. Next to Review: it is the other answer to "what should I
    # look at", by subject rather than by score.
    {"key": AREAS_OF_INTEREST_QUEUE, "label": "Areas of Interest", "group": "review"},
    # The two "nobody is looking" tabs, after the by-score and by-subject ones:
    # cheap reads that never got love, and authors asking into silence.
    {"key": SMALL_OLD_QUEUE, "label": "Small & Old", "group": "review"},
    {"key": SEEKING_REVIEW_QUEUE, "label": "Asking for Review", "group": "review"},
    {"key": APPROVED_CRITICAL_QUEUE, "label": "Approved w/ Critical", "group": "review"},
    {
        "key": SECURITY_FINDINGS_QUEUE,
        "label": "Security Findings",
        "icon": "dashboard/img/shield.svg",
        "group": "review",
    },
    {"key": "new-contributor", "label": "New Contributors", "group": "review"},
    {"key": "ai-generated", "label": "AI-Generated", "group": "review"},
    # Open PRs whose CI is red on their current head, each with a drafted
    # comment for the author (review/ci_failure.py), in three tabs: failures
    # that look real (or that nobody has read yet), ones that failed because
    # the base branch was broken, and likely flakes. All cut across the routing queues like
    # almost-ready does; index() attaches the per-PR panel. Under "To review"
    # because each row is a draft waiting on the operator, like a review is.
    {"key": CI_FAILURES_QUEUE, "label": "CI: Real Failures", "group": "review"},
    {"key": CI_BAD_BASE_QUEUE, "label": "CI: Bad Base", "group": "review"},
    {"key": CI_FLAKES_QUEUE, "label": "CI: Likely Flakes", "group": "review"},
    {"key": ALMOST_READY_QUEUE, "label": "Almost Ready to Merge", "group": "merge"},
    {"key": "intending-to-merge", "label": "Intending to Merge", "group": "merge"},
    {"key": "backport", "label": "Backports", "group": "merge"},
    # Open PRs whose CI never ran: the author's fork needs a setting changed
    # (Actions off, a PR from fork master, a branch too old for the build
    # workflow), or upstream runs wait for a maintainer (review/fork_setup.py).
    {"key": FORK_SETUP_QUEUE, "label": "Fork Setup", "group": "ci"},
    {"key": "your-prs", "label": "Your PRs", "group": "mine"},
    {"key": MY_TEAM_QUEUE, "label": "My Team", "group": "mine"},
    {"key": "mentioned", "label": "Mentioned", "group": "mine"},
    {"key": "needs-triage", "label": "Needs Triage", "group": "triage"},
    {"key": "consider-closing", "label": "Consider Closing", "group": "triage"},
    {"key": "wip", "label": "WIP", "group": "triage"},
    # Closed-but-unmerged PRs whose JIRA is still open (review/zombie.py). The
    # one tab whose rows are not open PRs; index() knows.
    {
        "key": ZOMBIE_QUEUE,
        "label": "Zombie Queue",
        "icon": "dashboard/img/zombie-duck.svg",
        "group": "triage",
    },
]


class QueueTabGroup(TypedDict):
    """One labelled run of tabs in the inbox's tab bar (or optgroup in its picker)."""

    key: str
    label: str
    tabs: list[dict[str, object]]


def group_queue_tabs(
    tabs: Sequence[dict[str, object]], active: str, *, fold_empty: bool = True
) -> tuple[list[QueueTabGroup], list[dict[str, object]]]:
    """Lay the tab bar out: ``(groups, empty)``.

    ``groups`` is QUEUE_TAB_GROUPS order, each ``{"key", "label", "tabs"}``
    holding the tabs with something in them (the tabs' own order kept); a
    group left with none is dropped. ``empty`` is every tab with a zero count,
    which the bar folds behind one "N empty" disclosure rather than hiding:
    the Zombie, CI Failures and Fork Setup tabs are where the buttons that
    fill them live, so an empty tab must stay one click away. The active tab
    is never folded, whatever its count — the bar has to show where you are.
    With ``fold_empty=False`` every tab stays in its group and ``empty`` is
    ``[]`` — the phone's queue picker, where an empty option costs no space
    and is easier to find under its own group. A tab naming no known group
    goes last, in a group of its own, so a new tab without one is visible
    rather than lost.
    """
    labels = dict(QUEUE_TAB_GROUPS)
    by_group: dict[str, list[dict[str, object]]] = {key: [] for key, _ in QUEUE_TAB_GROUPS}
    empty: list[dict[str, object]] = []
    for tab in tabs:
        if fold_empty and not tab.get("count") and tab.get("key") != active:
            empty.append(tab)
            continue
        group = str(tab.get("group", ""))
        by_group.setdefault(group if group in labels else "", []).append(tab)
    groups = [
        QueueTabGroup(key=key, label=labels.get(key, "Other"), tabs=members)
        for key, members in by_group.items()
        if members
    ]
    return groups, empty


# Valid project type values and their human-readable labels.
VALID_PROJECT_TYPES: frozenset[str] = frozenset({"asf", "personal", "org"})
PROJECT_TYPE_LABELS: dict[str, str] = {"asf": "ASF", "personal": "Personal", "org": "Organization"}


def _get_workspace_projects(request: HttpRequest) -> list[str] | None:
    """Get project full_names for the active workspace from cookie.

    Returns None for "all" workspace (no filtering).
    """
    workspace = request.COOKIES.get("workspace", "all")
    if workspace == "all":
        return None
    try:
        from django.conf import settings

        from franktheunicorn.config.loader import load_operator_config

        config = load_operator_config(settings.FRANK_OPERATOR_CONFIG)
        workspaces = getattr(config, "workspaces", {})
        if workspace in workspaces:
            ws = workspaces[workspace]
            projects = ws.get("projects", "*") if isinstance(ws, dict) else "*"
            if projects != "*":
                return list(projects)
    except Exception:
        pass
    return None


def _build_workspace_q(workspace_projects: list[str]) -> Q:
    """Build a Q filter for a list of 'owner/repo' project full names."""
    q = Q()
    for full_name in workspace_projects:
        parts = full_name.split("/", 1)
        if len(parts) == 2:
            q |= Q(project__owner=parts[0], project__repo=parts[1])
    return q


def _parse_project_slug(project: str) -> tuple[str, str] | None:
    """Parse an ``owner/repo`` project slug, returning ``(owner, repo)`` or ``None``."""
    if not project:
        return None
    parts = project.split("/", 1)
    if len(parts) == 2:
        return parts[0], parts[1]
    return None


def _queue_members_q(queue: str, readiness_off: Q | None = None, team: Sequence[str] = ()) -> Q:
    """The rows a queue tab shows.

    Every tab but two is open PRs routed to it. The Zombie Queue holds closed
    PRs — that is the point of it — minus the ones the operator dismissed,
    which keep their assessment row so a re-scan does not bring them back.
    The almost-ready tab is not a routing queue: it filters open PRs on the
    readiness verdict, leaving out ``readiness_off`` (projects whose config
    disables it) whatever their stored verdict says.
    """
    if queue == ZOMBIE_QUEUE:
        return Q(queue=ZOMBIE_QUEUE) & ~Q(zombie_assessment__disposition="dismissed")
    if queue == ALMOST_READY_QUEUE:
        q = Q(state="open", merge_readiness_verdict__in=LISTED_VERDICTS)
        if readiness_off is not None:
            q &= ~readiness_off
        return q
    if queue in CI_FAILURE_LANES:
        # Open, still red on the head the assessment describes, and not yet
        # posted or dismissed, in this tab's lane — see
        # CIFailureAssessment.queue_q.
        return CIFailureAssessment.queue_q(CI_FAILURE_LANES[queue])
    if queue == FORK_SETUP_QUEUE:
        # Diagnosed on the current head, with a comment or an approval still
        # to do — see ForkSetupAssessment.queue_q.
        return ForkSetupAssessment.queue_q()
    if queue == SECURITY_FINDINGS_QUEUE:
        # Open PRs with at least one security-category line finding (the
        # ``security`` / ``security-context`` LLM checks). A subquery, not a
        # JOIN, so a PR with several security findings is not duplicated.
        security_pr_ids = ReviewDraft.objects.filter(
            ReviewDraft.line_finding_q(),
            category__in=("security", "security-context"),
        ).values_list("pull_request_id", flat=True)
        return Q(state="open", pk__in=security_pr_ids)
    if queue == APPROVED_CRITICAL_QUEUE:
        # A committer approved it and a reviewer left a critical-severity
        # draft — recomputed on every agent run (review/approved_critical.py).
        return Q(state="open", approved_critical=True)
    if queue == AREAS_OF_INTEREST_QUEUE:
        # Open PRs whose stored match list is not empty — written with the
        # routing on every refresh, and by relabel_prs after a config edit.
        return Q(state="open") & PullRequest.areas_of_interest_q()
    if queue == SMALL_OLD_QUEUE:
        attention = _attention_config()
        return small_old_q(attention.small_old, ignore=attention.ignore_logins)
    if queue == SEEKING_REVIEW_QUEUE:
        attention = _attention_config()
        return seeking_review_q(attention.seeking_review, ignore=attention.ignore_logins)
    if queue == MY_TEAM_QUEUE:
        # Open PRs a teammate authored. Case-insensitive per login: the config
        # and the forge need not agree on casing. No team, no rows.
        if not team:
            return Q(pk__in=[])
        by_team = Q()
        for login in team:
            by_team |= Q(author__iexact=login)
        return Q(state="open") & by_team
    # A PR can be in several queues at once; match membership, not just the
    # primary queue, so e.g. a mentioned new-contributor PR shows under both
    # tabs. PullRequest.queue_filter is SQLite-safe (no JSON-array contains).
    return Q(state="open") & PullRequest.queue_filter(queue)


def _zombie_tab_context() -> dict[str, object]:
    """What the Zombie Queue tab shows above its rows: where each scan got to,
    whether a sweep is in flight, and whether anything can assess what it finds."""
    from franktheunicorn.config.loader import get_operator_config
    from franktheunicorn.review.zombie import resolve_backend, zombie_projects
    from franktheunicorn.security.queue import in_flight_statuses

    eligible = zombie_projects()
    states = {
        st.project_id: st
        for st in ZombieScanState.objects.filter(
            project_id__in=[project.pk for project, _config in eligible]
        )
    }
    scan_rows = [
        {"project": project.full_name, "state": states.get(project.pk)}
        for project, _config in eligible
    ]
    scan_in_flight = WorkerCommand.objects.filter(
        command="scan_zombie_prs", status__in=in_flight_statuses()
    ).exists()
    last_scan = (
        WorkerCommand.objects.filter(command="scan_zombie_prs").order_by("-created_at").first()
    )
    backend_configured = True
    try:
        backend_configured = resolve_backend(get_operator_config()) is not None
    except Exception:
        logger.debug("Could not resolve the zombie assessment backend", exc_info=True)
    return {
        "zombie_scan_rows": scan_rows,
        "zombie_scan_in_flight": scan_in_flight,
        "zombie_last_scan": last_scan,
        "zombie_backend_configured": backend_configured,
        "zombie_dismissed_count": ZombieAssessment.objects.filter(disposition="dismissed").count(),
    }


def index(request: HttpRequest) -> HttpResponse:
    """Main dashboard: list of PRs sorted by interest score with queue tabs.

    Supports optional GET filters:
    - ``queue``: one of the QUEUE_TABS keys (default ``review``)
    - ``project_type``: one of ``asf``, ``personal``, ``org`` (default all)
    - ``project``: an ``owner/repo`` string to narrow to a single project (default all)
    """
    queue = request.GET.get("queue", "review")
    project_type = request.GET.get("project_type", "")
    project = request.GET.get("project", "")
    workspace_projects = _get_workspace_projects(request)
    team = _team_members()

    # Projects that turned merge readiness off keep no place in that tab,
    # whatever their rows still say (the poller clears those within the hour).
    readiness_off = _merge_readiness_disabled_q()
    prs = (
        PullRequest.objects.select_related("project")
        .filter(_queue_members_q(queue, readiness_off, team), project__enabled=True)
        .filter(Project.configured_q(lookup="project"))
        .annotate(last_local_action_at=Max("actions__created_at"))
        .order_by(*_queue_ordering(queue))
    )

    if workspace_projects is not None:
        prs = prs.filter(_build_workspace_q(workspace_projects))

    # Apply project-type filter (ignore unknown values).
    active_project_type = project_type if project_type in VALID_PROJECT_TYPES else ""
    if active_project_type:
        prs = prs.filter(project__project_type=active_project_type)

    # Apply specific-project filter (ignore malformed values).
    parsed_project = _parse_project_slug(project)
    active_project = project if parsed_project is not None else ""
    if parsed_project is not None:
        prs = prs.filter(project__owner=parsed_project[0], project__repo=parsed_project[1])

    # Slice to displayed rows first, then fetch findings counts in a single
    # grouped query keyed by those PR ids. Avoids a JOIN + GROUP BY across all
    # open PRs (which would block index use for the order_by).
    pr_list: list[PullRequest] = list(prs[:100])
    if pr_list:
        pr_ids = [pr.pk for pr in pr_list]
        finding_counts = dict(
            ReviewDraft.objects.filter(ReviewDraft.line_finding_q())
            .filter(pull_request_id__in=pr_ids)
            .values("pull_request_id")
            .annotate(c=Count("id"))
            .values_list("pull_request_id", "c")
        )
        # Security-category finding counts — the badge on each row says how
        # many security concerns to look at. Computed on every tab (like
        # findings_count) so a security flag is visible without switching.
        security_counts: dict[int, int] = dict(
            ReviewDraft.objects.filter(
                ReviewDraft.line_finding_q(),
                category__in=("security", "security-context"),
                pull_request_id__in=pr_ids,
            )
            .values("pull_request_id")
            .annotate(c=Count("id"))
            .values_list("pull_request_id", "c")
        )
        # Fetch the latest completed test run verdict per PR.
        # Order by created_at DESC and pick the first per PR (SQLite-compatible).
        latest_verdicts: dict[int, str] = {}
        for run_pr_id, verdict in (
            TestRun.objects.filter(
                pull_request_id__in=pr_ids,
                status="completed",
                differential_verdict__isnull=False,
            )
            .order_by("-created_at")
            .values_list("pull_request_id", "differential_verdict")
        ):
            if run_pr_id not in latest_verdicts and verdict is not None:
                latest_verdicts[run_pr_id] = verdict
        zombies: dict[int, ZombieAssessment] = {}
        if queue == ZOMBIE_QUEUE:
            zombies = {
                a.pull_request_id: a
                for a in ZombieAssessment.objects.filter(pull_request_id__in=pr_ids)
            }
        # PRs with an in-flight run_agents — one set, not a per-row query, so a
        # 100-row list doesn't become 100 lookups. Lets the row show "Queued for
        # Run" the same way the detail page does (a wiped-then-deduped PR is
        # otherwise indistinguishable from one nobody's looked at).
        run_in_flight_pr_ids = set(
            WorkerCommand.objects.filter(
                command="run_agents",
                status__in=in_flight_statuses(),
                pull_request_id__in=pr_ids,
            )
            .values_list("pull_request_id", flat=True)
            .distinct()
        )
        for pr in pr_list:
            pr.findings_count = finding_counts.get(pr.pk, 0)  # type: ignore[attr-defined]
            pr.latest_test_verdict = latest_verdicts.get(pr.pk)  # type: ignore[attr-defined]
            pr.zombie = zombies.get(pr.pk)  # type: ignore[attr-defined]
            pr.run_in_flight = pr.pk in run_in_flight_pr_ids  # type: ignore[attr-defined]
            pr.security_findings_count = security_counts.get(pr.pk, 0)  # type: ignore[attr-defined]
        if any(pr.merge_intent for pr in pr_list):
            list_configs = _project_configs_by_name()
            for pr in pr_list:
                pr.merge_intent_reviewer = _merge_intent_reviewer(  # type: ignore[attr-defined]
                    pr, list_configs.get(pr.project.full_name.lower())
                )

    # The almost-ready tab carries its own per-PR panel (verdict, reasons,
    # buttons) and a header of what the queue has learned from past verdicts.
    learned_rules: list[str] = []
    if queue == ALMOST_READY_QUEUE:
        operator_username = _operator_username()
        config_by_name = _project_configs_by_name()
        for pr in pr_list:
            pr.candidate = _merge_candidate_context(  # type: ignore[attr-defined]
                pr, config_by_name.get(pr.project.full_name.lower()), operator_username
            )
        for project_row in {pr.project for pr in pr_list}:
            learned_rules.extend(
                f"{project_row.full_name}: {line}" for line in learned_rules_summary(project_row)
            )

    # The two CI-failure tabs carry their own per-PR panel too: what failed,
    # whose problem it looks like, and the drafted comment with its buttons.
    ci_failure_tab: dict[str, object] = {}
    if queue in CI_FAILURE_LANES:
        operator_username = _operator_username()
        pr_ids = [pr.pk for pr in pr_list]
        rows = {
            row.pull_request_id: row
            for row in CIFailureAssessment.objects.filter(pull_request_id__in=pr_ids)
        }
        classify_in_flight = set(
            WorkerCommand.objects.filter(
                command="classify_pr_ci",
                status__in=in_flight_statuses(),
                pull_request_id__in=pr_ids,
            ).values_list("pull_request_id", flat=True)
        )
        for pr in pr_list:
            pr.ci_failure_panel = _ci_failure_context(  # type: ignore[attr-defined]
                pr,
                rows.get(pr.pk),
                operator_username,
                in_flight=pr.pk in classify_in_flight,
            )
        ci_failure_tab = _ci_failure_tab_context()
        ci_failure_tab["lane"] = CI_FAILURE_LANES[queue]

    # The Fork Setup tab: the diagnosis, the drafted comment, the approval button.
    fork_setup_tab: dict[str, object] = {}
    if queue == FORK_SETUP_QUEUE:
        operator_username = _operator_username()
        pr_ids = [pr.pk for pr in pr_list]
        fs_rows = {
            row.pull_request_id: row
            for row in ForkSetupAssessment.objects.filter(pull_request_id__in=pr_ids)
        }
        fs_in_flight = set(
            WorkerCommand.objects.filter(
                command="diagnose_fork_setup",
                status__in=in_flight_statuses(),
                pull_request_id__in=pr_ids,
            ).values_list("pull_request_id", flat=True)
        )
        for pr in pr_list:
            pr.fork_setup_panel = _fork_setup_context(  # type: ignore[attr-defined]
                pr, fs_rows.get(pr.pk), operator_username, in_flight=pr.pk in fs_in_flight
            )
        fork_setup_tab = _fork_setup_tab_context()

    # Count PRs per queue for tab badges (respects the same project/type filters).
    # No state filter here: each tab adds its own, because the zombie tab's rows
    # are closed PRs and every other tab's are open ones.
    base_qs = PullRequest.objects.filter(project__enabled=True).filter(
        Project.configured_q(lookup="project")
    )
    if workspace_projects is not None:
        base_qs = base_qs.filter(_build_workspace_q(workspace_projects))
    if active_project_type:
        base_qs = base_qs.filter(project__project_type=active_project_type)
    if parsed_project is not None:
        base_qs = base_qs.filter(project__owner=parsed_project[0], project__repo=parsed_project[1])
    queue_counts: dict[str, int] = {
        tab["key"]: base_qs.filter(_queue_members_q(tab["key"], readiness_off, team)).count()
        for tab in QUEUE_TABS
    }
    queue_tabs_with_counts: list[dict[str, object]] = [
        {**tab, "count": queue_counts.get(tab["key"], 0)} for tab in QUEUE_TABS
    ]
    queue_tab_groups, empty_queue_tabs = group_queue_tabs(queue_tabs_with_counts, queue)
    queue_picker_groups, _ = group_queue_tabs(queue_tabs_with_counts, queue, fold_empty=False)

    enabled_projects_qs = Project.objects.filter(enabled=True).filter(Project.configured_q())
    available_type_keys = list(
        enabled_projects_qs.values_list("project_type", flat=True)
        .distinct()
        .order_by("project_type")
    )
    available_project_types = [
        {"key": k, "label": PROJECT_TYPE_LABELS.get(k, k)} for k in available_type_keys
    ]
    # Narrow project list to the selected type so the second selector is contextual.
    projects_qs = enabled_projects_qs.order_by("owner", "repo")
    if active_project_type:
        projects_qs = projects_qs.filter(project_type=active_project_type)
    available_projects = list(projects_qs.values("owner", "repo"))

    zombie_context: dict[str, object] = {}
    if queue == ZOMBIE_QUEUE:
        zombie_context = _zombie_tab_context()

    return render(
        request,
        "dashboard/pr_list.html",
        {
            **zombie_context,
            "pull_requests": pr_list,
            "queue_tabs": queue_tabs_with_counts,
            "queue_tab_groups": queue_tab_groups,
            "empty_queue_tabs": empty_queue_tabs,
            "queue_picker_groups": queue_picker_groups,
            "active_queue_is_tab": any(tab["key"] == queue for tab in QUEUE_TABS),
            "active_queue": queue,
            "queue_counts": queue_counts,
            "active_project_type": active_project_type,
            "active_project": active_project,
            "available_project_types": available_project_types,
            "available_projects": available_projects,
            "learned_rules": learned_rules,
            "almost_ready_queue": ALMOST_READY_QUEUE,
            "security_findings_queue": SECURITY_FINDINGS_QUEUE,
            "areas_of_interest_queue": AREAS_OF_INTEREST_QUEUE,
            "ci_failures_queue": CI_FAILURES_QUEUE,
            "ci_flakes_queue": CI_FLAKES_QUEUE,
            "ci_bad_base_queue": CI_BAD_BASE_QUEUE,
            "is_ci_failure_tab": queue in CI_FAILURE_LANES,
            "ci_failure_tab": ci_failure_tab,
            "fork_setup_queue": FORK_SETUP_QUEUE,
            "fork_setup_tab": fork_setup_tab,
            "my_team_queue": MY_TEAM_QUEUE,
            "small_old_queue": SMALL_OLD_QUEUE,
            "seeking_review_queue": SEEKING_REVIEW_QUEUE,
            "attention_config": _attention_config(),
            "team_members": team,
        },
    )


def _attention_config() -> AttentionConfig:
    """``attention`` from operator.yaml; the defaults when it can't be read."""
    try:
        from franktheunicorn.config.loader import get_operator_config

        attention = get_operator_config().attention
    except Exception:
        logger.debug("Could not read attention from the operator config", exc_info=True)
        return AttentionConfig()
    return attention if isinstance(attention, AttentionConfig) else AttentionConfig()


def _team_members() -> list[str]:
    """``team.members`` from operator.yaml; empty when it can't be read."""
    try:
        from franktheunicorn.config.loader import get_operator_config

        return list(get_operator_config().team.members)
    except Exception:
        logger.debug("Could not read team.members from the operator config", exc_info=True)
        return []


def _merge_readiness_disabled_q() -> Q | None:
    """A Q matching PRs of projects with ``merge_readiness.enabled: false``, or None."""
    disabled = [
        (c.owner, c.repo)
        for c in _project_configs_by_name().values()
        if not c.merge_readiness.enabled
    ]
    if not disabled:
        return None
    q = Q()
    for owner, repo in disabled:
        q |= Q(project__owner__iexact=owner, project__repo__iexact=repo)
    return q


def _queue_ordering(queue: str) -> tuple[str | OrderBy, ...]:
    if queue == ALMOST_READY_QUEUE:
        return ("-merge_readiness_score", "-interest_score", "-github_updated_at")
    if queue == ZOMBIE_QUEUE:
        # Newest zombie first — the scan works backwards through closed PRs,
        # so this is also "most recently closed first", which is the order a
        # revival is cheap in. Interest scores are 0 on closed rows anyway.
        return ("-zombie_assessment__created_at", "-number")
    if queue in CI_FAILURE_LANES:
        # The ones with a draft to read first, most recently classified on top;
        # then what is still waiting for the worker, by upstream activity.
        return (F("ci_failure__classified_at").desc(nulls_last=True), "-github_updated_at")
    if queue == FORK_SETUP_QUEUE:
        # The approvals first (one press unblocks a PR), then the drafts, newest
        # diagnosis on top.
        return (
            "-fork_setup__needs_maintainer",
            F("fork_setup__checked_at").desc(nulls_last=True),
            "-github_updated_at",
        )
    if queue == MY_TEAM_QUEUE:
        # A "what is my team up to" list: latest activity on top, whatever it
        # scored — a teammate's PR is worth knowing about at any score.
        return ("-github_updated_at", "-number")
    if queue == SMALL_OLD_QUEUE:
        # Never looked at first, then the longest since anybody did; within
        # that, the oldest PR. Score is beside the point: these are the ones
        # the score never surfaced.
        return (
            F("reviewer_last_activity_at").asc(nulls_first=True),
            F("github_created_at").asc(nulls_last=True),
        )
    if queue == SEEKING_REVIEW_QUEUE:
        # Whoever has waited longest on an unanswered ask.
        return (F("author_first_ask_at").asc(nulls_last=True), "-author_ask_count")
    if queue == "intending-to-merge":
        # A follow-up list, not a triage list: the approval that has waited
        # longest is the one to act on first, whatever it scored.
        return (F("merge_intent_at").asc(nulls_last=True), "-github_updated_at")
    # interest_score saturates at 1.0, so break ties by the un-clamped raw
    # score: a PR with every strong signal firing sorts above a merely-good one.
    return ("-interest_score", "-interest_score_raw", "-github_updated_at")


@require_POST
def set_workspace(request: HttpRequest) -> HttpResponse:
    """Set the active workspace via cookie.

    POST-only because this is a mutation. The cookie is HttpOnly + SameSite=Lax
    — it stores a workspace identifier, not a session token, but JS access is
    unnecessary and SameSite limits CSRF surface.
    """
    from django.conf import settings

    workspace = request.POST.get("workspace", "all")
    response = redirect("dashboard:index")
    response.set_cookie(
        "workspace",
        workspace,
        max_age=86400 * 365,
        httponly=True,
        samesite="Lax",
        secure=not settings.DEBUG,
    )
    return response


def _draft_source_key(draft: ReviewDraft) -> str:
    """Return the primary source identifier for a draft.

    Prefers the first entry in ``draft.sources``; falls back to
    ``backend_used`` and then ``"unknown"``. LLM-backend sources carry a
    "provider/model" tag — strip the model so drafts group by provider,
    matching ``models_by_source`` in ``build_agent_run_summary``.
    """
    if draft.sources:
        return str(draft.sources[0]).split("/", 1)[0]
    if draft.backend_used:
        return draft.backend_used.split("/", 1)[0]
    return "unknown"


# Maximum number of characters to show for a finding's body snippet in the
# agent run summary table.
_BODY_SNIPPET_MAX_LEN = 120


def build_agent_run_summary(
    pr: PullRequest,
    operator_config: OperatorConfig,
    project_config: ProjectConfig | None,
) -> list[dict[str, object]]:
    """Build a structured summary of which agents ran (or were configured) for a PR.

    Returns a list of dicts, one per agent, ordered by: LLM backends first,
    then CodeRabbit, then agent CLI reviewers, then LLM checks, then
    shepherding, then any extra sources found in the database that were not
    part of the configured set.

    Each dict has the following keys:

    - ``source``: internal source key (matches ``ReviewDraft.sources[0]``)
    - ``display_name``: human-readable agent name
    - ``did_run``: True if at least one draft was produced by this agent
    - ``total``: total finding count (including auto-suppressed)
    - ``active``: non-suppressed finding count
    - ``suppressed``: auto-suppressed count
    - ``pending`` / ``accepted`` / ``edited`` / ``rejected`` / ``posted`` /
      ``recalled``: per-status counts for non-suppressed drafts
    - ``findings``: list of line-level dicts with ``file_path``, ``line_number``,
      ``severity``, ``category``, ``body_snippet``, ``is_suppressed``, ``status``
    """
    from collections import defaultdict

    # Fetch all drafts (including suppressed) for this PR in a single query.
    all_drafts = list(
        ReviewDraft.objects.filter(pull_request=pr).order_by("file_path", "line_number")
    )

    # Group drafts by their primary source key.
    source_drafts: dict[str, list[ReviewDraft]] = defaultdict(list)
    for draft in all_drafts:
        source_drafts[_draft_source_key(draft)].append(draft)

    # Build the ordered list of configured (expected) agents.
    configured: list[tuple[str, str]] = []  # (source_key, display_name)

    from franktheunicorn.worker.runner import llm_run_key, resolve_agent_cli_reviewers

    # 1. LLM backends from operator config. Drafts are tagged by provider, so
    # three openai backends are one row, not three copies of the same drafts.
    # The pipeline records each provider's turn under llm_run_key.
    models_by_source: dict[str, list[str]] = {}
    for backend in operator_config.llm_backends:
        source_key = "agent" if backend.provider == "stub" else backend.provider
        models = models_by_source.setdefault(source_key, [])
        if backend.model and backend.model not in models:
            models.append(backend.model)
    if not models_by_source:
        # Stub fallback — used when no backends are configured.
        models_by_source["agent"] = []
    run_keys: dict[str, str] = {}
    for source_key, models in models_by_source.items():
        display = "Stub Agent" if source_key == "agent" else source_key.title()
        if models:
            display += f" ({', '.join(models)})"
        configured.append((source_key, display))
        run_keys[source_key] = llm_run_key(source_key)

    # 2. CodeRabbit (when enabled).
    if operator_config.coderabbit.enabled:
        configured.append(("coderabbit", "CodeRabbit"))

    # 2b. Agent CLI reviewers (claude/codex/cursor-agent/...). Resolved, not the
    # raw config list: an enabled: false entry is not expected to run and gets
    # no row. These are the reviewers whose zero-finding runs leave no drafts
    # at all, so until they were listed here their recorded status in
    # pr.agent_runs — "failed", "no-checkout" — had no row to render in, and a
    # CLI reviewer skipped on an ssh failure read exactly like one that was
    # never configured.
    claimed = {key for key, _ in configured}
    for rc in resolve_agent_cli_reviewers(operator_config):
        if rc.name in claimed:
            # An LLM backend can share a provider name with a CLI reviewer
            # ("claude"); one row per source key, first claim wins.
            continue
        display = rc.name + (f" ({rc.model})" if rc.model else "")
        configured.append((rc.name, display))
        claimed.add(rc.name)

    # 3. LLM sub-checks from project config.
    if project_config:
        for check_name in project_config.llm_checks:
            pretty = check_name.replace("-", " ").title()
            configured.append((f"check:{check_name}", f"Check: {pretty}"))

    # 4. Shepherding — only relevant for the operator's own PRs.
    if pr.is_operator_pr:
        configured.append(("shepherding", "Shepherding"))

    # 5. Any sources present in the DB that weren't in the configured set
    #    (e.g. a backend removed from config after it already ran, or copypasta).
    configured_keys = {key for key, _ in configured}
    for src_key in source_drafts:
        if src_key and src_key not in configured_keys and src_key != "unknown":
            pretty = src_key.replace("check:", "Check: ").replace("-", " ").title()
            configured.append((src_key, pretty))

    # Build one summary entry per agent.
    _status_keys = ("pending", "accepted", "edited", "rejected", "posted", "recalled")

    # The recorded truth, where there is one. `bool(drafts)` cannot answer this —
    # a reviewer that ran and found nothing leaves exactly what a reviewer that
    # never ran leaves, which is the whole reason PullRequest.agent_runs exists,
    # and until now no view or template read it. So the Agents table showed
    # "not run" in italic grey for a reviewer that had run cleanly, which is the
    # operator-facing symptom ("claude_cli doesn't seem to be getting fired")
    # that started all of this.
    runs = pr.agent_runs or {}

    summary = []
    for source_key, display_name in configured:
        drafts = source_drafts.get(source_key, [])
        # Falling back to the bare key keeps a same-named CLI reviewer's record.
        run = runs.get(run_keys.get(source_key, source_key)) or runs.get(source_key)
        # Drafts prove a run even where no record does (history from before
        # the records, or a source that never wrote one).
        did_run = run is not None or bool(drafts)
        run_status = str(run.get("status", "")) if isinstance(run, dict) else ""

        status_counts: dict[str, int] = dict.fromkeys(_status_keys, 0)
        suppressed_count = 0
        findings_list: list[dict[str, object]] = []

        for d in drafts:
            if d.is_auto_suppressed:
                suppressed_count += 1
            else:
                bucket = d.status if d.status in status_counts else "pending"
                status_counts[bucket] += 1

            findings_list.append(
                {
                    "file_path": d.file_path,
                    "line_number": d.line_number,
                    "severity": d.severity,
                    "category": d.category,
                    "body_snippet": (d.edited_body or d.comment_body or "")[:_BODY_SNIPPET_MAX_LEN],
                    "is_suppressed": d.is_auto_suppressed,
                    "status": d.status,
                }
            )

        diff_source = next((d.diff_source for d in drafts if d.diff_source), "")

        summary.append(
            {
                "source": source_key,
                "display_name": display_name,
                "did_run": did_run,
                # So the table can say "ran, found nothing" and "failed" rather
                # than collapsing both into the absence of findings.
                "run_status": run_status,
                "total": len(drafts),
                "active": len(drafts) - suppressed_count,
                "suppressed": suppressed_count,
                **status_counts,
                "findings": findings_list,
                "diff_source": diff_source,
            }
        )

    return summary


def _adjacent_prs(pr: PullRequest) -> tuple[PullRequest | None, PullRequest | None]:
    """Return (prev_pr, next_pr) in the same queue, ordered by -interest_score, -github_updated_at.

    "Next" means the next PR the operator would review (lower score); "prev" is higher score.
    Both are None when there is no adjacent entry.
    """
    same_queue = PullRequest.objects.filter(state="open", queue=pr.queue).order_by(
        "-interest_score", "-github_updated_at"
    )
    ids: list[int] = list(same_queue.values_list("pk", flat=True)[:200])
    if pr.pk not in ids:
        return None, None
    idx = ids.index(pr.pk)
    prev_pr = PullRequest.objects.filter(pk=ids[idx - 1]).first() if idx > 0 else None
    next_pr = PullRequest.objects.filter(pk=ids[idx + 1]).first() if idx < len(ids) - 1 else None
    return prev_pr, next_pr


def _refresh_closed_state(pr: PullRequest) -> None:
    """Flip an "open" row to closed/merged if the forge says it already is.

    Best-effort: the poller reaps these hourly, this just stops the page lying
    in between. A forge error leaves the stored state alone.
    """
    try:
        from franktheunicorn.backends import make_client
        from franktheunicorn.config.loader import get_operator_config, get_project_config
        from franktheunicorn.config.resolver import get_forge_entry

        operator_config = get_operator_config()
        project_config = get_project_config(pr.project.full_name)
        entry = get_forge_entry(operator_config, getattr(project_config, "forge", None) or "github")
        data = make_client(entry, pace_requests=False).get_pull_request(
            pr.project.owner, pr.project.repo, pr.number
        )
    except Exception:
        logger.warning(
            "Live closed-state check failed for PR #%d; showing stored state",
            pr.number,
            exc_info=True,
        )
        return
    if data.get("state") not in ("closed", "merged"):
        return
    pr.state = "merged" if data.get("merged") or data.get("merged_at") else "closed"
    pr.save(update_fields=["state"])


def pr_detail(request: HttpRequest, pr_id: int) -> HttpResponse:
    """Detail view for a single PR showing drafts and score breakdown."""
    pr = get_object_or_404(
        PullRequest.objects.select_related("project").annotate(
            last_local_action_at=Max("actions__created_at"),
        ),
        pk=pr_id,
    )
    if pr.state == "open":
        _refresh_closed_state(pr)
    # Before the queries below: a draft filed by a path that never went through
    # a review run (or one from before rounds existed) gets its ref here.
    project_config_for_rounds = None
    try:
        from franktheunicorn.config.loader import get_project_config as _get_pc
        from franktheunicorn.review.rounds import apply_round_policy

        project_config_for_rounds = _get_pc(pr.project.full_name)
        apply_round_policy(pr, project_config_for_rounds)
    except Exception:
        logger.debug("Could not number findings for PR #%d", pr.number, exc_info=True)
    drafts = (
        ReviewDraft.objects.filter(
            pull_request=pr,
            is_auto_suppressed=False,
        )
        .exclude(resolution="fixed")
        .select_related("pull_request")
        .order_by("file_path", "line_number")
    )
    # Fixed since: what a later round's follow-up found the author addressed.
    fixed_drafts = (
        ReviewDraft.objects.filter(pull_request=pr, is_auto_suppressed=False, resolution="fixed")
        .select_related("pull_request")
        .order_by("finding_seq")
    )
    suppressed_drafts = (
        ReviewDraft.objects.filter(
            pull_request=pr,
            is_auto_suppressed=True,
        )
        .select_related("pull_request")
        .order_by("file_path", "line_number")
    )
    dep_changes = DependencyChange.objects.filter(pull_request=pr).order_by("package_name")
    test_runs = TestRun.objects.filter(pull_request=pr).order_by("-created_at")
    agent_vibes = AgentVibe.objects.filter(pull_request=pr).order_by("backend")

    # Check if agent feedback is enabled (v1.25).
    feedback_enabled = _is_agent_feedback_enabled()

    # Load config — used for personality name and agent run summary.
    from franktheunicorn.config.loader import get_operator_config, get_project_config

    operator_config = get_operator_config()
    personality_name = operator_config.personality
    project_config = get_project_config(pr.project.full_name)

    # v1.5: External context (JIRA).
    jira_context = pr.jira_cache if pr.jira_cache else None
    jira_server = (
        project_config.jira.server if project_config and project_config.jira.server else ""
    )

    # Agent run summary: which agents ran, their stats, and which didn't.
    agent_run_summary = build_agent_run_summary(pr, operator_config, project_config)

    # The last Force Run Agents command, so the button's feedback doesn't end
    # at "queued": its status, error and log tail are the only place the
    # per-reviewer outcome (skipped on ssh, found nothing, failed) is visible
    # without opening the worker log.
    last_agent_command = (
        WorkerCommand.objects.filter(pull_request=pr, command="run_agents")
        .order_by("-created_at")
        .first()
    )
    # The dedup constraint keeps one in-flight run_agents per PR, so the latest
    # row is the in-flight one when there is one. Surfaced so the empty-state
    # can tell "findings are coming" from "no findings yet" — a wiped-then-
    # deduped PR (regenerate pressed while a bulk run was already pending) reads
    # as the latter otherwise.
    run_in_flight = bool(last_agent_command and last_agent_command.status in in_flight_statuses())

    prev_pr, next_pr = _adjacent_prs(pr)

    # Merge readiness: the verdict and, when it is "not ready", exactly why —
    # the detail page is where "why isn't this in the almost-ready tab" gets
    # answered. Only for an open PR of a project that has the feature on: on a
    # closed or merged PR, or with merge_readiness.enabled: false (whose
    # verdicts the poll clears), the panel was a "Not ready" with an LGTM, a
    # Merge and a "Not ready..." button that none of them could act on.
    candidate = (
        _merge_candidate_context(pr, project_config, operator_config.github_username)
        if pr.state == "open" and _merge_readiness_enabled(project_config)
        else None
    )
    # The zombie panel: present for any PR the scan put in the queue (or that
    # the operator asked to assess), whatever tab the PR is on now.
    zombie = ZombieAssessment.objects.filter(pull_request=pr).first()
    # The CI-failure panel: whenever there is an assessment, and — so the
    # Classify button is on offer — whenever CI is red and there is not one yet.
    ci_failure_row = CIFailureAssessment.objects.filter(pull_request=pr).first()
    ci_failure_panel = (
        _ci_failure_context(pr, ci_failure_row, operator_config.github_username or "")
        if ci_failure_row is not None or (pr.state == "open" and pr.ci_status == "fail")
        else None
    )
    # The fork-setup panel: whenever there is a diagnosis (the CI-failure panel
    # already offers "Classify" for any red PR; a setup check is red too).
    fork_setup_row = ForkSetupAssessment.objects.filter(pull_request=pr).first()
    fork_setup_panel = (
        _fork_setup_context(pr, fork_setup_row, operator_config.github_username or "")
        if fork_setup_row is not None
        or (pr.state == "open" and pr.ci_status == "fail" and _has_setup_check(pr))
        else None
    )

    return render(
        request,
        "dashboard/pr_detail.html",
        {
            **_zombie_panel_context(pr, zombie),
            "pr": pr,
            "ci_failure_panel": ci_failure_panel,
            "fork_setup_panel": fork_setup_panel,
            "candidate": candidate,
            "merge_intent_reviewer": _merge_intent_reviewer(pr, project_config),
            "drafts": drafts,
            "fixed_drafts": fixed_drafts,
            "review_round": _round_summary(pr, project_config),
            "suppressed_drafts": suppressed_drafts,
            "agent_vibes": agent_vibes,
            "dep_changes": dep_changes,
            "test_runs": test_runs,
            "feedback_enabled": feedback_enabled,
            "personality_name": personality_name,
            "jira_context": jira_context,
            "jira_server": jira_server,
            "agent_run_summary": agent_run_summary,
            # Folded into one row by the template: a name each, no empty columns.
            "agent_not_run": [a for a in agent_run_summary if not a["did_run"]],
            "last_agent_command": last_agent_command,
            "run_in_flight": run_in_flight,
            "prev_pr": prev_pr,
            "next_pr": next_pr,
        },
    )


# --- Zombie Queue (closed-PR follow-up) ---


def _zombie_panel_context(pr: PullRequest, zombie: ZombieAssessment | None) -> dict[str, object]:
    """Context for ``_zombie_panel.html``: the assessment plus the last re-assess
    command, whose status and error are the only feedback the button has."""
    last = (
        WorkerCommand.objects.filter(pull_request=pr, command="assess_zombie_pr")
        .order_by("-created_at")
        .first()
    )
    return {"zombie": zombie, "zombie_last_command": last, "zombie_pr": pr}


def _render_zombie_panel(request: HttpRequest, pr: PullRequest, *, note: str = "") -> HttpResponse:
    zombie = ZombieAssessment.objects.filter(pull_request=pr).first()
    return render(
        request,
        "dashboard/_zombie_panel.html",
        {**_zombie_panel_context(pr, zombie), "zombie_note": note},
    )


@require_POST
def zombie_scan(request: HttpRequest) -> HttpResponse:
    """The "Hunt for zombies" button: queue the closed-PR follow-up sweep.

    Worker work at bulk priority — pages of GitHub listing, a JIRA fetch per
    candidate and an LLM call per assessment — so the flash says what to
    expect and where to look, and a second press while one is queued says so
    rather than queueing another.
    """
    from franktheunicorn.config.loader import get_operator_config
    from franktheunicorn.review.zombie import resolve_backend, zombie_projects
    from franktheunicorn.security.queue import queue_zombie_scan

    if not zombie_projects():
        messages.error(
            request,
            "No enabled project has jira.enabled and jira.server set in its project YAML, "
            "so there is no ticket to check a closed PR against. The scan needs JIRA to "
            "tell an open ticket from a closed one.",
        )
        return redirect(f"{reverse('dashboard:index')}?queue={ZOMBIE_QUEUE}")

    if queue_zombie_scan():
        operator_config = get_operator_config()
        cfg = operator_config.zombie_queue
        messages.success(
            request,
            f"Queued the zombie hunt: frank will walk up to {cfg.max_prs_per_run} closed PRs "
            f"per project (newest first, resuming where the last hunt stopped), keep the "
            f"unmerged ones whose JIRA is still open, and ask the model about up to "
            f"{cfg.max_assessments_per_run} of them. Bulk priority, so it waits behind "
            "nothing but other bulk work. Reload this tab in a few minutes.",
        )
        if resolve_backend(operator_config) is None:
            messages.warning(
                request,
                "No LLM backend is configured (zombie_queue.llm_backend / llm_backends in "
                "operator.yaml), so zombies will be found but not assessed.",
            )
    else:
        messages.info(request, "A zombie hunt is already queued or running.")
    return redirect(f"{reverse('dashboard:index')}?queue={ZOMBIE_QUEUE}")


@require_POST
def zombie_dismiss(request: HttpRequest, pr_id: int) -> HttpResponse:
    """Hide a zombie from the queue (or bring it back). The row stays, so a
    re-scan does not resurrect it; the assessment stays, so the reasoning does."""
    pr = get_object_or_404(PullRequest.objects.select_related("project"), pk=pr_id)
    zombie = get_object_or_404(ZombieAssessment, pull_request=pr)
    restore = request.POST.get("restore") == "1"
    zombie.disposition = "pending" if restore else "dismissed"
    zombie.save(update_fields=["disposition", "updated_at"])
    OperatorAction.objects.create(
        action_type="zombie_restore" if restore else "zombie_dismiss",
        pull_request=pr,
        notes=f"{zombie.jira_ticket_id} verdict={zombie.verdict}",
    )
    return _render_zombie_panel(request, pr)


@require_POST
def zombie_reassess(request: HttpRequest, pr_id: int) -> HttpResponse:
    """Queue a fresh assessment of one PR for the worker (htmx)."""
    pr = get_object_or_404(PullRequest.objects.select_related("project"), pk=pr_id)
    from franktheunicorn.config.loader import get_project_config
    from franktheunicorn.review.zombie import zombie_gate_reason
    from franktheunicorn.security.queue import queue_zombie_assessment

    reason = zombie_gate_reason(get_project_config(pr.project.full_name), pr.project.full_name)
    if reason:
        return _render_zombie_panel(request, pr, note=f"Cannot assess: {reason}")
    if queue_zombie_assessment(pr):
        note = "Assessment queued at the front of the worker queue; reload in a minute."
    else:
        note = "An assessment for this PR is already queued or running."
    return _render_zombie_panel(request, pr, note=note)


# --- CI Failures queue (classify a red CI run, draft the fix for the author) ---


def _ci_failure_context(
    pr: PullRequest,
    row: CIFailureAssessment | None,
    operator_username: str,
    *,
    in_flight: bool | None = None,
    note: str = "",
    error: bool = False,
    post_blocked: bool = False,
    body: str | None = None,
) -> dict[str, object]:
    """Everything ``_ci_failure_panel.html`` renders for one PR.

    ``row`` is None for a PR whose CI is red and that nobody has classified
    yet: the panel is then just the offer to. ``in_flight`` is passed by the
    list view (one query for the page) and looked up here otherwise, along
    with the last failed command. ``body`` is what the operator had in the box
    when a post was refused, so the re-rendered panel does not throw their
    edit away.
    """
    from franktheunicorn.review.ci_failure import (
        base_state,
        compose_rebase_request,
        compose_update_comment,
        findings_from,
        rebase_commands,
        update_branch_helps,
    )

    per_pr_lookups = in_flight is None
    if in_flight is None:
        in_flight = WorkerCommand.objects.filter(
            pull_request=pr, command="classify_pr_ci", status__in=in_flight_statuses()
        ).exists()
    last_failed = None
    if per_pr_lookups and not in_flight and (row is None or not row.is_classified):
        # The button's only feedback when the worker command itself blew up.
        last = (
            WorkerCommand.objects.filter(pull_request=pr, command="classify_pr_ci")
            .order_by("-created_at")
            .first()
        )
        last_failed = last if last is not None and last.status == "failed" else None
    op = operator_username.lower()
    findings = findings_from(row.failures) if row is not None else []
    update_helps = row is not None and row.is_classified and update_branch_helps(findings)
    # A run that failed because the base branch was broken: whether the base
    # has been fixed since (read live off the branch-CI incidents), the
    # "please rebase" comment, and the commands to do it by hand. Only while
    # nothing else on the row is the author's, or the rebase is not the answer.
    base = base_state(findings, pr.base_branch) if update_helps else None
    return {
        "base": base,
        "rebase_body": (
            compose_rebase_request(
                findings,
                author=pr.author,
                head_sha=row.head_sha,
                base_branch=pr.base_branch,
                state=base,
            )
            if base is not None and row is not None
            else ""
        ),
        "rebase_commands": rebase_commands(pr) if base is not None else [],
        "row": row,
        "findings": findings,
        # Merging the base in answers every finding: offer to do it for the
        # author, with a comment saying so (ci_failure_update_branch).
        "update_helps": update_helps,
        "update_body": (
            compose_update_comment(
                findings,
                author=pr.author,
                head_sha=row.head_sha,
                base_branch=pr.base_branch,
            )
            if update_helps and row is not None
            else ""
        ),
        "in_flight": in_flight,
        "last_failed": last_failed,
        "is_own": pr.is_operator_pr or (bool(op) and pr.author.lower() == op),
        "is_current": row is not None and bool(row.head_sha) and row.head_sha == pr.head_sha,
        "reason_choices": CIFailureAssessment.DISMISS_REASON_CHOICES,
        "note": note,
        "error": error,
        "post_blocked": post_blocked,
        "body": body if body is not None else (row.body if row is not None else ""),
        # Keep the editor open when the response is about the draft in it.
        "draft_open": body is not None,
    }


def _ci_failure_response(
    request: HttpRequest,
    pr: PullRequest,
    *,
    note: str = "",
    error: bool = False,
    post_blocked: bool = False,
    body: str | None = None,
) -> HttpResponse:
    """Re-render the CI-failure panel after an action (htmx outerHTML swap)."""
    row = CIFailureAssessment.objects.filter(pull_request=pr).first()
    return render(
        request,
        "dashboard/_ci_failure_panel.html",
        {
            "pr": pr,
            "cif": _ci_failure_context(
                pr,
                row,
                _operator_username(),
                note=note,
                error=error,
                post_blocked=post_blocked,
                body=body,
            ),
        },
    )


def _ci_failure_back(request: HttpRequest) -> str:
    """Where a CI-failure toolbar button returns to: the tab it was pressed on.

    The form names its tab in ``queue``; anything that is not one of the two
    CI-failure tabs goes to the real-failures one.
    """
    queue = request.POST.get("queue", "")
    if queue not in CI_FAILURE_LANES:
        queue = CI_FAILURES_QUEUE
    return f"{reverse('dashboard:index')}?queue={queue}"


def _ci_failure_tab_context() -> dict[str, object]:
    """What the CI Failures tab says above its rows: which projects classify on
    their own, what is in flight, and whether a model is there for the failures
    no rule explains."""
    from franktheunicorn.config.loader import get_operator_config
    from franktheunicorn.review.ci_failure import tab_state

    try:
        state = tab_state(_project_configs_by_name().values(), get_operator_config())
    except Exception:
        logger.debug("Could not build the CI Failures tab header", exc_info=True)
        return {}
    try:
        branch_incidents = _branch_ci_banner()
    except Exception:
        logger.debug("Could not read the branch-CI incidents", exc_info=True)
        branch_incidents = []
    return {
        "auto_projects": state.auto_projects,
        "in_flight": state.in_flight,
        "backend_configured": state.backend_configured,
        "branch_incidents": branch_incidents,
    }


@require_POST
def ci_failure_scan(request: HttpRequest) -> HttpResponse:
    """The "Find failing PRs" button: list the red PRs and queue their classification.

    Database work in-request (a query and a handful of inserts per project);
    the reading and the model call are worker commands at bulk priority. Runs
    for every configured project whatever ``ci_failure.enabled`` says — that
    flag is for the pass nobody asked for, and this one somebody just did.
    """
    from franktheunicorn.review.ci_failure import run_pass

    back = _ci_failure_back(request)
    results = run_pass(_project_configs_by_name().values(), only_enabled=False)
    failing = sum(r.failing for r in results)
    queued = sum(r.queued for r in results)
    waiting = sum(r.waiting for r in results)
    if not failing:
        messages.info(
            request,
            "No open PR has failing CI on its current head, as far as the last poll saw. "
            "(The poller reads check runs for projects with merge_readiness.enabled or "
            "ci_failure.enabled; the automatic pass also leaves out drafts, committers' PRs "
            "and PRs idle longer than ci_failure.active_within_days.)",
        )
        return redirect(back)
    detail = "; ".join(r.summary() for r in results if r.failing)
    if queued:
        messages.success(
            request,
            f"Queued {queued} CI-failure classification(s) for the worker (bulk priority). "
            f"Reload this tab in a few minutes. {detail}."
            + (
                f" {waiting} more wait for the next press or cycle "
                "(ci_failure.max_per_run per project)."
                if waiting
                else ""
            ),
        )
    else:
        messages.info(request, f"Nothing new to classify. {detail}.")
    return redirect(back)


@require_POST
def ci_failure_classify(request: HttpRequest, pr_id: int) -> HttpResponse:
    """Queue (or re-queue) the classification of one PR's CI failure (htmx).

    A press is a fresh question, so it clears an earlier answer's disposition
    and the automatic pass's retry cap: the result should come back to the
    queue, and "frank gave up after three tries" is not the operator's limit.
    """
    pr = get_object_or_404(PullRequest.objects.select_related("project"), pk=pr_id)
    from franktheunicorn.review.ci_failure import failing_check_names
    from franktheunicorn.security.queue import (
        PRIORITY_INTERACTIVE,
        queue_ci_failure_classification,
    )

    row, created = CIFailureAssessment.objects.get_or_create(
        pull_request=pr,
        defaults={"head_sha": pr.head_sha, "failing_checks": failing_check_names(pr)},
    )
    if not created:
        row.status = "unclassified"
        row.disposition = "pending"
        row.dismiss_reason = ""
        row.dismiss_note = ""
        row.attempts = 0
        row.last_error = ""
        row.save()
    if queue_ci_failure_classification(pr, priority=PRIORITY_INTERACTIVE):
        note = "Classification queued at the front of the worker queue; reload in a minute."
    else:
        note = "A classification for this PR is already queued or running."
    return _ci_failure_response(request, pr, note=note)


@require_POST
def ci_failure_post(request: HttpRequest, pr_id: int) -> HttpResponse:
    """Post the drafted (or edited) CI-failure comment on the PR's conversation.

    Checks the PR live first — still open, same head, CI still red — because
    the draft can be hours old and "your CI is failing" on a PR whose author
    just fixed it is worse than silence. ``force=1`` skips that check; the
    refusal offers it.
    """
    pr = get_object_or_404(PullRequest.objects.select_related("project"), pk=pr_id)
    row = CIFailureAssessment.objects.filter(pull_request=pr).first()
    username = _operator_username()
    # What was in the box. Absent (not blank) means the caller sent no editor
    # at all, and the stored draft stands; blank means the operator emptied it.
    submitted = request.POST.get("body")

    def refuse(message: str, *, post_blocked: bool = False) -> HttpResponse:
        # Hand the operator's text back with the refusal: re-rendering the
        # stored draft here would silently discard an edit they just made.
        return _ci_failure_response(
            request, pr, note=message, error=True, post_blocked=post_blocked, body=submitted
        )

    if row is None or not row.is_classified:
        return refuse("Nothing to post: this PR's CI failure has not been classified yet.")
    if pr.is_operator_pr or (username and pr.author.lower() == username.lower()):
        return refuse("This is your own PR; there is no author to tell.")
    if row.disposition == "posted":
        return refuse("Already posted for this commit.")
    if row.head_sha != pr.head_sha:
        return refuse(
            "This draft is for an older commit; re-classify to see whether CI still fails."
        )
    body = (row.body if submitted is None else submitted).strip()
    if not body:
        return refuse("Nothing to post: the comment is empty.")

    from franktheunicorn.backends.base import ReviewBody
    from franktheunicorn.backends.mentions import escape_handles, normalize_allowlist
    from franktheunicorn.review.ci_failure import post_blocker, record_posted
    from franktheunicorn.review.comment_cleanup import retract_superseded

    # The author is the one person this comment is for; anyone else named in
    # it (by the model, or quoted from a log) is backticked unless allowlisted.
    body = escape_handles(body, normalize_allowlist([pr.author, *_mention_allowlist()]))

    client = _make_posting_client(pr)
    if client is None:
        return refuse("Cannot comment: no forge client/token configured.")
    comment: object = None
    kind = "issue-comment"
    try:
        try:
            if request.POST.get("force") != "1":
                blocker = post_blocker(client, row)  # type: ignore[arg-type]
                if blocker:
                    return refuse(f"Not posted: {blocker}.", post_blocked=True)
            # The comment this one replaces is about an older commit: take it
            # down first (review/comment_cleanup.py). Best-effort; a failure
            # is logged and the new comment still goes out.
            retract_superseded(client, row)  # type: ignore[arg-type]
            try:
                comment = client.create_issue_comment(  # type: ignore[attr-defined]
                    pr.project.owner, pr.project.repo, pr.number, body
                )
            except NotImplementedError:
                kind = "review"
                comment = client.create_review(  # type: ignore[attr-defined]
                    pr.project.owner,
                    pr.project.repo,
                    pr.number,
                    ReviewBody(event="COMMENT", body=body),
                )
        finally:
            client.close()  # type: ignore[attr-defined]
    except Exception:
        logger.exception("CI-failure comment failed for PR #%d", pr.number)
        return refuse("Comment failed (see web log).")
    comment_id = comment.get("id") if isinstance(comment, dict) else None
    record_posted(row, body, comment_id if isinstance(comment_id, int) else None, kind)
    return _ci_failure_response(request, pr, note=f"Posted on {pr.project} #{pr.number}.")


@require_POST
def ci_failure_requeue_all(request: HttpRequest) -> HttpResponse:
    """The "Re-classify all" button: forget every current draft and queue them all.

    For after the rules change. Posted and dismissed rows are kept as they
    are; everything still waiting on the operator is read again. Database work
    in-request; the reading is the worker's, at bulk priority, with no
    ``max_per_run`` budget.
    """
    from franktheunicorn.review.ci_failure import requeue_all

    back = _ci_failure_back(request)
    results = requeue_all(_project_configs_by_name().values())
    queued = sum(r.queued for r in results)
    reset = sum(r.reset for r in results)
    if not results or not (queued or reset):
        messages.info(request, "No failing PR to re-classify.")
    else:
        messages.success(
            request,
            f"Reset {reset} classification(s) and queued {queued} for the worker (bulk "
            "priority). Reload this tab in a few minutes.",
        )
    return redirect(back)


@require_POST
def ci_failure_freshness(request: HttpRequest, pr_id: int) -> HttpResponse:
    """Has the author pushed since the failed run? Read live when a row is opened.

    The tab shows what the last poll stored, and a push does not reach it until
    the next one; posting re-reads anyway, but the operator should know before
    they start editing a draft about a commit that is gone. A small fragment,
    not the panel, so it can load lazily without re-rendering what they are
    typing into.
    """
    pr = get_object_or_404(PullRequest.objects.select_related("project"), pk=pr_id)
    row = get_object_or_404(CIFailureAssessment, pull_request=pr)
    from franktheunicorn.review.ci_failure import Freshness, check_pushed_since

    client = _make_posting_client(pr)
    if client is None:
        fresh = Freshness(False, "", "", "Could not check for new pushes: no forge client.")
    else:
        try:
            fresh = check_pushed_since(client, row)  # type: ignore[arg-type]
        finally:
            client.close()  # type: ignore[attr-defined]
    return render(request, "dashboard/_ci_failure_freshness.html", {"fresh": fresh})


@require_POST
def ci_failure_update_branch(request: HttpRequest, pr_id: int) -> HttpResponse:
    """Merge the base branch into the PR for its author, then comment saying so.

    For a red run that is not the PR's fault (a flake, a failure already on
    the base branch): a fresh merge of the base picks up any fix there and
    starts a new run, so the author has nothing to do. The same live checks as
    Post (open, same head, still red) plus "Allow edits by maintainers" on a
    fork; GitHub's ``expected_head_sha`` refuses the merge if the author pushed
    after that read. The comment goes out only once the forge accepted the
    update.
    """
    pr = get_object_or_404(PullRequest.objects.select_related("project"), pk=pr_id)
    row = CIFailureAssessment.objects.filter(pull_request=pr).first()
    username = _operator_username()

    def refuse(message: str) -> HttpResponse:
        return _ci_failure_response(request, pr, note=message, error=True)

    if row is None or not row.is_classified:
        return refuse("Nothing to do: this PR's CI failure has not been classified yet.")
    if pr.is_operator_pr or (username and pr.author.lower() == username.lower()):
        return refuse("This is your own PR; update it from your checkout.")
    if row.disposition != "pending":
        return refuse("Already handled for this commit.")
    if row.head_sha != pr.head_sha:
        return refuse("This is for an older commit; re-classify first.")

    from franktheunicorn.backends.mentions import escape_handles, normalize_allowlist
    from franktheunicorn.review.ci_failure import (
        compose_update_comment,
        findings_from,
        record_branch_updated,
        update_branch_blocker,
        update_branch_helps,
    )

    findings = findings_from(row.failures)
    if not update_branch_helps(findings):
        return refuse(
            "Merging the base branch would not fix what failed here; post the comment instead."
        )
    submitted = request.POST.get("body")
    body = (
        submitted
        if submitted is not None
        else compose_update_comment(
            findings, author=pr.author, head_sha=row.head_sha, base_branch=pr.base_branch
        )
    ).strip()
    if not body:
        return refuse("Nothing to post: the comment is empty.")
    body = escape_handles(body, normalize_allowlist([pr.author, *_mention_allowlist()]))

    client = _make_posting_client(pr)
    if client is None:
        return refuse("Cannot update: no forge client/token configured.")
    owner, repo = pr.project.owner, pr.project.repo
    comment: object = None
    try:
        try:
            blocker = update_branch_blocker(client, row)  # type: ignore[arg-type]
            if blocker:
                return refuse(f"Not updated: {blocker}.")
            try:
                client.update_pull_request_branch(  # type: ignore[attr-defined]
                    owner, repo, pr.number, row.head_sha
                )
            except NotImplementedError:
                return refuse("This forge cannot update a PR's branch from here.")
            except Exception as exc:
                logger.warning("Update branch refused for PR #%d: %s", pr.number, exc)
                return refuse(f"The forge refused to update the branch ({exc}). Nothing posted.")
            try:
                comment = client.create_issue_comment(  # type: ignore[attr-defined]
                    owner, repo, pr.number, body
                )
            except Exception:
                logger.exception("Update-branch comment failed for PR #%d", pr.number)
                return refuse(
                    "The branch was updated, but the comment failed (see web log). "
                    "Post it from the draft below."
                )
        finally:
            client.close()  # type: ignore[attr-defined]
    except Exception:
        logger.exception("Update branch failed for PR #%d", pr.number)
        return refuse("Update failed (see web log).")
    comment_id = comment.get("id") if isinstance(comment, dict) else None
    record_branch_updated(row, body, comment_id if isinstance(comment_id, int) else None)
    return _ci_failure_response(
        request,
        pr,
        note=f"Merged {pr.base_branch or 'the base branch'} into {pr.project} #{pr.number} "
        "and commented; CI re-runs on the new commit.",
    )


@require_POST
def ci_failure_dismiss(request: HttpRequest, pr_id: int) -> HttpResponse:
    """ "Don't post this" (with why), or take that back.

    The reason is the learning input: "it's a flake" and "it's real" are
    recorded against the failed jobs, so the next red run of the same job is
    read with that in hand.
    """
    pr = get_object_or_404(PullRequest.objects.select_related("project"), pk=pr_id)
    row = get_object_or_404(CIFailureAssessment, pull_request=pr)
    from franktheunicorn.review.ci_failure import record_dismissal, restore

    if request.POST.get("restore") == "1":
        restore(row)
        return _ci_failure_response(request, pr, note="Back in the CI Failures queue.")
    reason = request.POST.get("reason", "").strip() or "other"
    if reason not in {code for code, _ in CIFailureAssessment.DISMISS_REASON_CHOICES}:
        return _ci_failure_response(request, pr, note="Unknown reason.", error=True)
    record_dismissal(row, reason, request.POST.get("note", "").strip())
    note = "Dismissed for this commit; it comes back if the author pushes and CI fails again."
    if reason in ("flake", "real"):
        note += " Noted against the failed job(s) for next time."
    return _ci_failure_response(request, pr, note=note)


# --- Fork Setup queue (CI never ran: the fork needs a setting, or runs await approval) ---


def _has_setup_check(pr: PullRequest) -> bool:
    from franktheunicorn.review.fork_setup import stored_setup_checks

    return bool(stored_setup_checks(pr))


def _fork_setup_context(
    pr: PullRequest,
    row: ForkSetupAssessment | None,
    operator_username: str,
    *,
    in_flight: bool | None = None,
    note: str = "",
    error: bool = False,
    post_blocked: bool = False,
    body: str | None = None,
) -> dict[str, object]:
    """Everything ``_fork_setup_panel.html`` renders for one PR."""
    from franktheunicorn.review.fork_setup import problems_from, touched_workflows

    if in_flight is None:
        in_flight = WorkerCommand.objects.filter(
            pull_request=pr, command="diagnose_fork_setup", status__in=in_flight_statuses()
        ).exists()
    op = operator_username.lower()
    problems = problems_from(row.problems) if row is not None else []
    return {
        "row": row,
        "author_problems": [p for p in problems if p.who == "author"],
        "maintainer_problems": [p for p in problems if p.who == "maintainer"],
        "other_problems": [p for p in problems if p.who == "none"],
        "in_flight": in_flight,
        "is_own": pr.is_operator_pr or (bool(op) and pr.author.lower() == op),
        "is_current": row is not None and row.is_current,
        "touched_workflows": touched_workflows(pr),
        "off_base_runs": [
            r for r in (row.awaiting_runs if row is not None else []) if r.get("on_base") is False
        ],
        "reason_choices": ForkSetupAssessment.DISMISS_REASON_CHOICES,
        "note": note,
        "error": error,
        "post_blocked": post_blocked,
        "body": body if body is not None else (row.body if row is not None else ""),
        "draft_open": body is not None,
    }


def _fork_setup_response(
    request: HttpRequest,
    pr: PullRequest,
    *,
    note: str = "",
    error: bool = False,
    post_blocked: bool = False,
    body: str | None = None,
) -> HttpResponse:
    """Re-render the fork-setup panel after an action (htmx outerHTML swap)."""
    row = ForkSetupAssessment.objects.filter(pull_request=pr).first()
    return render(
        request,
        "dashboard/_fork_setup_panel.html",
        {
            "pr": pr,
            "fs": _fork_setup_context(
                pr,
                row,
                _operator_username(),
                note=note,
                error=error,
                post_blocked=post_blocked,
                body=body,
            ),
        },
    )


def _fork_setup_tab_context() -> dict[str, object]:
    from franktheunicorn.review.fork_setup import tab_state

    try:
        state = tab_state(_project_configs_by_name().values())
    except Exception:
        logger.debug("Could not build the Fork Setup tab header", exc_info=True)
        return {}
    return {
        "auto_projects": state.auto_projects,
        "in_flight": state.in_flight,
        "last_scan": state.last_scan,
    }


@require_POST
def fork_setup_scan(request: HttpRequest) -> HttpResponse:
    """The "Find PRs that need setup" button: queue the sweep for every project."""
    from franktheunicorn.security.queue import PRIORITY_INTERACTIVE, queue_fork_setup_scan

    back = f"{reverse('dashboard:index')}?queue={FORK_SETUP_QUEUE}"
    # Interactive: a sweep is a listing per project and a few reads per new
    # candidate — seconds, not the hours a security sweep takes.
    if queue_fork_setup_scan(priority=PRIORITY_INTERACTIVE, every_project=True):
        messages.success(
            request,
            "Queued the fork-setup sweep: frank lists the runs awaiting approval and reads "
            "the fork of every PR with a setup check. Reload this tab in a minute.",
        )
    else:
        messages.info(request, "A fork-setup sweep is already queued or running.")
    return redirect(back)


@require_POST
def fork_setup_check(request: HttpRequest, pr_id: int) -> HttpResponse:
    """Queue (or re-queue) the diagnosis of one PR (htmx). A press is a fresh question."""
    pr = get_object_or_404(PullRequest.objects.select_related("project"), pk=pr_id)
    from franktheunicorn.security.queue import queue_fork_setup_diagnosis

    row, created = ForkSetupAssessment.objects.get_or_create(
        pull_request=pr, defaults={"head_sha": pr.head_sha}
    )
    if not created:
        row.status = "unchecked"
        row.disposition = "pending"
        row.dismiss_reason = ""
        row.dismiss_note = ""
        row.attempts = 0
        row.last_error = ""
        row.save()
    if queue_fork_setup_diagnosis(pr):
        note = "Check queued at the front of the worker queue; reload in a minute."
    else:
        note = "A check for this PR is already queued or running."
    return _fork_setup_response(request, pr, note=note)


@require_POST
def fork_setup_post(request: HttpRequest, pr_id: int) -> HttpResponse:
    """Post the drafted (or edited) fork-setup comment, after a live re-read.

    Still open, same head, and the setup check still there — an author who
    fixed their fork has pushed, and "please enable Actions" on a PR that is
    already building reads as not having looked. ``force=1`` skips the read.
    """
    pr = get_object_or_404(PullRequest.objects.select_related("project"), pk=pr_id)
    row = ForkSetupAssessment.objects.filter(pull_request=pr).first()
    username = _operator_username()
    submitted = request.POST.get("body")

    def refuse(message: str, *, post_blocked: bool = False) -> HttpResponse:
        return _fork_setup_response(
            request, pr, note=message, error=True, post_blocked=post_blocked, body=submitted
        )

    if row is None or not row.is_diagnosed or not row.needs_author:
        return refuse("Nothing to post: there is no fork-setup problem for the author.")
    if pr.is_operator_pr or (username and pr.author.lower() == username.lower()):
        return refuse("This is your own PR; there is no author to tell.")
    if row.disposition == "posted":
        return refuse("Already posted for this commit.")
    if row.head_sha != pr.head_sha:
        return refuse("This draft is for an older commit; re-check it.")
    body = (row.body if submitted is None else submitted).strip()
    if not body:
        return refuse("Nothing to post: the comment is empty.")

    from franktheunicorn.backends.base import ReviewBody
    from franktheunicorn.backends.mentions import escape_handles, normalize_allowlist
    from franktheunicorn.review.comment_cleanup import retract_superseded
    from franktheunicorn.review.fork_setup import post_blocker, record_posted

    body = escape_handles(body, normalize_allowlist([pr.author, *_mention_allowlist()]))
    client = _make_posting_client(pr)
    if client is None:
        return refuse("Cannot comment: no forge client/token configured.")
    comment: object = None
    kind = "issue-comment"
    try:
        try:
            if request.POST.get("force") != "1":
                blocker = post_blocker(client, row)  # type: ignore[arg-type]
                if blocker:
                    # "Post anyway" only where it could: a build that has since
                    # been linked leaves nothing for the comment to be about.
                    return refuse(f"Not posted: {blocker}.", post_blocked=row.needs_author)
            # The comment this one replaces is about an older commit: take it
            # down first (review/comment_cleanup.py). Best-effort; a failure
            # is logged and the new comment still goes out.
            retract_superseded(client, row)  # type: ignore[arg-type]
            try:
                comment = client.create_issue_comment(  # type: ignore[attr-defined]
                    pr.project.owner, pr.project.repo, pr.number, body
                )
            except NotImplementedError:
                kind = "review"
                comment = client.create_review(  # type: ignore[attr-defined]
                    pr.project.owner,
                    pr.project.repo,
                    pr.number,
                    ReviewBody(event="COMMENT", body=body),
                )
        finally:
            client.close()  # type: ignore[attr-defined]
    except Exception:
        logger.exception("Fork-setup comment failed for PR #%d", pr.number)
        return refuse("Comment failed (see web log).")
    comment_id = comment.get("id") if isinstance(comment, dict) else None
    record_posted(row, body, comment_id if isinstance(comment_id, int) else None, kind)
    return _fork_setup_response(request, pr, note=f"Posted on {pr.project} #{pr.number}.")


@require_POST
def fork_setup_approve(request: HttpRequest, pr_id: int) -> HttpResponse:
    """Approve the upstream workflow runs waiting on this PR's head (a forge write).

    Lists them live first and approves only what is still waiting for this
    exact commit: a push since the check, or another maintainer's approval,
    means nothing (or less) goes out.
    """
    pr = get_object_or_404(PullRequest.objects.select_related("project"), pk=pr_id)
    row = get_object_or_404(ForkSetupAssessment, pull_request=pr)
    if row.head_sha != pr.head_sha:
        return _fork_setup_response(
            request, pr, note="These runs are for an older commit; re-check it.", error=True
        )
    from franktheunicorn.review.fork_setup import approve

    client = _make_posting_client(pr)
    if client is None:
        return _fork_setup_response(
            request, pr, note="Cannot approve: no forge client/token configured.", error=True
        )
    try:
        result = approve(client, row)  # type: ignore[arg-type]
    except NotImplementedError:
        return _fork_setup_response(
            request, pr, note="This forge has no workflow-run approval.", error=True
        )
    except Exception:
        logger.exception("Approving workflow runs failed for PR #%d", pr.number)
        return _fork_setup_response(request, pr, note="Approval failed (see web log).", error=True)
    finally:
        client.close()  # type: ignore[attr-defined]
    return _fork_setup_response(
        request, pr, note=result.message(), error=bool(result.blocker or result.failed)
    )


@require_POST
def fork_setup_dismiss(request: HttpRequest, pr_id: int) -> HttpResponse:
    """ "Don't post this" (with why), or take that back."""
    pr = get_object_or_404(PullRequest.objects.select_related("project"), pk=pr_id)
    row = get_object_or_404(ForkSetupAssessment, pull_request=pr)
    from franktheunicorn.review.fork_setup import record_dismissal, restore

    if request.POST.get("restore") == "1":
        restore(row)
        return _fork_setup_response(request, pr, note="Back in the Fork Setup queue.")
    reason = request.POST.get("reason", "").strip() or "other"
    if reason not in {code for code, _ in ForkSetupAssessment.DISMISS_REASON_CHOICES}:
        return _fork_setup_response(request, pr, note="Unknown reason.", error=True)
    record_dismissal(row, reason, request.POST.get("note", "").strip())
    return _fork_setup_response(
        request,
        pr,
        note="Dismissed for this commit; it comes back if a new commit still needs setup.",
    )


def _round_summary(pr: PullRequest, project_config: object) -> object:
    """Where the PR's review loop stands; None when there is nothing to say."""
    try:
        from franktheunicorn.review.rounds import round_summary

        return round_summary(pr, project_config)  # type: ignore[arg-type]
    except Exception:
        logger.debug("Round summary failed for PR #%d", pr.number, exc_info=True)
        return None


# --- Finding actions (htmx) ---


def _action_type_for_draft(draft: ReviewDraft, action: str) -> str:
    """Return the appropriate action type based on draft source."""
    if "shepherding" in (draft.sources or []):
        return f"{action}_shepherd"
    return f"{action}_draft"


@require_POST
def approve_draft(request: HttpRequest, draft_id: int) -> HttpResponse:
    """Approve a draft finding."""
    draft = get_object_or_404(ReviewDraft, pk=draft_id)
    draft.status = "accepted"
    draft.is_auto_suppressed = False
    draft.save(update_fields=["status", "is_auto_suppressed", "updated_at"])

    OperatorAction.objects.create(
        action_type=_action_type_for_draft(draft, "accept"),
        review_draft=draft,
        pull_request=draft.pull_request,
    )
    return render(request, "dashboard/_draft_item.html", {"draft": draft})


@require_POST
def reject_draft(request: HttpRequest, draft_id: int) -> HttpResponse:
    """Reject a draft finding with optional reason."""
    draft = get_object_or_404(ReviewDraft, pk=draft_id)
    reason = request.POST.get("reason", "")
    draft.status = "rejected"
    draft.rejection_reason = reason
    draft.save(update_fields=["status", "rejection_reason", "updated_at"])

    OperatorAction.objects.create(
        action_type=_action_type_for_draft(draft, "reject"),
        review_draft=draft,
        pull_request=draft.pull_request,
        notes=reason,
    )

    # Auto-suggest anti-pattern from rejected draft.
    if reason:
        from franktheunicorn.review.antipattern import record_anti_pattern

        record_anti_pattern(
            pattern_text=reason,
            description=f"Auto-suggested from rejected draft #{draft.pk}",
            project=draft.pull_request.project,
        )

    return render(request, "dashboard/_draft_item.html", {"draft": draft})


@require_POST
def reopen_draft(request: HttpRequest, draft_id: int) -> HttpResponse:
    """The follow-up read called this finding fixed or declined; the operator disagrees.

    Reopening is sticky: no later round's follow-up rules on it again.
    """
    from franktheunicorn.review.rounds import reopen

    draft = get_object_or_404(ReviewDraft.objects.select_related("pull_request"), pk=draft_id)
    if draft.resolution:
        was = f"{draft.resolution} in round {draft.resolved_round}: {draft.resolution_note}"
        reopen(draft)
        OperatorAction.objects.create(
            action_type="reopen_finding",
            review_draft=draft,
            pull_request=draft.pull_request,
            notes=was[:1000],
        )
    return render(request, "dashboard/_draft_item.html", {"draft": draft})


@require_POST
def edit_draft(request: HttpRequest, draft_id: int) -> HttpResponse:
    """Edit a draft finding's body."""
    draft = get_object_or_404(ReviewDraft, pk=draft_id)
    new_body = request.POST.get("edited_body", "")
    if new_body and new_body != draft.comment_body:
        draft.status = "edited"
        draft.edited_body = new_body
        draft.save(update_fields=["status", "edited_body", "updated_at"])

        OperatorAction.objects.create(
            action_type=_action_type_for_draft(draft, "edit"),
            review_draft=draft,
            pull_request=draft.pull_request,
        )
    return render(request, "dashboard/_draft_item.html", {"draft": draft})


def _make_posting_client(pr: PullRequest) -> object | None:
    """Build a forge client for the PR's project (GitHub, Gitea, GitLab).

    Mirrors ``poller.ingest_single_pr``'s resolution: the project's YAML
    ``forge`` picks the registry entry. Hardcoding GitHub here posted
    reviews for Gitea/GitLab projects to api.github.com — at best a 404, at
    worst a same-named public GitHub repo. Falls back to a plain GitHub
    client when config resolution fails (e.g. tests with no YAML on disk).
    """
    try:
        from franktheunicorn.backends import make_client
        from franktheunicorn.config.loader import get_operator_config, get_project_config
        from franktheunicorn.config.resolver import get_forge_entry

        operator_config = get_operator_config()
        project_config = get_project_config(pr.project.full_name)
        forge_name = getattr(project_config, "forge", None) or "github"
        entry = get_forge_entry(operator_config, forge_name)
        # A view: track quota, but never block the operator's click on it.
        # for_posting=True so the write uses the forge's posting credential
        # (its post_token if configured, else its polling token).
        return make_client(entry, pace_requests=False, for_posting=True)
    except Exception:
        logger.debug(
            "Forge resolution failed for %s; falling back to GitHub client.",
            pr.project.full_name,
            exc_info=True,
        )
        from django.conf import settings

        from franktheunicorn.backends.github import GitHubClient

        # Posting token if one is configured, else the polling token — same
        # fallback order as ForgeRegistryEntry.posting_token.
        token = getattr(settings, "FRANK_GITHUB_POST_TOKEN", "") or getattr(
            settings, "FRANK_GITHUB_TOKEN", ""
        )
        if not token:
            return None
        return GitHubClient(token=token)


@require_POST
def recall_draft(request: HttpRequest, draft_id: int) -> HttpResponse:
    """Recall (delete) a posted comment from the forge within the recall window."""
    draft = get_object_or_404(
        ReviewDraft.objects.select_related("pull_request__project"), pk=draft_id
    )

    def _item_with_error(message: str) -> HttpResponse:
        # Re-render the full draft item — returning a bare error div would
        # replace (and erase) the finding via the outerHTML swap.
        return render(
            request,
            "dashboard/_draft_item.html",
            {"draft": draft, "recall_error": message},
        )

    if draft.status != "posted" or not draft.forge_comment_id:
        return _item_with_error("Cannot recall: not posted.")
    try:
        from franktheunicorn.backends.poster import GitHubPoster

        client = _make_posting_client(draft.pull_request)
        if client is None:
            return _item_with_error("Cannot recall: no forge client/token configured.")
        try:
            poster = GitHubPoster(client)  # type: ignore[arg-type]
            success = poster.recall_comment(draft)
        finally:
            client.close()  # type: ignore[attr-defined]
        if success:
            return render(request, "dashboard/_draft_item.html", {"draft": draft})
        return _item_with_error("Recall failed (outside 24h window or API error).")
    except Exception:
        logger.exception("Failed to recall draft %d", draft.pk)
        return _item_with_error("Recall failed.")


@require_POST
def post_review(request: HttpRequest, pr_id: int) -> HttpResponse:
    """Post approved and edited findings for a PR as a single forge review."""
    pr = get_object_or_404(PullRequest.objects.select_related("project"), pk=pr_id)
    # Edited drafts are included: the operator's rewrite is the strongest
    # approval signal, and the poster prefers edited_body when present.
    approved = list(
        ReviewDraft.objects.filter(pull_request=pr, status__in=["accepted", "edited"])
        # A later round found it fixed; posting it now would ask for a change
        # the author already made. Reopen puts it back.
        .exclude(resolution="fixed")
        .order_by("file_path", "line_number")
    )

    if not approved:
        return HttpResponse('<div class="post-result">No approved findings to post.</div>')

    # The moved-head guard's override, sent by the buttons the refusal renders.
    on_stale_head = request.POST.get("stale_head", "refuse")
    if on_stale_head not in ("refuse", "post", "body-only"):
        on_stale_head = "refuse"

    try:
        from franktheunicorn.backends.poster import (
            GitHubPoster,
            PostUnverifiedError,
            StaleHeadError,
        )

        client = _make_posting_client(pr)
        if client is None:
            return HttpResponse(
                '<div class="post-result error-note">'
                "Cannot post: no forge client/token configured.</div>"
            )

        try:
            poster = GitHubPoster(client, mention_allowlist=_mention_allowlist())  # type: ignore[arg-type]
            result = poster.post_review(pr, approved, on_stale_head=on_stale_head)
        except StaleHeadError as exc:
            url = reverse("dashboard:post_review", args=[pr.pk])
            return HttpResponse(
                '<div class="post-result error-note">'
                f"Not posted: PR #{pr.number} has new commits since these drafts were made "
                f"({exc.stored[:8]} \u2192 {exc.live[:8]}), so inline line numbers may no "
                "longer match the diff. Re-poll the PR to redraft, or: "
                f'<button class="action-btn" hx-post="{url}" hx-vals=\'{{"stale_head": "post"}}\' '
                'hx-target="#post-result" hx-swap="innerHTML">Post anyway</button> '
                f'<button class="action-btn" hx-post="{url}" hx-vals=\'{{"stale_head": "body-only"}}\' '
                'hx-target="#post-result" hx-swap="innerHTML">Post as review body only</button>'
                "</div>"
            )
        except PostUnverifiedError:
            return HttpResponse(
                '<div class="post-result error-note">'
                "Posting failed, and frank could not read the PR's reviews back to tell "
                "whether it landed anyway. Check the PR before posting again: a second "
                "post would put a duplicate review on it, and a review cannot be deleted."
                "</div>"
            )
        finally:
            client.close()  # type: ignore[attr-defined]

        if result is None:
            return HttpResponse(
                '<div class="post-result error-note">'
                "Failed to post review. frank checked the PR afterwards and nothing landed, "
                "so it is safe to try again.</div>"
            )
        note = f"Posted {len(approved)} findings to GitHub."
        if isinstance(result, dict) and result.get("verified_after_error"):
            note = (
                f"The forge reported an error, but the review landed; recorded "
                f"{len(approved)} findings as posted."
            )
        if isinstance(result, dict):
            escaped = result.get("mentions_escaped") or []
            if escaped:
                note += f" {len(escaped)} @-mention(s) backtick-quoted: {', '.join(escaped)}."
            folded = result.get("folded_into_body") or 0
            if folded:
                note += (
                    f" {folded} inline comment(s) folded into the review body "
                    "(their lines are not in the current diff)."
                )
        return HttpResponse(f'<div class="post-result ok-note">{escape(note)}</div>')
    except Exception:
        logger.exception("Failed to post review for PR #%d", pr.number)
        return HttpResponse('<div class="post-result error-note">Failed to post review.</div>')


def _mention_allowlist() -> list[str]:
    """Handles the operator lets stay live in a posted review; [] when unconfigured."""
    try:
        from django.conf import settings

        from franktheunicorn.config.loader import load_operator_config

        return list(load_operator_config(settings.FRANK_OPERATOR_CONFIG).mention_allowlist)
    except Exception:
        return []


def _is_agent_feedback_enabled() -> bool:
    """Check if direct agent feedback is enabled in operator config."""
    try:
        from django.conf import settings

        from franktheunicorn.config.loader import load_operator_config

        config = load_operator_config(settings.FRANK_OPERATOR_CONFIG)
        return config.agent_feedback.direct_session_enabled
    except Exception:
        return True  # default enabled per config schema


# --- Agent feedback (v1.25) ---


def compose_feedback(request: HttpRequest, pr_id: int) -> HttpResponse:
    """Return HTML fragment with pre-populated feedback form for an AI-generated PR."""
    from franktheunicorn.review.feedback_formatter import format_feedback_markdown

    pr = get_object_or_404(PullRequest.objects.select_related("project"), pk=pr_id)
    drafts = ReviewDraft.objects.filter(pull_request=pr).order_by("file_path", "line_number")
    test_runs = TestRun.objects.filter(pull_request=pr).order_by("-created_at")

    feedback_body = format_feedback_markdown(pr, drafts, test_runs, "needs-work")

    return render(
        request,
        "dashboard/_feedback_compose.html",
        {
            "pr": pr,
            "feedback_body": feedback_body,
        },
    )


@require_POST
def send_feedback(request: HttpRequest, pr_id: int) -> HttpResponse:
    """Record agent feedback for a PR."""
    pr = get_object_or_404(PullRequest, pk=pr_id)
    assessment = request.POST.get("assessment", "needs-work")
    feedback_body = request.POST.get("feedback_body", "")

    valid_assessments = {choice[0] for choice in AgentFeedback.ASSESSMENT_CHOICES}
    if assessment not in valid_assessments:
        return HttpResponse(
            '<div class="feedback-result error-note">Invalid assessment value.</div>'
        )

    if not feedback_body.strip():
        return HttpResponse(
            '<div class="feedback-result error-note">Feedback body cannot be empty.</div>'
        )

    feedback_method = "session-url" if pr.agent_session_url else "github-comment"

    AgentFeedback.objects.create(
        pull_request=pr,
        assessment=assessment,
        feedback_body=feedback_body,
        feedback_method=feedback_method,
    )

    return render(request, "dashboard/_feedback_sent.html", {"pr": pr})


# --- Anti-pattern manager ---


def anti_pattern_list(request: HttpRequest) -> HttpResponse:
    """List all anti-patterns with filtering."""
    project_filter = request.GET.get("project")
    # Ignore malformed filters (?project=abc would 500 in the pk lookup),
    # matching the index view's treatment of bad query params.
    if project_filter and not project_filter.isdigit():
        project_filter = None
    aps = AntiPattern.objects.all()
    if project_filter:
        aps = aps.filter(project__pk=project_filter)

    projects = (
        Project.objects.filter(enabled=True)
        .filter(Project.configured_q())
        .order_by("owner", "repo")
    )
    return render(
        request,
        "dashboard/anti_patterns.html",
        {
            "anti_patterns": aps,
            "projects": projects,
            "active_project": project_filter,
        },
    )


@require_POST
def anti_pattern_create(request: HttpRequest) -> HttpResponse:
    """Create a new anti-pattern."""
    pattern_text = request.POST.get("pattern_text", "").strip()
    description = request.POST.get("description", "").strip()
    project_id = request.POST.get("project_id")

    if not pattern_text:
        return HttpResponse("Pattern text is required.", status=400)

    project = None
    if project_id:
        project = Project.objects.filter(pk=project_id).first()

    ap = AntiPattern.objects.create(
        pattern_text=pattern_text,
        description=description,
        project=project,
    )
    return render(request, "dashboard/_anti_pattern_row.html", {"ap": ap})


@require_POST
def anti_pattern_delete(request: HttpRequest, ap_id: int) -> HttpResponse:
    """Delete an anti-pattern."""
    ap = get_object_or_404(AntiPattern, pk=ap_id)
    ap.delete()
    return HttpResponse("")


@require_POST
def anti_pattern_toggle(request: HttpRequest, ap_id: int) -> HttpResponse:
    """Toggle an anti-pattern's is_active state."""
    ap = get_object_or_404(AntiPattern, pk=ap_id)
    ap.is_active = not ap.is_active
    ap.save(update_fields=["is_active", "updated_at"])
    return render(request, "dashboard/_anti_pattern_row.html", {"ap": ap})


# --- Finding precision & blind audit ---


def _precision_scope(request: HttpRequest) -> tuple[Project | None, int | None, str]:
    """(project, days, querystring) from ``?project=<id>&days=<n>``; days=0 is all time."""
    data = request.POST if request.method == "POST" else request.GET
    project = None
    raw_project = data.get("project", "")
    if raw_project.isdigit():
        project = Project.objects.filter(pk=int(raw_project)).first()
    raw_days = data.get("days", "90")
    days: int | None = int(raw_days) if raw_days.isdigit() else 90
    if days == 0:
        days = None
    query = f"?days={days or 0}" + (f"&project={project.pk}" if project is not None else "")
    return project, days, query


def finding_precision(request: HttpRequest) -> HttpResponse:
    """Which reviewers and checks are worth their noise: ruled and blind precision."""
    from franktheunicorn.review.precision import LOW_PRECISION, MIN_VERDICTS, build_report

    project, days, query = _precision_scope(request)
    return render(
        request,
        "dashboard/precision.html",
        {
            "report": (report := build_report(project, days)),
            "overall": [report.total],
            "project": project,
            "days": days or 0,
            "query": query,
            "projects": Project.objects.order_by("owner", "repo"),
            "day_choices": (30, 90, 365, 0),
            "min_verdicts": MIN_VERDICTS,
            "low_precision_pct": int(LOW_PRECISION * 100),
        },
    )


def finding_audit(request: HttpRequest) -> HttpResponse:
    """Blind audit: one finding's text and code, nothing about where it came from.

    POST records the verdict and redirects to the next finding.
    """
    from franktheunicorn.core.models import FindingAudit
    from franktheunicorn.review.precision import next_to_audit, record_audit

    project, days, query = _precision_scope(request)
    if request.method == "POST":
        draft = get_object_or_404(ReviewDraft, pk=request.POST.get("draft_id") or 0)
        if not record_audit(draft, request.POST.get("verdict", ""), request.POST.get("note", "")):
            return HttpResponse("Unknown verdict.", status=400)
        return redirect(reverse("dashboard:finding_audit") + query)
    return render(
        request,
        "dashboard/finding_audit.html",
        {
            "draft": next_to_audit(project, days),
            "project": project,
            "days": days or 0,
            "query": query,
            "audited": FindingAudit.objects.count(),
        },
    )


# --- History & Stats ---


def stats(request: HttpRequest) -> HttpResponse:
    """History and stats view: review rates, costs, anti-pattern effectiveness."""
    actions = OperatorAction.objects.values("action_type").annotate(count=Count("id"))
    action_counts: dict[str, int] = {a["action_type"]: a["count"] for a in actions}

    total_cost = CostRecord.objects.aggregate(
        total=Sum("estimated_cost_usd"),
        total_tokens_in=Sum("tokens_in"),
        total_tokens_out=Sum("tokens_out"),
    )

    ap_stats = AntiPattern.objects.aggregate(
        total=Count("id"),
        active=Count("id", filter=Q(is_active=True)),
        total_triggers=Sum("times_triggered"),
    )

    total_drafts = ReviewDraft.objects.count()
    posted_drafts = ReviewDraft.objects.filter(status="posted").count()

    # Rejection predictor stats (v1.75).
    suppressed_count = ReviewDraft.objects.filter(is_auto_suppressed=True).count()
    scored_count = ReviewDraft.objects.filter(rejection_probability__isnull=False).count()

    # Almost-ready-to-merge feedback: what the operator said, and the top
    # reasons for sending a candidate back.
    merge_verdicts: dict[str, int] = {
        row["verdict"]: row["count"]
        for row in MergeReadinessFeedback.objects.values("verdict").annotate(count=Count("id"))
    }
    merge_reasons = list(
        MergeReadinessFeedback.objects.filter(verdict="not-ready")
        .exclude(reason_code="")
        .values("reason_code")
        .annotate(count=Count("id"))
        .order_by("-count")[:5]
    )
    flaky_checks_known = CICheckHistory.objects.filter(flaky_count__gt=0).count()
    projects = Project.objects.annotate(pr_count=Count("pull_requests")).order_by("owner", "repo")

    return render(
        request,
        "dashboard/stats.html",
        {
            "merge_verdicts": merge_verdicts,
            "merge_reasons": merge_reasons,
            "flaky_checks_known": flaky_checks_known,
            "projects": projects,
            "action_counts": action_counts,
            "total_cost": total_cost.get("total") or Decimal("0"),
            "total_tokens_in": total_cost.get("total_tokens_in") or 0,
            "total_tokens_out": total_cost.get("total_tokens_out") or 0,
            "ap_stats": ap_stats,
            "total_drafts": total_drafts,
            "posted_drafts": posted_drafts,
            "suppressed_count": suppressed_count,
            "scored_count": scored_count,
        },
    )


# --- Merge Queue (v2) ---


def merge_queue_view(request: HttpRequest) -> HttpResponse:
    """Show PRs eligible for merging.

    The operator's own PRs, plus every PR they (or a configured approver)
    have already approved — those are the ones the merge script is about to
    be run on, so the readiness checklist belongs next to them too.
    """
    from django.conf import settings

    from franktheunicorn.config.loader import load_project_configs
    from franktheunicorn.worker.merge_queue import evaluate_merge_eligibility

    eligible_prs = (
        PullRequest.objects.filter(state="open")
        .filter(Q(is_operator_pr=True) | ~Q(merge_intent=""))
        .select_related("project")
        .order_by("-interest_score")[:50]
    )

    # Load all project configs once and build a lookup dict.
    configs = load_project_configs(getattr(settings, "FRANK_PROJECTS_DIR", ""))
    config_by_project: dict[str, ProjectConfig] = {f"{c.owner}/{c.repo}": c for c in configs}

    pr_data: list[dict[str, object]] = []
    for pr in eligible_prs:
        # Load merge queue config for this project.
        try:
            pc = config_by_project.get(f"{pr.project.owner}/{pr.project.repo}")
            if pc and pc.merge_queue.enabled:
                eligibility = evaluate_merge_eligibility(pr, pc.merge_queue)
                merge_script = pc.merge_queue.merge_script
                merge_command = str(pr.number) if merge_script else ""
                pr_data.append(
                    {
                        "pr": pr,
                        "eligible": eligibility.eligible,
                        "ci_pass": eligibility.ci_pass,
                        "approvals_met": eligibility.approvals_met,
                        "no_conflicts": eligibility.no_conflicts,
                        "details": eligibility.details,
                        "merge_command": merge_command,
                        "merge_intent_reviewer": _merge_intent_reviewer(pr, pc),
                    }
                )
        except Exception:
            logger.debug("Error loading merge config for %s", pr.project.full_name)

    return render(
        request,
        "dashboard/merge_queue.html",
        {"pr_data": pr_data},
    )


@require_POST
def merge_pr(request: HttpRequest, pr_id: int) -> HttpResponse:
    """Execute a merge for a PR."""
    from django.conf import settings

    from franktheunicorn.config.loader import load_project_configs
    from franktheunicorn.worker.merge_queue import evaluate_merge_eligibility, execute_merge

    pr = get_object_or_404(PullRequest, pk=pr_id)

    configs = load_project_configs(getattr(settings, "FRANK_PROJECTS_DIR", ""))
    pc = next(
        (c for c in configs if c.owner == pr.project.owner and c.repo == pr.project.repo),
        None,
    )
    if not pc or not pc.merge_queue.enabled:
        return HttpResponse(
            '<div class="merge-result error-note">Merge queue not enabled for this project.</div>'
        )

    # Re-verify merge eligibility server-side before executing.
    eligibility = evaluate_merge_eligibility(pr, pc.merge_queue)
    if not eligibility.eligible:
        return HttpResponse(
            f'<div class="merge-result error-note">'
            f"PR is no longer eligible for merge: {eligibility.details}</div>"
        )

    # Use the project's posting credential (post_token if configured, else the
    # polling token), the same client the review and rebase writes use. Building
    # a client straight from FRANK_GITHUB_TOKEN fails the merge in a split-token
    # setup where the polling token is read-only.
    github_client = _make_posting_client(pr)
    if github_client is None:
        return HttpResponse(
            '<div class="merge-result error-note">Cannot merge: no posting token configured.</div>'
        )
    try:
        result = execute_merge(pr, pc.merge_queue, github_client=github_client)
    finally:
        github_client.close()  # type: ignore[attr-defined]

    if result.success:
        try:
            record_merge_feedback(pr, "merged")
        except Exception:
            logger.debug("Could not record merge feedback for PR #%d", pr.number, exc_info=True)
        return HttpResponse(
            f'<div class="merge-result ok-note">Merged PR #{pr.number} via {result.method}.</div>'
        )
    return HttpResponse(f'<div class="merge-result error-note">Merge failed: {result.error}</div>')


# --- Almost Ready to Merge (merge candidates) ---


def _operator_username() -> str:
    try:
        from franktheunicorn.config.loader import get_operator_config

        return get_operator_config().github_username or ""
    except Exception:
        return ""


def _project_configs_by_name() -> dict[str, ProjectConfig]:
    """All project configs keyed by lower-cased ``owner/repo``."""
    from django.conf import settings

    from franktheunicorn.config.loader import load_project_configs

    try:
        configs = load_project_configs(getattr(settings, "FRANK_PROJECTS_DIR", ""))
    except Exception:
        return {}
    return {f"{c.owner}/{c.repo}".lower(): c for c in configs}


def _merge_intent_reviewer(pr: PullRequest, project_config: object) -> Reviewer | None:
    """Who set ``pr``'s merge intent, with their standing on the project."""
    return merge_intent_reviewer(
        pr.merge_intent_by,
        pr.merge_intent_by_association,
        pr.review_states,
        committers_for_pr(project_config, pr),
    )


def _project_config_or_default(pr: PullRequest) -> ProjectConfig:
    """The PR's project config, or a default one so the buttons still render.

    A PR ingested without YAML (tests, a lookup on an unconfigured repo) gets
    default readiness settings and a disabled merge queue.
    """
    from franktheunicorn.config.loader import get_project_config
    from franktheunicorn.config.models import ProjectConfig as _ProjectConfig

    try:
        found = get_project_config(pr.project.full_name)
    except Exception:
        found = None
    if found is not None:
        return found
    return _ProjectConfig(owner=pr.project.owner, repo=pr.project.repo)


def _merge_readiness_enabled(project_config: ProjectConfig | None) -> bool:
    """Whether ``project_config`` has the almost-ready queue on (the default).

    No YAML for the project means the defaults, which have it on — the same
    reading ``_merge_readiness_disabled_q`` gives the inbox tab.
    """
    from franktheunicorn.config.models import MergeReadinessConfig

    readiness = getattr(project_config, "merge_readiness", None)
    return not isinstance(readiness, MergeReadinessConfig) or readiness.enabled


def _merge_candidate_context(
    pr: PullRequest,
    project_config: ProjectConfig | None,
    operator_username: str,
    *,
    note: str = "",
    error: bool = False,
) -> dict[str, object]:
    """Everything ``_merge_candidate.html`` renders for one PR."""
    from franktheunicorn.worker.merge_queue import evaluate_merge_eligibility

    detail: dict[str, Any] = (
        pr.merge_readiness_detail if isinstance(pr.merge_readiness_detail, dict) else {}
    )
    ci_raw = detail.get("ci")
    ci: dict[str, Any] = ci_raw if isinstance(ci_raw, dict) else {}
    confidence_raw = ci.get("flake_confidence")
    confidence: dict[str, Any] = confidence_raw if isinstance(confidence_raw, dict) else {}
    urls = {
        str(c.get("name")): str(c.get("url") or "")
        for c in (pr.ci_checks or [])
        if isinstance(c, dict) and c.get("name")
    }
    failing_raw = ci.get("failing")
    failing = [str(n) for n in failing_raw] if isinstance(failing_raw, list) else []
    failing_checks = [
        {
            "name": name,
            "url": urls.get(name, ""),
            "confidence": round(float(confidence.get(name, 0.0)) * 100),
        }
        for name in failing
    ]
    approvers_raw = detail.get("approvers")
    approvers = [str(a) for a in approvers_raw] if isinstance(approvers_raw, list) else []
    op = operator_username.lower()
    is_own = pr.is_operator_pr or (bool(op) and pr.author.lower() == op)
    operator_approved = bool(op) and op in {a.lower() for a in approvers}

    # isinstance rather than a truthiness check: a test double standing in for
    # the project config must not be mistaken for an enabled merge queue.
    from franktheunicorn.config.models import MergeQueueConfig, MergeReadinessConfig

    merge_enabled = False
    merge_eligible = False
    merge_command = ""
    merge_details: list[str] = []
    merge_queue = getattr(project_config, "merge_queue", None)
    if isinstance(merge_queue, MergeQueueConfig) and merge_queue.enabled:
        merge_enabled = True
        eligibility = evaluate_merge_eligibility(pr, merge_queue)
        merge_eligible = eligibility.eligible
        merge_details = eligibility.details
        merge_command = str(pr.number) if merge_queue.merge_script else ""

    readiness_cfg = getattr(project_config, "merge_readiness", None)
    if not isinstance(readiness_cfg, MergeReadinessConfig):
        readiness_cfg = (
            _project_config_or_default(pr).merge_readiness
            if project_config is None
            else MergeReadinessConfig()
        )
    rebase_requested = bool(pr.rebase_requested_sha) and pr.rebase_requested_sha == pr.head_sha
    ci_status = str(ci.get("status") or "unknown")

    def _str_list(key: str) -> list[str]:
        raw = detail.get(key)
        return [str(x) for x in raw] if isinstance(raw, list) else []

    ci_reasons_raw = ci.get("reasons")
    committers = committers_for_pr(project_config, pr)
    return {
        # Not ready is stored as the empty verdict, the same value a PR that
        # was never scored has; a stored detail is what tells them apart (every
        # evaluation writes one, and clear_merge_readiness empties it).
        "evaluated": bool(detail),
        "verdict": pr.merge_readiness_verdict,
        "score": pr.merge_readiness_score,
        "reasons": _str_list("reasons"),
        "blockers": _str_list("blockers"),
        "ci_status": ci_status,
        "ci_reasons": [str(r) for r in ci_reasons_raw] if isinstance(ci_reasons_raw, list) else [],
        "failing_checks": failing_checks,
        "approvers": approvers,
        "stale_approvers": _str_list("stale_approvers"),
        # The same logins with their standing (org member / committer), for
        # the bold-and-star rendering; see scoring/reviewer_standing.py.
        "approver_tags": reviewers(approvers, pr.review_states, committers),
        "stale_approver_tags": reviewers(
            _str_list("stale_approvers"), pr.review_states, committers
        ),
        "changes_requested_by": _str_list("changes_requested_by"),
        "operator_approved": operator_approved,
        "is_own": is_own,
        "can_lgtm": not is_own and not operator_approved,
        "merge_enabled": merge_enabled,
        "merge_eligible": merge_eligible,
        "merge_command": merge_command,
        "merge_details": merge_details,
        "rebase_requested": rebase_requested,
        "rebase_preview": build_rebase_request(pr, readiness_cfg) if ci_status == "flaky" else "",
        "dismissed_here": bool(pr.head_sha) and pr.merge_readiness_dismissed_sha == pr.head_sha,
        "evaluated_at": str(detail.get("evaluated_at") or ""),
        "reason_choices": MergeReadinessFeedback.REASON_CHOICES,
        "note": note,
        "error": error,
    }


def _candidate_response(
    request: HttpRequest,
    pr: PullRequest,
    project_config: ProjectConfig,
    operator_username: str,
    *,
    note: str = "",
    error: bool = False,
) -> HttpResponse:
    """Re-render the candidate panel after an action (htmx outerHTML swap)."""
    return render(
        request,
        "dashboard/_merge_candidate.html",
        {
            "pr": pr,
            "cand": _merge_candidate_context(
                pr, project_config, operator_username, note=note, error=error
            ),
        },
    )


def _reevaluate_candidate(pr: PullRequest, project_config: ProjectConfig, username: str) -> None:
    try:
        refresh_merge_readiness(pr, project_config, username)
    except Exception:
        logger.warning("Merge readiness re-score failed for PR #%d", pr.number, exc_info=True)


@require_POST
def merge_candidate_lgtm(request: HttpRequest, pr_id: int) -> HttpResponse:
    """Post an approving review (the LGTM) on the forge and record it."""
    pr = get_object_or_404(PullRequest.objects.select_related("project"), pk=pr_id)
    username = _operator_username()
    pc = _project_config_or_default(pr)
    if pr.is_operator_pr or (username and pr.author.lower() == username.lower()):
        return _candidate_response(
            request, pr, pc, username, note="You can't LGTM your own PR.", error=True
        )
    client = _make_posting_client(pr)
    if client is None:
        return _candidate_response(
            request,
            pr,
            pc,
            username,
            note="Cannot approve: no forge client/token configured.",
            error=True,
        )
    from franktheunicorn.backends.base import ReviewBody

    try:
        try:
            client.create_review(  # type: ignore[attr-defined]
                pr.project.owner,
                pr.project.repo,
                pr.number,
                ReviewBody(event="APPROVE", body=pc.merge_readiness.lgtm_body),
            )
        finally:
            client.close()  # type: ignore[attr-defined]
    except Exception:
        logger.exception("LGTM failed for PR #%d", pr.number)
        return _candidate_response(
            request, pr, pc, username, note="Approve failed (see worker/web log).", error=True
        )
    record_merge_feedback(pr, "lgtm", operator_username=username)
    _reevaluate_candidate(pr, pc, username)
    return _candidate_response(request, pr, pc, username, note="Approved on the forge.")


@require_POST
def merge_candidate_dismiss(request: HttpRequest, pr_id: int) -> HttpResponse:
    """ "Not ready": record why, park the PR until the next push, and learn."""
    pr = get_object_or_404(PullRequest.objects.select_related("project"), pk=pr_id)
    username = _operator_username()
    pc = _project_config_or_default(pr)
    reason_code = request.POST.get("reason_code", "").strip()
    valid = {code for code, _ in MergeReadinessFeedback.REASON_CHOICES}
    if reason_code and reason_code not in valid:
        return _candidate_response(
            request, pr, pc, username, note="Unknown reason code.", error=True
        )
    reason_text = request.POST.get("reason_text", "").strip()
    record_merge_feedback(
        pr,
        "not-ready",
        reason_code=reason_code,
        reason_text=reason_text,
        operator_username=username,
    )
    _reevaluate_candidate(pr, pc, username)
    return _candidate_response(
        request,
        pr,
        pc,
        username,
        note="Noted. It comes back if the author pushes; the reason feeds the ranking.",
    )


@require_POST
def merge_candidate_request_rebase(request: HttpRequest, pr_id: int) -> HttpResponse:
    """Ask the author to rebase so CI re-runs — the one-click answer to a flake."""
    pr = get_object_or_404(PullRequest.objects.select_related("project"), pk=pr_id)
    username = _operator_username()
    pc = _project_config_or_default(pr)
    if pr.rebase_requested_sha and pr.rebase_requested_sha == pr.head_sha:
        return _candidate_response(
            request, pr, pc, username, note="Already asked at this commit.", error=True
        )
    client = _make_posting_client(pr)
    if client is None:
        return _candidate_response(
            request,
            pr,
            pc,
            username,
            note="Cannot comment: no forge client/token configured.",
            error=True,
        )
    body = build_rebase_request(pr, pc.merge_readiness)
    from franktheunicorn.backends.base import ReviewBody

    try:
        try:
            try:
                client.create_issue_comment(  # type: ignore[attr-defined]
                    pr.project.owner, pr.project.repo, pr.number, body
                )
            except NotImplementedError:
                client.create_review(  # type: ignore[attr-defined]
                    pr.project.owner,
                    pr.project.repo,
                    pr.number,
                    ReviewBody(event="COMMENT", body=body),
                )
        finally:
            client.close()  # type: ignore[attr-defined]
    except Exception:
        logger.exception("Rebase request failed for PR #%d", pr.number)
        return _candidate_response(
            request, pr, pc, username, note="Comment failed (see web log).", error=True
        )
    record_merge_feedback(pr, "rebase-requested", operator_username=username)
    _reevaluate_candidate(pr, pc, username)
    return _candidate_response(
        request, pr, pc, username, note=f"Asked {pr.author} to rebase; CI re-check on next poll."
    )


@require_POST
def merge_candidate_refresh(request: HttpRequest, pr_id: int) -> HttpResponse:
    """Re-fetch head, reviews and CI for one PR now, then re-score.

    Four read calls in-request (no container, no Docker socket), for the
    moment after an author pushes when the next poll is an hour away.
    """
    pr = get_object_or_404(PullRequest.objects.select_related("project"), pk=pr_id)
    username = _operator_username()
    pc = _project_config_or_default(pr)
    client = _make_posting_client(pr)
    if client is None:
        return _candidate_response(
            request,
            pr,
            pc,
            username,
            note="Cannot refresh: no forge client/token configured.",
            error=True,
        )
    try:
        try:
            detail = client.get_pull_request(  # type: ignore[attr-defined]
                pr.project.owner, pr.project.repo, pr.number
            )
            head = detail.get("head") if isinstance(detail, dict) else None
            if isinstance(head, dict) and head.get("sha"):
                pr.head_sha = str(head["sha"])
            if isinstance(detail, dict) and isinstance(detail.get("mergeable"), bool):
                pr.mergeable = detail["mergeable"]
            refresh_review_and_ci_state(client, pr, pc)  # type: ignore[arg-type]
        finally:
            client.close()  # type: ignore[attr-defined]
    except Exception:
        logger.exception("Merge candidate refresh failed for PR #%d", pr.number)
        return _candidate_response(
            request, pr, pc, username, note="Refresh failed (see web log).", error=True
        )
    pr.save(update_fields=["head_sha", "mergeable", *READINESS_UPDATE_FIELDS, "updated_at"])
    _reevaluate_candidate(pr, pc, username)
    return _candidate_response(request, pr, pc, username, note="Refreshed from the forge.")


# --- Security Report Triage ---


SECURITY_STATUS_TABS: list[dict[str, str]] = [
    {"key": "all", "label": "All"},
    *[
        {"key": k, "label": v}
        for k, v in SecurityReport.STATUS_CHOICES
        if k != SecurityReport.CLOSED_FILTER
    ],
    # Last, after the status tabs, because they cut across them rather than being
    # one more status. CVE, No Branch is the thing an operator with a CVE id in
    # hand needs: the holes public-by-assignment and still unfixed. Valid, No CVE
    # is the one before that: confirmed real, not yet CVE'd — the queue to push
    # for assignment. Introduced Scan is the worklist for findings the scheduled
    # introduced-CVE scan filed — a separate queue for triaging.
    {"key": SecurityReport.CVE_NO_BRANCH_FILTER, "label": "CVE, No Branch"},
    {"key": SecurityReport.VALID_NO_CVE_FILTER, "label": "Valid, No CVE"},
    {"key": SecurityReport.INTRODUCED_SCAN_FILTER, "label": "Introduced Scan"},
    {"key": SecurityReport.VARIANT_SCAN_FILTER, "label": "Variant Scan"},
    # The archive: reports the close-addressed workflow ruled done. Last because
    # it is not a worklist — nothing to do here but confirm the fix held.
    {"key": SecurityReport.CLOSED_FILTER, "label": "Closed"},
]


def _security_tab_q(key: str) -> Q:
    """The filter behind one security-list tab.

    One function so the tab's count and the tab's contents can't disagree — they
    were two separate expressions, which is fine while every tab is
    ``status=<key>`` and a bug waiting for the first tab that isn't.

    "all" is an empty ``Q``, not ``None``: ``filter(Q())`` produces byte-identical
    SQL to no filter at all (verified — no WHERE clause emitted), so the callers
    lose a branch each and there is no fast path to forget.
    """
    if key == "all":
        return Q()
    if key == SecurityReport.CVE_NO_BRANCH_FILTER:
        return SecurityReport.cve_without_branch_q()
    if key == SecurityReport.VALID_NO_CVE_FILTER:
        return SecurityReport.valid_without_cve_q()
    if key == SecurityReport.INTRODUCED_SCAN_FILTER:
        return SecurityReport.introduced_scan_q()
    if key == SecurityReport.VARIANT_SCAN_FILTER:
        return SecurityReport.variant_scan_q()
    if key == SecurityReport.CLOSED_FILTER:
        return SecurityReport.closed_q()
    # Unknown keys included: a garbage ?status= has always returned an empty list
    # rather than 400ing, and the tab bar still renders to click out of.
    return Q(status=key)


#: Orderings the list offers, and the default.
#:
#: Priority leads because that is the whole point of reading a scanner's ranking
#: at import: 129 findings in arrival order put the run's two HIGHs at positions 3
#: and 94, and the page only shows the first 100. "Newest" stays available because
#: a trickle of emailed reports all rank 0.0 and arrival order is the right one
#: for an inbox.
#:
#: "Verdict" ranks by the model's Y/N/M on whether the reported event is real —
#: yes first, then maybe, then unassessed, then no — so the operator triaging a
#: pasted/emailed backlog (where ``priority`` is 0.0 for everything and arrival
#: order is a poor proxy for "what to look at") gets the real ones on top. The
#: rank is a CASE because the alphabetical order of yes/maybe/""/no is not the
#: order anyone wants; ties fall through to ``priority`` then ``created_at`` so
#: a scanner's own ranking still breaks ties inside a verdict tier.
_VERDICT_RANK = Case(
    When(poc_plausible_verdict="yes", then=Value(0)),
    When(poc_plausible_verdict="maybe", then=Value(1)),
    When(poc_plausible_verdict="", then=Value(2)),
    When(poc_plausible_verdict="no", then=Value(3)),
    default=Value(2),
    output_field=IntegerField(),
)
_SECURITY_SORTS = {
    "priority": ("-priority", "-created_at"),
    "newest": ("-created_at",),
    "verdict": (_VERDICT_RANK, "-priority", "-created_at"),
}
_SECURITY_SORT_LABELS = (
    ("priority", "Priority"),
    ("newest", "Newest"),
    ("verdict", "Verdict"),
)
_DEFAULT_SECURITY_SORT = "priority"

#: Rows the list renders. Ranked first, so the cap keeps the top of the queue —
#: but it has to be said on the page, not just honoured.
SECURITY_LIST_ROW_CAP = 100


def _page_reports_with_eval_state(reports: QuerySet[SecurityReport]) -> list[SecurityReport]:
    """The page slice of *reports*, each tagged with ``eval_in_flight``.

    One set, not a per-row query, so a 100-row list doesn't become 100 lookups —
    the same shape as the PR list's ``run_in_flight``. A report with a pending or
    running triage/verify/exploit/version-map/introduction command shows
    "Queued for eval" the way a PR with a pending ``run_agents`` shows
    "Queued for Run", so one waiting on the worker isn't indistinguishable from
    one nobody's looked at.
    """
    page = list(reports[:SECURITY_LIST_ROW_CAP])
    if not page:
        return page
    in_flight_ids = set(
        WorkerCommand.objects.filter(
            command__in=SECURITY_EVAL_COMMANDS,
            status__in=in_flight_statuses(),
            security_report_id__in=[r.pk for r in page],
        )
        .values_list("security_report_id", flat=True)
        .distinct()
    )
    for report in page:
        report.eval_in_flight = report.pk in in_flight_ids  # type: ignore[attr-defined]
    return page


def security_report_list(request: HttpRequest) -> HttpResponse:
    """List security reports with status tabs, ranked highest-priority first."""
    # Normalised, not passed through. Two things went wrong while this was taken on
    # trust, both because the page echoes the value into the Export CSV href:
    #
    # 1. ``?status=new%26full=1`` rendered ``status=new&full=1`` in that href
    #    (autoescaped to ``&amp;``, which the browser decodes back to ``&``), so the
    #    plain Export button handed back the ``--full`` export — raw report text and
    #    proposed patches, the two columns kept opt-in precisely because they are a
    #    working description of how to exploit the thing.
    # 2. ``?status=`` filtered to ``Q(status="")``, which matches nothing, so the
    #    page showed "No reports on this tab" while the href it rendered carried an
    #    empty status the export reads as "no filter" — one click from "this slice is
    #    clear" to mailing a PMC the entire unfixed backlog.
    #
    # Anything unrecognised falls back to "all" rather than 400ing: the tab bar has
    # always rendered for a junk ?status=, and a page whose own Export button 400s is
    # its own bug.
    status_filter = request.GET.get("status", "all")
    if status_filter != "all" and status_filter not in SecurityReport.list_filters():
        status_filter = "all"
    sort = request.GET.get("sort", _DEFAULT_SECURITY_SORT)
    if sort not in _SECURITY_SORTS:
        sort = _DEFAULT_SECURITY_SORT
    # Which source the page shows: one agent's reports, any agent's, none, or all.
    # It scopes the rows, the tab counts, the Export button and — through a hidden
    # field in each form — every bulk button, so it is the one control for "work
    # on what came from agent X". A scope that can't parse falls back to "all" here
    # with a warning, because this page only reads; the buttons refuse instead.
    agent_scope = agent_source.parse_scope(request.GET.get("agent"))
    if agent_scope is None:
        messages.warning(
            request,
            f"{agent_source.echo(request.GET.get('agent', ''))} isn't an agent name. "
            "Showing every source.",
        )
        agent_scope = agent_source.SCOPE_ALL

    # Which project the page shows, as an ``owner/repo`` slug. Unlike the agent
    # scope this is a read filter only — the bulk buttons below act on the
    # agent scope, not this, and their confirm text says so. A slug that doesn't
    # parse (no slash, empty) is ignored rather than warned: the dropdown only
    # offers real slugs, so a junk value is a stale bookmark, not operator input.
    parsed_project = _parse_project_slug(request.GET.get("project", ""))
    active_project = request.GET.get("project", "") if parsed_project is not None else ""

    # The CVE lookup box. One exact assigned-CVE hit goes straight to the
    # report — "brings up the local entry" is the point of the box — while
    # several (duplicates) or only NVD-match hits get the filtered list, which
    # is where the difference between those two things is visible.
    cve_filter = ""
    cve_param = request.GET.get("cve", "")
    if cve_param.strip():
        from franktheunicorn.security.cve_api import normalize_cve_id

        cve_filter = normalize_cve_id(cve_param)
        if not cve_filter:
            messages.warning(
                request,
                f"{agent_source.echo(cve_param)} isn't a CVE id — expected something like "
                "CVE-2026-12345. Showing the unfiltered list.",
            )
    if cve_filter:
        # Global on purpose. The box answers "do we have this anywhere"; inside
        # one source's scope a hit filed under another came back as "No local
        # report names CVE-…", which from a security lookup is the wrong lie to
        # tell. The page then reports itself as unscoped, so the chips, the tab
        # counts and the hidden scope on every button agree with the rows.
        agent_scope = agent_source.SCOPE_ALL
    scoped = agent_source.scope_q(agent_scope)
    reports = (
        SecurityReport.objects.select_related("project")
        .filter(scoped)
        .order_by(*_SECURITY_SORTS[sort])
    )
    # The CVE lookup is global on purpose ("do we have this anywhere"), so it
    # ignores the project filter the same way it ignores the agent scope.
    if parsed_project is not None and not cve_filter:
        reports = reports.filter(project__owner=parsed_project[0], project__repo=parsed_project[1])
    if cve_filter:
        exact = reports.filter(matched_cve_id=cve_filter)
        if exact.count() == 1:
            return redirect("dashboard:security_detail", report_id=exact.get().pk)
        # cve_matches is a JSON list and this SQLite build has no JSON1 contains
        # lookup — and SQLite is first-class here — so the NVD-match half is
        # filtered in Python. Only rows that ran the CVE check carry any, so the
        # scan is over them alone.
        nvd_hit_pks = [
            row.pk
            for row in SecurityReport.objects.exclude(cve_matches=[]).only("pk", "cve_matches")
            if any(isinstance(m, dict) and m.get("cve_id") == cve_filter for m in row.cve_matches)
        ]
        reports = reports.filter(Q(matched_cve_id=cve_filter) | Q(pk__in=nvd_hit_pks))
        if not reports.exists():
            messages.info(
                request,
                f"No local report names {cve_filter} — neither as its assigned CVE nor "
                "in its NVD matches. The per-report “Check CVE Database” button is what "
                "populates the latter.",
            )
    else:
        reports = reports.filter(_security_tab_q(status_filter))

    # Counted inside the scope: a tab badge that counts every source above a list
    # of one agent's rows is a count the rows can't account for. The project
    # filter applies here too, or the badges count rows the list can't show.
    all_reports = SecurityReport.objects.filter(scoped)
    if parsed_project is not None and not cve_filter:
        all_reports = all_reports.filter(
            project__owner=parsed_project[0], project__repo=parsed_project[1]
        )
    tabs_with_counts: list[dict[str, str | int]] = []
    for tab in SECURITY_STATUS_TABS:
        count = all_reports.filter(_security_tab_q(tab["key"])).count()
        tabs_with_counts.append({**tab, "count": count})

    # Read out of the counts just computed rather than counted again: the active
    # tab's COUNT(*) and this one were byte-identical queries, free on the "all"
    # tab (SQLite answers a bare count from the smallest b-tree) and so only
    # wasteful on the filtered tabs, which is every tab anyone works from. Falls
    # back to a count for a ?status= that matches no tab, which renders empty.
    counts_by_key = {str(tab["key"]): int(tab["count"]) for tab in tabs_with_counts}
    filtered_count = counts_by_key.get(status_filter, -1)
    if cve_filter or filtered_count < 0:
        # The tab counts know nothing about the CVE filter — count what it matched.
        filtered_count = reports.count()

    # Every link on the page that keeps the view (tabs, sort, export) appends this.
    # Safe to echo: parse_scope folds a name to [a-z0-9._-], so no `&` gets in.
    agent_query = (
        "" if agent_scope == agent_source.SCOPE_ALL else "&" + urlencode({"agent": agent_scope})
    )
    # Same idea for the project filter: travels with tabs, sort, export and the
    # scope chips. Not urlencoded: the slug is ``owner/repo`` from the dropdown
    # (URL-safe chars), the slash is meaningful, and request.GET already decoded
    # any incoming ``%2F`` — so the raw value round-trips. The PR list filter does
    # the same.
    project_query = "" if not active_project else f"&project={active_project}"
    status_query = "" if status_filter == "all" else "&" + urlencode({"status": status_filter})
    scope_options = [
        {
            "key": option.key,
            "label": option.label,
            "count": option.count,
            "breakdown": option.breakdown,
            "query": f"?sort={sort}{status_query}{project_query}"
            + (
                ""
                if option.key == agent_source.SCOPE_ALL
                else "&" + urlencode({"agent": option.key})
            ),
        }
        for option in agent_source.scope_options()
    ]
    if agent_scope not in {option["key"] for option in scope_options}:
        # A name nobody has imported under — a stale bookmark, a relabelled
        # archive. Shown as a chip so the page says what it is filtering on and
        # the empty list below has a visible reason.
        scope_options.append(
            {
                "key": agent_scope,
                "label": "Any agent"
                if agent_scope == agent_source.SCOPE_ANY_AGENT
                else agent_scope,
                "count": 0,
                "breakdown": "",
                "query": f"?sort={sort}{status_query}{project_query}{agent_query}",
            }
        )

    return render(
        request,
        "dashboard/security_list.html",
        {
            "agent_scope": agent_scope,
            "agent_scope_label": agent_source.scope_label(agent_scope),
            "agent_query": agent_query,
            "scope_options": scope_options,
            "known_agents": agent_source.known_agents(),
            "reverify_cap": _bulk_verify_cap(),
            "reports": _page_reports_with_eval_state(reports),
            "status_tabs": tabs_with_counts,
            # So the page can say it is showing 100 of N. The tab badge counts the
            # whole filtered set, and on a tab meant to be driven to zero — "CVE, No
            # Branch" — a badge the visible rows can't account for reads as either a
            # broken count or a queue that won't clear. The CSV cap next to it is a
            # different number about a different thing.
            "row_cap": SECURITY_LIST_ROW_CAP,
            "rows_capped": filtered_count > SECURITY_LIST_ROW_CAP,
            "active_status": status_filter,
            "cve_filter": cve_filter,
            "active_sort": sort,
            "sort_options": _SECURITY_SORT_LABELS,
            "archives": _imported_archives(),
            "cve_api_pmcs": _cve_token_card_context(),
            "active_project": active_project,
            "project_query": project_query,
            # Configured projects, plus any project that actually has a report.
            # The reports themselves are deliberately *not* allow-list filtered —
            # hiding a security report because its YAML was removed loses sight of
            # security work, which is worse than showing a row for an unmonitored
            # repo. But then the filter has to be able to reach those rows: with
            # only the allow-list here, a report was listed whose owner/repo could
            # not be selected in the dropdown above it.
            "projects": (
                Project.objects.filter(
                    (Q(enabled=True) & Project.configured_q())
                    | Q(pk__in=SecurityReport.objects.exclude(project=None).values("project"))
                )
                .distinct()
                .order_by("owner", "repo")
            ),
            "zip_import_command": _zip_import_command(),
            # So the page can say the CSV export is capped *before* the operator
            # shares a sheet that quietly stops short of the backlog.
            # Counted against the *filtered* set, not the whole backlog. Using the
            # unfiltered count cried wolf on every status tab: 3,000 reports total
            # with 40 in "new" showed "the export stops at 2000" on a tab that
            # exports 40.
            "export_cap": MAX_SECURITY_CSV_EXPORT_ROWS,
            "export_total": filtered_count,
            "export_capped": filtered_count > MAX_SECURITY_CSV_EXPORT_ROWS,
            # The undo button only renders when there's a snapshot to restore, so
            # the operator isn't offered a press that does nothing. Cheap to check
            # (one indexed lookup) and done once per page load, not per row.
            "has_undo": _has_sheet_undo(),
            # Opens the folded Import panel on an install with no reports at all,
            # where importing is the first thing to do. Whole backlog, not this
            # view's filters: an empty tab is not an empty install.
            "backlog_empty": not SecurityReport.objects.exists(),
        },
    )


def _bulk_verify_cap() -> int:
    """The Confirm / Re-verify button's per-press coding-agent cap, for its label."""
    from franktheunicorn.security.verifier import MAX_BULK_VERIFY

    return MAX_BULK_VERIFY


def _has_sheet_undo() -> bool:
    """Whether the last sheet import left snapshots an undo could restore."""
    from franktheunicorn.security.sheet_sync import latest_snapshot_import_id

    return bool(latest_snapshot_import_id())


def _imported_archives() -> list[dict[str, object]]:
    """One row per archive an import came from, newest first.

    Exists for the Drop button. A bad import is a real event — a scan of the wrong
    branch, an archive a shape ahead of the expander, a project picked wrong — and
    until now the only way back was ``manage.py shell``. Grouping on the archive
    label alone (not label-and-project) is deliberate: "drop this archive" should
    mean the whole archive, including the half of it that went in against a
    different project on a second attempt.

    ``touched`` counts reports the operator has already worked on, which is what
    makes dropping unsafe; the confirm text quotes it.

    ``agent`` is the archive's label when every row agrees on one, and
    ``agent_mixed`` says when they don't (a row relabelled by hand since). The
    row's relabel form is how an archive imported before agents had a field gets
    one: re-uploading it is a no-op, since every entry dedups.
    """
    rows = (
        SecurityReport.objects.exclude(source_archive="")
        .values("source_archive")
        .annotate(
            total=Count("pk"),
            findings=Count("pk", filter=~Q(finding_id="")),
            touched=Count("pk", filter=~Q(status="new")),
            first_seen=Min("created_at"),
            last_seen=Max("created_at"),
            agent=Max("source_agent"),
            agent_low=Min("source_agent"),
        )
        .order_by("-last_seen")
    )
    archives: list[dict[str, object]] = []
    for row in rows:
        row["agent_mixed"] = row["agent"] != row.pop("agent_low")
        archives.append(row)
    return archives


def _zip_import_command() -> str:
    """The shell command for importing a report archive on *this* install.

    Printed on the security page beside the upload button, for an archive too
    big to push through a browser or a box where the dashboard isn't reachable.

    Has to branch on containerisation, and getting this wrong is worse than
    printing nothing: under ``docker compose`` this process is
    ``/usr/local/bin/python`` at ``/app``, and an operator reading that off the
    dashboard would paste it into a *host* shell that has neither the
    interpreter, the code, nor the archive path. The compose form also routes
    the archive through ``./data``, which is the bind mount both containers
    share — so the file the operator drops next to the DB is the file the
    command can actually open.
    """
    import sys
    from pathlib import Path

    from django.conf import settings

    if _running_in_container():
        # Both forms: the image can tell us it's a container, not which
        # orchestrator, and the same image ships in compose.yaml and k8s/deploy.yaml.
        # Renders on two lines inside the <pre>.
        return (
            "docker compose exec web python manage.py import_security_zip data/reports.zip\n"
            "kubectl exec deploy/franktheunicorn-web -- "
            "python manage.py import_security_zip data/reports.zip"
        )

    base = Path(settings.BASE_DIR)
    interpreter = "python"
    if sys.executable:
        exe = Path(sys.executable)
        # Repo-relative when it's the venv make setup leaves behind, so the line
        # can be pasted from the repo root as-is.
        interpreter = str(exe.relative_to(base)) if exe.is_relative_to(base) else str(exe)

    return f"{interpreter} manage.py import_security_zip reports.zip"


def _running_in_container() -> bool:
    """Whether this process is inside the shipped image.

    ``FRANK_IN_CONTAINER`` comes from the Dockerfile, which is the only party
    that actually knows. Sniffing the runtime instead got k8s wrong: the manifest
    runs this same image under containerd, which creates no ``/.dockerenv``, so
    the dashboard printed the host-shell command its own caller calls worse than
    printing nothing.

    ``/.dockerenv`` stays as a fallback for an image built before the env var, and
    "not a container" is the safe default — the venv form at least names a real
    interpreter.
    """
    import os
    from pathlib import Path

    if os.environ.get("FRANK_IN_CONTAINER", "").strip().lower() in ("1", "true", "yes"):
        return True
    try:
        return Path("/.dockerenv").exists()
    except OSError:  # pragma: no cover - unreadable root
        return False


def email_activity(request: HttpRequest) -> HttpResponse:
    """Read-only audit of every email the security scanner has examined.

    Makes the "is the tool reading my mail?" question answerable at a glance:
    one row per message the read-only IMAP scanner opened, showing who it was
    from, whether it was a forward, which security keywords matched, and
    whether it became a report. The scanner never marks mail seen and never
    sends anything.
    """
    records = EmailScanRecord.objects.select_related("security_report").all()

    email_configured = False
    try:
        from django.conf import settings

        from franktheunicorn.config.loader import load_operator_config

        cfg = load_operator_config(settings.FRANK_OPERATOR_CONFIG)
        email_configured = bool(cfg.security_triage.enabled and cfg.security_triage.email.enabled)
    except Exception:
        logger.debug("Could not load operator config for email activity view", exc_info=True)

    counts = {
        "examined": records.count(),
        "ingested": records.filter(action="ingested").count(),
        "skipped_not_security": records.filter(action="skipped_not_security").count(),
        "skipped_duplicate": records.filter(action="skipped_duplicate").count(),
    }

    return render(
        request,
        "dashboard/email_activity.html",
        {
            "records": records[:200],
            "counts": counts,
            "email_configured": email_configured,
        },
    )


#: Cap on an uploaded archive, checked before the importer touches it.
#:
#: Not an ingress limit, and there is no other one: Django has already received
#: the whole body by the time a view runs, ``DATA_UPLOAD_MAX_MEMORY_SIZE``
#: deliberately excludes file fields, and the shipped compose file publishes
#: gunicorn directly with no proxy in front of it — so a multi-GB POST is spooled
#: into the container's temp dir, next to the SQLite file both services share,
#: before this check ever runs. Fixing that properly needs a body limit at the
#: server or a proxy; what this does is keep the number small enough that the
#: spool is survivable. 2000 text reports is a few MB, so a tight cap costs
#: nothing real — the earlier 64 MB bounded nothing that mattered while leaving
#: room for a 650k-entry central directory that costs ~380 MB just to reject.
MAX_SECURITY_ZIP_UPLOAD_BYTES = 8 * 1024 * 1024


@require_POST
def security_report_upload(request: HttpRequest) -> HttpResponse:
    """Import a zip of security reports uploaded through the dashboard.

    The same importer the ``import_security_zip`` command uses, so a backlog can
    be dragged into the browser instead of scp'd to wherever the worker runs.
    Reports land as drafts for triage exactly like a pasted one — nothing is
    posted or sent as a result of an upload.
    """
    from franktheunicorn.security.zip_import import import_reports_from_zip

    upload = request.FILES.get("zip_file")
    if upload is None:
        messages.error(request, "Choose a .zip file to import.")
        return redirect("dashboard:security_list")

    if upload.size and upload.size > MAX_SECURITY_ZIP_UPLOAD_BYTES:
        limit_mb = MAX_SECURITY_ZIP_UPLOAD_BYTES // (1024 * 1024)
        messages.error(request, f"That archive is larger than the {limit_mb} MB upload limit.")
        return redirect("dashboard:security_list")

    project = None
    project_id = request.POST.get("project_id")
    if project_id:
        # filter(pk=...) on a non-numeric value raises ValueError, which is an
        # unhandled 500 on an endpoint anyone on the Tailscale net can POST to.
        # security_report_create guards the same field this way.
        try:
            project = Project.objects.filter(pk=int(project_id)).first()
        except (TypeError, ValueError):
            messages.error(request, "That project selection wasn't valid.")
            return redirect("dashboard:security_list")
        if project is None:
            # Parses but doesn't resolve — a stale <option> for a project disabled
            # between render and submit, or a re-posted form. Importing the whole
            # archive with project=None silently defeated the per-project dedup
            # the page advertises as safe: the operator re-uploads with the project
            # selected and every report imports a second time.
            messages.error(
                request, "That project no longer exists — nothing was imported. Pick another."
            )
            return redirect("dashboard:security_list")

    # Off unless the operator ticked the box. A backlog import fans out to an
    # NVD lookup and two LLM calls per report, which is not a thing to start by
    # accident from a file picker.
    auto_triage = request.POST.get("auto_triage") == "on"
    # Off unless ticked, and a sharper knob than triage: this is a full agent run
    # per report per active branch, not two LLM calls.
    auto_verify = request.POST.get("auto_verify") == "on"
    auto_verify_exploit = request.POST.get("auto_verify_exploit") == "on"
    auto_verify_versions = request.POST.get("auto_verify_versions") == "on"
    auto_find_introduction = request.POST.get("auto_find_introduction") == "on"

    # Not gated on the file name: the importer decides by content and reports a
    # non-zip as an error, so a ".ZIP" or an extensionless export still works.
    # No web-specific entry cap: the importer's own MAX_ENTRIES applies to both
    # doors. There used to be one at 200, on the grounds that the whole import
    # runs inside this request against the SQLite file the worker writes — true,
    # but the cost was 2000 separate commits, and the walk is now one transaction.
    # Measured, file-backed: 265 entries went from 1008ms of commits to 6.3ms,
    # 2000 from 8.3s to 27ms, with parsing at 0.03ms an entry. A real 265-entry
    # scanner archive was being refused for a bound that no longer buys anything;
    # the 8 MB upload cap is what limits this door now.
    result = import_reports_from_zip(
        upload,
        project=project,
        auto_triage=auto_triage,
        auto_verify=auto_verify,
        auto_verify_exploit=auto_verify_exploit,
        auto_verify_versions=auto_verify_versions,
        auto_find_introduction=auto_find_introduction,
        # The filename is the only provenance a browser upload carries, and two
        # scans of one repo share entry paths, so without it the list has pairs of
        # identically-titled reports from different archives.
        archive_label=upload.name or "",
        # Validated by the importer, which refuses the whole archive for a
        # reserved word rather than filing an agent's output as human-sent.
        source_agent=request.POST.get("source_agent", ""),
    )

    if result.error and not result.imported:
        messages.error(request, f"Import failed: {result.error}")
        if result.over_entry_cap:
            messages.info(
                request,
                "Archives that big are better done from a shell — the browser path "
                "runs the whole import inside one request. See the command on this page.",
            )
    elif result.imported:
        # summary() names result.error too when a cap tripped part-way, so a
        # partial import reads as "N imported, then stopped: …" rather than
        # either a clean success or a bare failure.
        level = messages.warning if result.error else messages.success
        level(request, f"Imported from {upload.name}: {result.summary()}")
        if not result.queued_triage:
            # The reason comes from the importer, never inferred from
            # queued_triage == 0 — that sent operators to check a setting that was
            # already correct when the real cause was a bad config or an
            # already-in-flight run.
            if result.triage_skipped_reason:
                reason = f"{result.triage_skipped_reason}."
            elif auto_triage:
                reason = "no triage runs were queued — check the worker log."
            else:
                reason = "open one and hit Run LLM Triage, or re-upload with triage ticked."
            messages.info(request, f"{result.imported} report(s) imported untriaged — {reason}")
        # Reported only when it was asked for. An operator who didn't tick the box
        # doesn't need telling that a thing they declined didn't happen.
        if auto_verify and result.verify_skipped_reason:
            messages.warning(request, f"Not verified: {result.verify_skipped_reason}.")
        if auto_verify_exploit and result.exploit_skipped_reason:
            messages.warning(request, f"Not exploit-verified: {result.exploit_skipped_reason}.")
        if auto_verify_versions and result.version_map_skipped_reason:
            messages.warning(request, f"Versions not mapped: {result.version_map_skipped_reason}.")
        if auto_find_introduction and result.introduction_skipped_reason:
            messages.warning(request, f"Not dated: {result.introduction_skipped_reason}.")
    elif result.duplicates and not result.failed:
        # The hint above the button advertises re-import as safe, so the case it
        # invites must not come back as a warning-coloured "nothing imported".
        messages.success(
            request,
            f"{upload.name}: already imported — "
            f"all {result.duplicates} report(s) were already present.",
        )
    else:
        messages.warning(request, f"Nothing imported from {upload.name}: {result.summary()}")

    if result.agent_label_kept:
        # Said on its own line, not left to summary(): the all-duplicates branch
        # above never prints it, and that branch is exactly a re-upload done to
        # label an archive imported before reports had an agent.
        messages.info(
            request,
            f"{result.agent_label_kept} report(s) from {upload.name} were already present "
            "and kept their existing agent label — re-importing doesn't relabel. Use Set "
            "beside the archive in Imported archives to label all of it.",
        )
    _report_failed_entries(request, result)
    return redirect("dashboard:security_list")


@require_POST
def security_archive_drop(request: HttpRequest) -> HttpResponse:
    """Delete every security report that came from one archive.

    The undo for a bad import. POST-only and matched on the exact
    ``source_archive`` label, never a prefix or an icontains — a fuzzy match here
    deletes reports the operator didn't mean, and reports are the one thing in this
    app with no other copy (the archive on disk has the findings, but not the
    triage verdicts, the operator notes or the feedback rows).

    ``SecurityTriageFeedback.report`` is ``SET_NULL`` so the learning corpus
    distilled from real operator decisions survives — those rows are about the
    operator's judgement, not about the report, and re-importing the archive
    shouldn't have to re-earn them.

    Pending worker jobs are deleted first in this same transaction so a
    worker cannot claim one in the gap and burn an NVD lookup or an agent
    run on a report that no longer exists. Running ones are already claimed;
    CASCADE takes them with the report.
    """
    # Capped at the column's width: nothing longer can match a row, and the
    # no-match message below echoes it into the session.
    archive = request.POST.get("archive", "").strip()[:255]
    if not archive:
        messages.error(request, "No archive named — nothing was dropped.")
        return _back_to_security_list(request)

    doomed = SecurityReport.objects.filter(source_archive=archive)
    # Counted before the delete: the queryset is empty afterwards, and reporting
    # "0 reports dropped" for a successful drop is how an operator concludes the
    # button is broken and clicks it again.
    report_ids = list(doomed.values_list("pk", flat=True))
    total = len(report_ids)
    if not total:
        messages.warning(request, f"No reports left from {archive}.")
        return _back_to_security_list(request)

    touched = doomed.exclude(status="new").count()
    from franktheunicorn.security.queue import cancel_pending_for_reports

    with transaction.atomic():
        cancelled = cancel_pending_for_reports(report_ids)
        doomed.delete()
    bits: list[str] = []
    if cancelled:
        bits.append(f"cancelled {cancelled} queued job(s)")
    if touched:
        bits.append(f"{touched} had already been triaged or ruled on")
    note = f" ({'; '.join(bits)})" if bits else ""
    messages.success(request, f"Dropped {total} report(s) from {archive}{note}.")
    logger.info(
        "Dropped %d security report(s) from archive %s; cancelled %d pending command(s)",
        total,
        archive,
        cancelled,
    )
    return _back_to_security_list(request)


@require_POST
def project_wipe_prs(request: HttpRequest, project_id: int) -> HttpResponse:
    """Delete a project's PRs and everything hanging off them, for a clean re-review.

    Security reports have no FK to a PR and stay. So do anti-patterns (the
    learning, not the data) and cost/action history (SET_NULL). The next poll
    refetches the open PRs and reviews them again, at full LLM cost. A poll
    cycle mid-review can still re-save a PR; stop the worker for a clean wipe.
    """
    project = get_object_or_404(Project, pk=project_id)
    target = reverse("dashboard:stats")
    prs = PullRequest.objects.filter(project=project)
    in_flight = WorkerCommand.objects.filter(
        pull_request__project=project, status__in=in_flight_statuses()
    ).count()
    if in_flight:
        # The worker holds those PRs; a save() after the delete re-inserts one.
        messages.error(
            request,
            f"{in_flight} worker command(s) are queued or running on "
            f"{project.owner}/{project.repo}; wait for them, then wipe.",
        )
    else:
        with transaction.atomic():
            total = prs.count()
            prs.delete()
        messages.success(request, f"Wiped {total} PR(s) from {project.owner}/{project.repo}.")
        logger.info("Wiped %d PR(s) from %s/%s", total, project.owner, project.repo)
    if request.headers.get("HX-Request") == "true":
        return HttpResponse(status=204, headers={"HX-Redirect": target})
    return redirect(target)


@require_POST
def security_archive_set_agent(request: HttpRequest) -> HttpResponse:
    """Label every report from one archive with the agent that produced it.

    The backfill for archives imported before reports had an agent, and the fix
    for one imported under the wrong name. Re-uploading can't do either: every
    entry dedups against the rows already there, and a duplicate keeps its label.
    Matched on the exact archive name, like the drop beside it. A blank name
    means "people sent these" and clears the label, which is a real answer
    rather than an error.
    """
    archive = request.POST.get("archive", "").strip()[:255]  # the column width; see the drop
    if not archive:
        messages.error(request, "No archive named — nothing was relabelled.")
        return _back_to_security_list(request)
    try:
        agent = agent_source.clean_agent_name(request.POST.get("source_agent", ""))
    except ValueError as exc:
        messages.error(request, f"Nothing relabelled: {exc}")
        return _back_to_security_list(request)

    updated = SecurityReport.objects.filter(source_archive=archive).update(source_agent=agent)
    if not updated:
        messages.warning(request, f"No reports left from {archive}.")
    elif agent:
        messages.success(request, f"Labelled {updated} report(s) from {archive} as agent {agent}.")
    else:
        messages.success(request, f"Cleared the agent label on {updated} report(s) from {archive}.")
    logger.info("Set source_agent=%r on %d report(s) from archive %s", agent, updated, archive)
    return _back_to_security_list(request)


@require_POST
def security_report_set_agent(request: HttpRequest, report_id: int) -> HttpResponse:
    """Set or clear one report's agent label from its detail page.

    The archive relabel can't reach a pasted or emailed report — those have no
    archive — so without this the only way to label one, or to fix a typo, was
    Django admin. Same normaliser and refusals as every import door; blank means
    a person sent it.
    """
    report = get_object_or_404(SecurityReport, pk=report_id)
    try:
        agent = agent_source.clean_agent_name(request.POST.get("source_agent", ""))
    except ValueError as exc:
        messages.error(request, f"Agent label not changed: {exc}")
        return redirect("dashboard:security_detail", report_id=report.pk)
    SecurityReport.objects.filter(pk=report.pk).update(source_agent=agent)
    logger.info("Set source_agent=%r on report #%d (was %r)", agent, report.pk, report.source_agent)
    if agent:
        messages.success(request, f"Labelled this report as agent {agent}'s output.")
    else:
        messages.success(request, "Cleared the agent label — this report counts as person-sent.")
    return redirect("dashboard:security_detail", report_id=report.pk)


def _back_to_security_list(request: HttpRequest) -> HttpResponse:
    """Reload the security list, whether htmx made the request or the form did.

    Every other htmx endpoint here swaps a fragment, and this one can't: dropping
    an archive changes its own row, the report list and all eight tab counts. A
    fragment would leave the operator looking at counts that no longer match the
    list. ``HX-Redirect`` asks htmx to do a full navigation instead, which is also
    what makes the flash message land — a swapped fragment never renders one.

    The plain ``redirect`` is the no-JS path: the button sits in a real form with a
    real action, so it works with htmx switched off.

    Keeps the agent scope the form carried, so a button pressed on one agent's
    reports lands back on that agent's reports — the flash is about them, and
    tab counts for the whole backlog under it would read as the button's result.
    """
    target = reverse("dashboard:security_list")
    scope = agent_source.parse_scope(request.POST.get("agent"))
    if scope and scope != agent_source.SCOPE_ALL:
        target += "?" + urlencode({"agent": scope})
    if request.headers.get("HX-Request") == "true":
        return HttpResponse(status=204, headers={"HX-Redirect": target})
    return redirect(target)


def _bulk_scope(request: HttpRequest) -> str | None:
    """The agent scope a bulk button was pressed under, or None after saying why not.

    Every bulk form carries the list page's source scope in a hidden ``agent``
    field, so a button pressed while looking at one agent's reports acts on those
    reports. Absent is "all", which is what every button did before scopes and
    what a form without the field still means. Unparseable is a refusal, never
    "all": the buttons spend LLM calls and agent runs, and a typo must not turn a
    press on twenty reports into one on two thousand.
    """
    scope = agent_source.parse_scope(request.POST.get("agent"))
    if scope is None:
        messages.error(
            request,
            f"{agent_source.echo(request.POST.get('agent', ''))} isn't an agent scope — nothing "
            "was run. Pick a source from the Source row and press again.",
        )
    return scope


def _branch_sweep_gate_reason(operator_config: OperatorConfig) -> str:
    """Why neither git sweep can run, or "" when they can.

    They borrow the verifier's checkout, so they inherit exactly its two
    prerequisites — and asked here rather than in the worker so a press that
    cannot possibly work says why on the page, instead of queuing a command that
    no-ops into a log nobody is tailing.
    """
    from franktheunicorn.security.queue import verifier_gate_reason

    reason = verifier_gate_reason(operator_config)
    if reason:
        return f"The git sweeps borrow the verifier's checkout, and it can't run: {reason}."
    return ""


def _still_unruled(report: SecurityReport) -> bool:
    """Whether *report* is still unruled **as stored**, not as this loop last saw it.

    The bulk buttons materialise their candidates up front and then take real
    wall-clock time — thousands of reports, a queue write and sometimes a procedural
    close each — so a verdict the operator types at minute three is not in a snapshot
    taken at minute zero. ``procedural_close_if_evidence`` re-reads status for exactly
    this reason. One query, spent only where the next line would otherwise bill an
    LLM call or a coding-agent run.
    """
    return not (
        SecurityReport.objects.filter(pk=report.pk)
        .filter(SecurityReport.operator_has_ruled_q())
        .exists()
    )


@require_POST
def security_report_rerun_triage(request: HttpRequest) -> HttpResponse:
    """Re-run triage across the queue, procedural close first then LLM (htmx, bulk).

    For every report the operator hasn't ruled on and that carries no CVE: run
    the procedural auth-disabled close synchronously (zero LLM cost), and if it
    doesn't close, queue LLM triage. The worker chains the version follow-on
    (cheap git map + deep verifier) for the ones triage rules valid-looking —
    so this view doesn't bill agent runs on reports triage is about to call
    invalid.

    Also queues the version follow-on for reports the operator already ruled
    *valid* but never wrote down affected versions — the second question
    ("where does it ship") is worth answering on a confirmed hole even when the
    first ("is it real") was settled by hand. Skipped for invalid / duplicate /
    expected-behavior: no hole to map, and the operator already said so.
    """
    from franktheunicorn.config.loader import get_operator_config
    from franktheunicorn.security.queue import (
        PRIORITY_BULK,
        in_flight_statuses,
        queue_triage,
        queue_version_follow_on,
    )
    from franktheunicorn.security.triage import (
        procedural_close_if_evidence,
        triage_backend_configured,
    )

    scope = _bulk_scope(request)
    if scope is None:
        return _back_to_security_list(request)
    operator_config = get_operator_config()
    if not triage_backend_configured(operator_config):
        messages.error(
            request,
            "No triage backend configured. Add an llm_backends or agent_cli_reviewers entry.",
        )
        return _back_to_security_list(request)

    # The working set: reports the machine may touch (new / triaging) plus
    # operator-ruled-valid ones that might still need version work. Everything
    # else is out of scope — an operator who ruled invalid/duplicate is done.
    candidates = list(
        SecurityReport.objects.select_related("project")
        .filter(status__in=["new", "triaging", "valid"])
        .filter(agent_source.scope_q(scope))
        .order_by("-priority", "created_at")
    )

    # Which reports already have a triage run queued or running, so the loop can
    # leave them alone. Re-closing one of those procedurally would race the
    # in-flight LLM run: the close writes auto_triage_status="invalid", the worker
    # finishes a moment later and overwrites it with its own verdict — the cheap,
    # evidence-based close loses to a guess. The worker does not re-run the
    # procedural close itself (its never-been-triaged gate skips re-triage), so
    # the only way that verdict lands is this button, and only when nothing is
    # already in flight on the row.
    inflight_ids = set(
        WorkerCommand.objects.filter(
            command="run_security_triage", status__in=in_flight_statuses()
        ).values_list("security_report_id", flat=True)
    )

    procedural_closed = 0
    triage_queued = 0
    triage_skipped_inflight = 0
    followon_queued = 0
    followon_skipped = 0
    followon_inflight = 0
    ruled_skipped = 0
    for report in candidates:
        is_auto = report.status in ("new", "triaging")
        if is_auto and not report.operator_has_ruled:
            if report.pk in inflight_ids:
                # A triage run is already under way — don't race it.
                triage_skipped_inflight += 1
                continue
            # retrigger=True so the close reaches reports the first pass missed —
            # including ones the LLM path already assessed and left sitting in
            # ``new`` with a staged verdict. Same door the procedural-only button
            # uses; without it the full re-triage closed 0 where the standalone
            # button closed 10, because the never-been-triaged gate skipped
            # exactly the reports a re-triage is for.
            if procedural_close_if_evidence(report, retrigger=True):
                procedural_closed += 1
                continue
            if not _still_unruled(report):
                ruled_skipped += 1
                continue
            if queue_triage(report, priority=PRIORITY_BULK):
                triage_queued += 1
            else:
                triage_skipped_inflight += 1
        # Not gated on operator_has_ruled: a valid report *with* a CVE is precisely
        # what version mapping is for, so the general ruled test would turn the
        # follow-on off for its main case. A *confirmed* fix branch is the narrow
        # signal that the work is done, and this path is the expensive one — the
        # verifier bills a coding-agent run per active release branch.
        #
        # has_confirmed_branch, not the raw field: branch_scan writes that column
        # off a branch name, and reading it raw meant a heuristic tie silently
        # suppressed both the version map and the verifier for a report the
        # operator had ruled valid and never recorded versions for.
        elif (
            report.status == "valid"
            and not report.affected_versions
            and not report.has_confirmed_branch
        ):
            vm, verify, skipped = queue_version_follow_on(report, operator_config)
            if skipped:
                followon_skipped += 1
            elif vm or verify:
                followon_queued += 1
            else:
                # Both commands declined because one was already in flight
                # (the in-flight dedup, not a gate). Surface it so "the button
                # did nothing" isn't indistinguishable from "it queued work".
                followon_inflight += 1
        else:
            ruled_skipped += 1

    parts = [
        f"{procedural_closed} closed without a model (auth-disabled)",
        f"{triage_queued} queued for LLM triage",
    ]
    if triage_skipped_inflight:
        parts.append(f"{triage_skipped_inflight} already had triage in flight")
    if followon_queued:
        parts.append(f"{followon_queued} queued for version mapping + verification")
    if followon_inflight:
        parts.append(f"{followon_inflight} version follow-on already in flight")
    if followon_skipped:
        parts.append(f"{followon_skipped} version follow-on skipped (verifier off or no project)")
    if ruled_skipped:
        parts.append(f"{ruled_skipped} skipped (operator-ruled: notes, a CVE, or a fix branch)")
    messages.success(
        request, f"Re-ran triage{agent_source.scope_suffix(scope)}: " + ", ".join(parts) + "."
    )
    logger.info(
        "Bulk re-triage (agent scope %s): procedural_closed=%d triage_queued=%d "
        "triage_inflight=%d followon_queued=%d followon_inflight=%d followon_skipped=%d "
        "ruled_skipped=%d",
        scope,
        procedural_closed,
        triage_queued,
        triage_skipped_inflight,
        followon_queued,
        followon_inflight,
        followon_skipped,
        ruled_skipped,
    )
    return _back_to_security_list(request)


@require_POST
def security_report_rerun_triage_failed(request: HttpRequest) -> HttpResponse:
    """Re-queue triage for reports whose last triage run *failed* (htmx, bulk).

    The full re-triage button walks every unruled report, which on a big backlog
    is a lot of LLM calls to reach the handful that actually need another
    attempt. This one touches only reports whose most recent run_security_triage
    command failed — the model was down, the answer didn't parse — and leaves
    reports with a verdict, a ruling, or a clean run alone.

    Same manners as the full pass: the free procedural close gets first crack,
    and anything the operator has ruled on since (a status, notes, a CVE) is
    skipped — a failure doesn't make the report unruled.
    """
    from django.db.models import OuterRef, Subquery

    from franktheunicorn.config.loader import get_operator_config
    from franktheunicorn.security.queue import PRIORITY_BULK, queue_triage
    from franktheunicorn.security.triage import (
        procedural_close_if_evidence,
        triage_backend_configured,
    )

    scope = _bulk_scope(request)
    if scope is None:
        return _back_to_security_list(request)
    operator_config = get_operator_config()
    if not triage_backend_configured(operator_config):
        messages.error(
            request,
            "No triage backend configured. Add an llm_backends or agent_cli_reviewers entry.",
        )
        return _back_to_security_list(request)

    latest_triage = WorkerCommand.objects.filter(
        command="run_security_triage", security_report=OuterRef("pk")
    ).order_by("-created_at")
    candidates = list(
        SecurityReport.objects.select_related("project")
        .filter(agent_source.scope_q(scope))
        .annotate(last_triage_status=Subquery(latest_triage.values("status")[:1]))
        .filter(last_triage_status="failed")
        .order_by("-priority", "created_at")
    )

    requeued = 0
    procedural_closed = 0
    ruled_skipped = 0
    for report in candidates:
        if report.status not in ("new", "triaging") or report.operator_has_ruled:
            ruled_skipped += 1
            continue
        if not _still_unruled(report):
            ruled_skipped += 1
            continue
        if procedural_close_if_evidence(report, retrigger=True):
            procedural_closed += 1
            continue
        # queue_triage dedups on anything already in flight, so a report that
        # got re-queued between page load and click is not queued twice.
        if queue_triage(report, priority=PRIORITY_BULK):
            requeued += 1

    parts = [f"{requeued} re-queued"]
    if procedural_closed:
        parts.append(f"{procedural_closed} closed without a model (auth-disabled)")
    if ruled_skipped:
        parts.append(
            f"{ruled_skipped} skipped (operator-ruled: notes, a CVE, or a fix branch, set since)"
        )
    if not candidates:
        parts = ["no failed triage runs in the queue"]
    messages.success(
        request,
        f"Re-run failed triage{agent_source.scope_suffix(scope)}: " + ", ".join(parts) + ".",
    )
    logger.info(
        "Bulk re-triage of failures (agent scope %s): requeued=%d procedural_closed=%d "
        "ruled_skipped=%d",
        scope,
        requeued,
        procedural_closed,
        ruled_skipped,
    )
    return _back_to_security_list(request)


@require_POST
def security_report_rerun_procedural(request: HttpRequest) -> HttpResponse:
    """Re-run only the cheap procedural close across the queue (htmx, bulk, no LLM).

    The lighter sibling of the full re-triage button: runs the auth-disabled
    regex close on every report the operator hasn't ruled on, and queues
    nothing. Zero LLM cost, zero agent runs — the one bulk action that works
    with no backend configured at all. Useful to re-apply the close after a
    regex fix (the OR-precondition guard, say) to reports the first pass missed,
    including ones the LLM path already assessed and left in ``new`` with a
    staged verdict.

    Skips operator-ruled reports (non-``new`` status, operator notes, or a
    CVE) and in-flight ``triaging`` reports (the worker is mid-LLM on those;
    re-closing would race it). Re-opens are the operator's call.
    """
    from franktheunicorn.security.triage import procedural_close_if_evidence

    scope = _bulk_scope(request)
    if scope is None:
        return _back_to_security_list(request)
    candidates = list(
        SecurityReport.objects.select_related("project")
        .filter(status="new")
        .filter(agent_source.scope_q(scope))
        .order_by("-priority", "created_at")
    )

    closed = 0
    ruled_skipped = 0
    for report in candidates:
        if report.operator_has_ruled:
            ruled_skipped += 1
            continue
        if procedural_close_if_evidence(report, retrigger=True):
            closed += 1

    parts = [f"{closed} closed without a model (auth-disabled)"]
    if ruled_skipped:
        parts.append(f"{ruled_skipped} skipped (operator-ruled: notes, a CVE, or a fix branch)")
    messages.success(
        request,
        f"Re-ran procedural close{agent_source.scope_suffix(scope)}: " + ", ".join(parts) + ".",
    )
    logger.info(
        "Bulk procedural re-trigger (agent scope %s): closed=%d ruled_skipped=%d",
        scope,
        closed,
        ruled_skipped,
    )
    return _back_to_security_list(request)


@require_POST
def security_report_rerun_duplicates(request: HttpRequest) -> HttpResponse:
    """Re-run duplicate detection across the whole backlog (htmx, bulk, one LLM pass).

    Asks the model to group the backlog's titles — one call per project per few
    hundred reports, so a handful of completions in-request rather than a worker
    command (no container, no per-pair calls). Links the groups it calls out and
    clears stale auto-links whose two titles the model saw together and did not
    group — the latter is the point: a re-check that only ever added links would
    leave the false positives from a buggy heuristic on the rows forever.
    Hand-set links are never touched.

    Runs regardless of ``security_triage.duplicates.enabled``: that flag gates the
    automatic triage-time path, and an operator pressing a button has asked for it.

    Scoped to one source, it compares that source's reports with each other —
    ``redetect_across_backlog`` neither clears nor repoints a link whose other end
    the model wasn't shown, so a scoped press leaves links into the rest of the
    backlog alone. To catch an agent's finding that duplicates a person's report,
    press it on All.
    """
    from franktheunicorn.config.loader import get_operator_config
    from franktheunicorn.security.duplicates import redetect_across_backlog
    from franktheunicorn.security.triage import resolve_triage_backend

    scope = _bulk_scope(request)
    if scope is None:
        return _back_to_security_list(request)
    operator_config = get_operator_config()
    backend = resolve_triage_backend(operator_config)
    if backend is None:
        messages.error(
            request,
            "No triage backend configured. Add an llm_backends or agent_cli_reviewers entry.",
        )
        return _back_to_security_list(request)

    config = operator_config.security_triage.duplicates
    candidates = list(
        SecurityReport.objects.select_related("project", "duplicate_of").filter(
            agent_source.scope_q(scope)
        )
    )

    result = redetect_across_backlog(candidates, config, backend)
    if result is None:
        messages.error(
            request,
            "Duplicate re-check failed — every LLM call errored or returned nothing "
            "parseable. Existing links were left alone; see the log.",
        )
        return _back_to_security_list(request)
    linked, cleared = result

    parts = [f"{linked} linked"]
    if cleared:
        parts.append(f"{cleared} stale link(s) cleared")
    messages.success(
        request,
        f"Re-checked duplicates{agent_source.scope_suffix(scope)}: " + ", ".join(parts) + ".",
    )
    logger.info(
        "Bulk duplicate re-check (LLM, agent scope %s): linked=%d cleared=%d",
        scope,
        linked,
        cleared,
    )
    return _back_to_security_list(request)


#: Cap on the CSV export. Not a performance bound — the export streams, so the
#: size it can serve is unbounded — but a review bound: a sheet nobody is going
#: to read to the bottom is a sheet whose bottom half gets rubber-stamped, and
#: the ranking already puts what matters at the top. The CLI has --limit and no
#: default cap for the operator who really does want the lot.
MAX_SECURITY_CSV_EXPORT_ROWS = 2000

#: Same 8 MB as the zip door. A reviewed export is a few hundred KB; anything
#: this size is a mistake or a different file altogether.
MAX_SECURITY_CSV_UPLOAD_BYTES = 8 * 1024 * 1024


def security_report_export_csv(request: HttpRequest) -> HttpResponseBase:
    """Stream the security backlog as a CSV for review in a shared spreadsheet.

    The collaboration path for a backlog that isn't one person's to rule on: the
    operator drops this into a Google Sheet (or anything else), shares it with
    whoever decides — a PMC, a co-maintainer — and imports their edits back
    through :func:`security_report_import_csv`. Nothing here talks to Google;
    see :mod:`franktheunicorn.security.sheet_sync` for why not.

    Streams rather than building the file, and stays in-request because it's a
    read: no LLM call, no container, no write. Honours the same ``status`` *and*
    ``sort`` the list page is using, so "export what I'm looking at" is one click
    and means it — forwarding only the status re-ranked the sheet under the
    operator, and with the row cap on top, kept a different set of reports than
    the ones they were looking at.
    """
    from franktheunicorn.security.sheet_sync import (
        DEFAULT_EXPORT_SORT,
        EXPORT_SORTS,
        export_filename,
        reports_for_export,
        stream_reports_csv,
    )

    # "all" is the list page's own name for no filter, and it arrives here
    # whenever the operator exports from the default tab.
    status = request.GET.get("status", "")
    if status == "all":
        status = ""
    if status and status not in SecurityReport.list_filters():
        # A bad tab in a hand-edited URL. Exporting everything instead would hand
        # back a wider sheet than the operator asked for, which is the wrong way
        # to be wrong about a security backlog.
        return HttpResponse("Unknown status filter.", status=400)

    # The list page's source scope, honoured for the same reason status is. A
    # scope that doesn't parse is a 400, not "all": the page's own Export button
    # only ever renders a parsed one, so this is a hand-edited URL, and widening a
    # sheet of one agent's findings to the whole backlog is the wrong way to fail.
    agent = agent_source.parse_scope(request.GET.get("agent"))
    if agent is None:
        return HttpResponse("Unknown agent filter.", status=400)

    # The list page's project filter, same reasoning again: a sheet of one
    # project's reports and a sheet of the whole backlog must not share a name,
    # and a junk slug is a hand-edited URL, not operator input.
    parsed_project = _parse_project_slug(request.GET.get("project", ""))
    if request.GET.get("project", "") and parsed_project is None:
        return HttpResponse("Unknown project filter.", status=400)
    project = f"{parsed_project[0]}/{parsed_project[1]}" if parsed_project is not None else ""

    sort = request.GET.get("sort", DEFAULT_EXPORT_SORT)
    if sort not in EXPORT_SORTS:
        sort = DEFAULT_EXPORT_SORT
    full = request.GET.get("full") == "1"
    reports = reports_for_export(
        status=status, limit=MAX_SECURITY_CSV_EXPORT_ROWS, sort=sort, agent=agent, project=project
    )

    # .iterator() so a big backlog isn't fully materialised to serve a stream.
    response = StreamingHttpResponse(
        stream_reports_csv(reports.iterator(chunk_size=200), full=full),
        content_type="text/csv; charset=utf-8",
    )
    filename = export_filename(full=full, status=status, agent=agent, project=project)
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    # This file is unfixed vulnerability reports, and with full=1 it's a working
    # description of how to exploit them. Without no-store it's heuristically
    # cacheable: it sits in the disk cache of whatever laptop reached the
    # dashboard over Tailscale, recoverable long after the operator thinks the
    # download was deleted.
    response["Cache-Control"] = "no-store"
    logger.info(
        "Security CSV export: status=%s agent=%s project=%s sort=%s full=%s (cap %d rows)",
        status or "all",
        agent,
        project or "all",
        sort,
        full,
        MAX_SECURITY_CSV_EXPORT_ROWS,
    )
    return response


def security_triage_agreement_csv(request: HttpRequest) -> HttpResponse:
    """Export how often the operator agreed vs. disagreed with machine triage.

    One row per project plus an overall roll-up: agreed / disagreed counts and
    the agreement percentage, over every :class:`SecurityTriageFeedback` event.
    This is the learning loop's raw signal made legible — the same agree/disagree
    the guidance distiller runs on — so "how often does the robot get it right"
    is one download rather than a SQL session.

    Deliberately global: unlike the report export, it takes no ``status`` or
    ``agent`` filter. The agreement rate is a property of the operator-plus-model
    pair, not of a slice of the backlog, and a feedback row outlives the report
    it was about (the FK is ``SET_NULL``), so there's often no report left to
    filter on anyway. In-request and unstreamed because the result is one line
    per project — bounded, tiny, no LLM call, no container, no write.
    """
    from franktheunicorn.security.learning import agreement_csv, agreement_export_filename

    response = HttpResponse(agreement_csv(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{agreement_export_filename()}"'
    # Counts only — no report text — so this is far less sensitive than the report
    # export, but it's still the operator's private backlog telemetry and cheap to
    # keep out of the laptop's disk cache.
    response["Cache-Control"] = "no-store"
    return response


@require_POST
def security_report_import_csv(request: HttpRequest) -> HttpResponse:
    """Apply a reviewed CSV back onto the reports it was exported from.

    Runs in-request like the zip door and for the same reasons: one transaction,
    bounded by the upload cap, no container and no LLM call. Refuses rows whose
    report changed after the export rather than picking a winner — see
    :func:`franktheunicorn.security.sheet_sync.import_reports_csv`.
    """
    from franktheunicorn.security.sheet_sync import import_reports_csv

    upload = request.FILES.get("csv_file")
    if upload is None:
        messages.error(request, "Choose a reviewed .csv file to import.")
        return _back_to_security_list(request)

    if upload.size and upload.size > MAX_SECURITY_CSV_UPLOAD_BYTES:
        limit_mb = MAX_SECURITY_CSV_UPLOAD_BYTES // (1024 * 1024)
        messages.error(request, f"That file is larger than the {limit_mb} MB upload limit.")
        return _back_to_security_list(request)

    try:
        # utf-8-sig: Sheets and Excel both write a BOM on a CSV download, and
        # without stripping it the first header becomes "﻿report_id" and the
        # whole file reads as "not an export from here".
        text = upload.read().decode("utf-8-sig")
    except UnicodeDecodeError:
        messages.error(
            request,
            "That file isn't UTF-8 text. Download the sheet as "
            "Comma-separated values, not as .xlsx or .ods.",
        )
        return _back_to_security_list(request)

    # Forcing from the browser is deliberately possible but explicit: the
    # checkbox is the only way to overwrite a ruling made after the export, and
    # it says so.
    force = request.POST.get("force") == "on"
    dry_run = request.POST.get("dry_run") == "on"

    # The whole string, not text.splitlines() — that deletes the newline inside a
    # quoted multi-line cell and runs the words either side of it together, which
    # is every operator_notes cell in the sheet. import_reports_csv splits it.
    result = import_reports_csv(text, dry_run=dry_run, force=force)

    if result.error:
        messages.error(request, f"Import failed: {result.error}")
        return _back_to_security_list(request)

    level = messages.warning if (result.conflicts or result.failed) else messages.success
    level(request, result.summary())
    for warning in result.warnings:
        messages.warning(request, warning)
    _report_rejected_rows(request, result)
    return _back_to_security_list(request)


@require_POST
def security_report_undo_import(request: HttpRequest) -> HttpResponse:
    """Restore the writable state captured before the most recent sheet import.

    One level back, no redo. The button only shows when there's a snapshot to
    restore (see :func:`security_report_list`), so a press with nothing to undo
    is a stale tab, not a workflow — handled as a no-op flash rather than an
    error. In-request like the import itself: a restore is a handful of writes
    against the rows the import touched, bounded by that count, no container and
    no LLM call.
    """
    from franktheunicorn.security.sheet_sync import undo_last_import

    result = undo_last_import()
    if result.undone:
        messages.success(request, result.summary())
    else:
        messages.info(request, result.summary())
    return _back_to_security_list(request)


def _report_rejected_rows(request: HttpRequest, result: SheetImportResult) -> None:
    """Name every row the operator has to look at, capped the way the zip door caps.

    ``needs_attention``, not "didn't apply". Filtering on outcome alone skipped
    the rows that applied *by overwriting a newer ruling* — the loudest thing this
    importer does — so a forced import flashed a bare "applied 1" and the
    operator's own verdict was gone with nothing naming which report. Same for a
    note left unwritten because the sheet only carried a prefix of it. This is
    the mistake ``_REPORTED_ENTRY_OUTCOMES`` below already documents for the zip
    door: a dropped edit is dropped whether the importer calls it a failure or a
    decision.
    """
    notable = [row for row in result.rows if row.needs_attention]
    for row in notable[:MAX_UPLOAD_ENTRY_MESSAGES]:
        target = f"report {row.report_id}" if row.report_id else "no report"
        fields = f" [{', '.join(row.changed)}]" if row.changed else ""
        detail = f" — {row.detail}" if row.detail else ""
        messages.warning(request, f"Row {row.row} ({target}): {row.outcome}{fields}{detail}")
    remaining = len(notable) - MAX_UPLOAD_ENTRY_MESSAGES
    if remaining > 0:
        messages.warning(request, f"…and {remaining} more row(s) worth a look.")


#: How many individual entry failures to name before summarising the rest.
#: FallbackStorage spills past the cookie into the session rather than dropping
#: them, so this is about legibility, not loss: one message per bad entry in a
#: thousand-entry archive is a page of identical paragraphs the operator has to
#: scroll past to find the part that worked.
MAX_UPLOAD_ENTRY_MESSAGES = 8


#: Outcomes worth naming: everything that isn't a report the operator now has.
#:
#: "error" and "too-large" alone wasn't enough. A dropped entry is dropped
#: whether the importer calls it a failure or a decision, and the ones it calls
#: decisions are the ones most likely to be wrong — a real report that trips only
#: one security keyword reads as "not-a-report", and a 7-Zip archive is
#: "unsupported" for every entry, so an operator saw "0 imported, 47 skipped"
#: with no filename and no reason. There is no --no-filter or --verbose-entries
#: on this door to go looking with.
_REPORTED_ENTRY_OUTCOMES = ("error", "too-large", "not-a-report", "unsupported", "empty")


def _report_failed_entries(request: HttpRequest, result: ZipImportResult) -> None:
    """Name the first few entries that didn't import, then count the rest.

    Not "duplicate" — that one the operator already has, and the re-import hint
    advertises it as the expected case.
    """
    missed = [entry for entry in result.entries if entry.outcome in _REPORTED_ENTRY_OUTCOMES]
    for entry in missed[:MAX_UPLOAD_ENTRY_MESSAGES]:
        detail = f" — {entry.detail}" if entry.detail else ""
        messages.warning(request, f"{entry.name}: {entry.outcome}{detail}")
    remaining = len(missed) - MAX_UPLOAD_ENTRY_MESSAGES
    if remaining > 0:
        messages.warning(
            request, f"…and {remaining} more entr(ies) didn't import; see the worker log."
        )


def security_report_create(request: HttpRequest) -> HttpResponse:
    """Paste form for creating a new security report."""
    if request.method == "POST":
        raw_text = request.POST.get("raw_text", "").strip()
        title = request.POST.get("title", "").strip()
        project_id = request.POST.get("project_id")
        reporter_name = request.POST.get("reporter_name", "").strip()
        reporter_email = request.POST.get("reporter_email", "").strip()

        if not raw_text:
            return HttpResponse("Report text is required.", status=400)

        try:
            source_agent = agent_source.clean_agent_name(request.POST.get("source_agent", ""))
        except ValueError as exc:
            return HttpResponse(str(exc), status=400)

        project = None
        if project_id:
            # The guard security_report_upload's comment always said this view had:
            # a non-numeric id was a ValueError and a 500, and a stale one quietly
            # filed the report against no project.
            try:
                project = Project.objects.filter(pk=int(project_id)).first()
            except (TypeError, ValueError):
                return HttpResponse("That project selection wasn't valid.", status=400)
            if project is None:
                return HttpResponse(
                    "That project no longer exists — nothing was saved. Reload the form.",
                    status=400,
                )

        # Recover reporter/title from a pasted (often forwarded) report so the
        # metadata is filled even with no LLM backend configured. Anything the
        # operator typed in the form wins; this only fills the blanks.
        from franktheunicorn.data_access.email_inbox.parser import parse_pasted_report
        from franktheunicorn.security.intake import record_injection_hits

        parsed = parse_pasted_report(raw_text)

        report = SecurityReport.objects.create(
            raw_text=raw_text,
            title=title or parsed.subject,
            project=project,
            reporter_name=reporter_name or parsed.from_name,
            reporter_email=reporter_email or parsed.from_email,
            source="paste",
            source_agent=source_agent,
            relay_kind=parsed.relay_kind,
            reporter_credit=parsed.reporter_credit,
            credit_kind=parsed.credit_kind,
        )
        record_injection_hits(report)

        # Queue auto-triage if configured — runs in the worker, not inline.
        try:
            _auto_triage_report(report)
        except Exception:
            logger.warning("Failed to queue auto-triage for report %d", report.pk, exc_info=True)

        return redirect("dashboard:security_detail", report_id=report.pk)

    projects = (
        Project.objects.filter(enabled=True)
        .filter(Project.configured_q())
        .order_by("owner", "repo")
    )
    return render(
        request,
        "dashboard/security_create.html",
        {"projects": projects, "known_agents": agent_source.known_agents()},
    )


def security_report_detail(request: HttpRequest, report_id: int) -> HttpResponse:
    """Detail view for a single security report."""
    # duplicate_of is select_related and the reverse `duplicates` prefetched: the
    # template renders both directions of the link, and without these that's one
    # query for the parent plus one per report pointing at this one.
    report = get_object_or_404(
        SecurityReport.objects.select_related("project", "duplicate_of").prefetch_related(
            "duplicates"
        ),
        pk=report_id,
    )

    sandbox_enabled = _is_sandbox_enabled()

    # Triage runs in the worker now, so its outcome lives on a WorkerCommand
    # row. Nothing rendered that, which meant a failed run looked exactly like
    # one that never happened: the operator was told "queued", reloaded, and
    # found no result and no explanation.
    triage_command = (
        WorkerCommand.objects.filter(command="run_security_triage", security_report=report)
        .order_by("-created_at")
        .first()
    )

    # Any eval command in flight — triage, the deep verifier, the exploit
    # verifier, or the two git-only scans — for the header's "Queued for eval"
    # badge. The triage area below already names triage specifically; this is the
    # whole-pipeline view, so a queued verify or version map reads the same way.
    eval_in_flight = WorkerCommand.objects.filter(
        command__in=SECURITY_EVAL_COMMANDS,
        status__in=in_flight_statuses(),
        security_report=report,
    ).exists()

    # branch_order, recorded by the run. Not created_at (every row of a run shares
    # a timestamp, so the database picks), not order_by("branch") (sorts `master`
    # after every `branch-*`), and not a ("main","master","trunk") guess in here —
    # the verifier already resolved the real default from origin/HEAD, so guessing
    # again would sort the default row last for any project on `develop` or `2.x`.
    verifications = list(report.verifications.order_by("branch_order", "branch"))

    # The branch table answers "did you look and what did you find"; this answers
    # "so what do I write in the advisory", which is a different sentence and the
    # one the operator is actually here for. Assembled in the view rather than the
    # template because merging conflicting answers across branches is a decision,
    # not a loop.
    from franktheunicorn.security.verifier import version_rollup
    from franktheunicorn.security.version_map import VERSION_MAP_AGENT

    version_rows = version_rollup(verifications)

    return render(
        request,
        "dashboard/security_detail.html",
        {
            "report": report,
            "sandbox_enabled": sandbox_enabled,
            "eval_in_flight": eval_in_flight,
            "verifications": verifications,
            "has_version_map": any(v.agent == VERSION_MAP_AGENT for v in verifications),
            "version_rows": version_rows,
            "known_agents": agent_source.known_agents(),
            "affected_versions": [
                row["name"] for row in version_rows if row["status"] == "affected"
            ],
            **_triage_area_context(report, triage_command),
            **_cve_api_panel_context(report),
        },
    )


def _triage_area_context(
    report: SecurityReport, triage_command: WorkerCommand | None
) -> dict[str, object]:
    """Context for _security_triage_area.html, shared by the page and the htmx POST.

    Both have to build the same panel or the POST's swap drops parts of it.
    """
    from franktheunicorn.security.queue import in_flight_statuses

    return {
        "report": report,
        "triage_command": triage_command,
        "has_triage_assessment": _has_triage_assessment(report),
        "has_triage_severity": _has_triage_severity(report),
        "triage_in_flight": (
            triage_command is not None and triage_command.status in in_flight_statuses()
        ),
    }


def _render_triage_area(
    request: HttpRequest,
    report: SecurityReport,
    *,
    notice: str = "",
    notice_level: str = "queued",
    notice_link: str = "",
) -> HttpResponse:
    """Re-render the triage panel for an htmx swap.

    Every exit from the triage endpoint goes through here. Returning a bare error
    div instead replaced #triage-area wholesale and took the run button with it,
    so "No LLM backend configured" left nothing to click after fixing the config.
    """
    # Best-effort: this is also the handler for "the database just failed", and
    # re-querying the same table there raised from inside the except block for a
    # 500 that htmx does not swap on — so the click produced no visible change at
    # all, strictly worse than the static error div this replaced.
    triage_command = None
    try:
        triage_command = (
            WorkerCommand.objects.filter(command="run_security_triage", security_report=report)
            .order_by("-created_at")
            .first()
        )
    except Exception:
        logger.debug("Could not re-read triage command for report %d", report.pk, exc_info=True)

    return render(
        request,
        "dashboard/_security_triage_area.html",
        {
            **_triage_area_context(report, triage_command),
            "notice": notice,
            "notice_level": notice_level,
            "notice_link": notice_link,
        },
    )


def _has_triage_assessment(report: SecurityReport) -> bool:
    """Whether triage left anything ``_security_triage_result.html`` can render.

    Every field that partial gates a block on, and nothing else. Not the same
    question as "is triage_summary set": the model asks for a summary but doesn't
    require one, so a run that answered with only a POC assessment used to render
    a blank panel with no way to re-run.
    """
    return bool(
        report.triage_summary
        or report.poc_assessment
        # The flag alone, not the explanation. The partial renders that text only
        # inside {% if report.is_expected_behavior %}, so a run writing *only* the
        # explanation counted as a result the partial then declined to show — an
        # empty "Triage Analysis" heading with the re-run notice suppressed. (An
        # earlier pass at this added `is_expected_behavior and explanation`
        # alongside, which the bare flag below already subsumes; two clauses where
        # one is dead just makes the next reader guess which is load-bearing.)
        or report.is_expected_behavior
        or report.poc_plausible is not None
    )


def _has_triage_severity(report: SecurityReport) -> bool:
    """Whether the parse step got as far as reading the reporter's severity claim,
    which happens two LLM calls before the assessment.

    Kept apart from the assessment because it can be true on its own — that's the
    commonest partial failure, parse fine and the analysis model unreachable — and
    the two want different words. Folding it into one flag rendered the result
    partial for a report none of whose blocks it can show: an empty "Triage
    Analysis" heading, with the "produced no assessment" explanation suppressed
    because something counted as a result.
    """
    return bool(report.claimed_severity and report.claimed_severity != "unknown")


@require_POST
def security_report_triage(request: HttpRequest, report_id: int) -> HttpResponse:
    """Queue LLM triage on a security report via the worker (htmx)."""
    report = get_object_or_404(SecurityReport.objects.select_related("project"), pk=report_id)

    try:
        from franktheunicorn.config.loader import get_operator_config
        from franktheunicorn.security.triage import triage_backend_configured

        operator_config = get_operator_config()

        if not triage_backend_configured(operator_config):
            return _render_triage_area(
                request,
                report,
                notice="No triage backend configured. Add an llm_backends or agent_cli_reviewers entry.",
                notice_level="failed",
            )

        # _on_request: an explicit click is not "automatic triage", so it is not
        # subject to auto_triage — nor to security_triage.enabled, which defaults
        # off and is commented out in the shipped example config, and would make
        # this button a no-op on a default install.
        from franktheunicorn.security.queue import (
            PRIORITY_INTERACTIVE,
            queue_triage_on_request,
        )

        created = queue_triage_on_request(report, operator_config, priority=PRIORITY_INTERACTIVE)
        logger.info(
            "%s manual triage for security report #%d",
            "Queued" if created else "Reused in-flight",
            report.pk,
        )
    except Exception:
        logger.exception("Failed to queue triage for report %d", report.pk)
        return _render_triage_area(
            request,
            report,
            notice="Failed to queue triage. Check configuration.",
            notice_level="failed",
        )

    message = (
        "Triage queued — the worker will process it within seconds."
        if created
        else "Triage is already queued for this report."
    )
    return _render_triage_area(
        request,
        report,
        notice=message,
        notice_link=reverse("dashboard:security_detail", args=[report.pk]),
    )


@require_POST
def security_report_accept_triage(request: HttpRequest, report_id: int) -> HttpResponse:
    """Promote the machine's staged triage verdict into ``status`` (htmx).

    The Agree button. Triage writes its suggested verdict to
    ``auto_triage_status`` and leaves ``status`` alone; this copies the
    suggestion into ``status`` and clears the staging field, so the report
    moves into the operator's queue for that verdict and the suggestion stops
    being offered. A re-triage later would populate it again.
    """
    report = get_object_or_404(SecurityReport.objects.select_related("project"), pk=report_id)

    suggestion = report.auto_triage_status.strip()
    if not suggestion:
        return _render_triage_area(
            request,
            report,
            notice="No triage suggestion to accept. Run triage first.",
            notice_level="failed",
        )

    valid_statuses = {choice[0] for choice in SecurityReport.STATUS_CHOICES}
    if suggestion not in valid_statuses:
        # Defensive: triage only ever writes valid STATUS_CHOICES values, but
        # the staging field is a free CharField, so a corrupt row gets a message
        # rather than a 500.
        return _render_triage_area(
            request,
            report,
            notice=f"The staged suggestion {suggestion!r} is not a valid status.",
            notice_level="failed",
        )

    # An Agree click is agreement the guidance loop can learn from, same as the
    # feedback widget's.
    from franktheunicorn.config.loader import get_operator_config
    from franktheunicorn.security.learning import record_triage_feedback

    record_triage_feedback(report, True, "", get_operator_config(), distill=False)

    report.status = suggestion
    report.auto_triage_status = ""
    report.save(update_fields=["status", "auto_triage_status", "updated_at"])
    logger.info("Accepted triage suggestion %r for security report #%d", suggestion, report.pk)

    return _render_triage_area(
        request,
        report,
        notice=f"Accepted — report moved to {report.get_status_display()}.",
        notice_link=reverse("dashboard:security_detail", args=[report.pk]),
    )


def _affected_version_names(report: SecurityReport) -> list[str]:
    """The release-line names the verification/version-map rollup calls affected.

    Shared by the detail page and the versions POST endpoint so the "Copy from
    verification" button copies the same rollup the page renders.
    """
    from franktheunicorn.security.verifier import version_rollup

    verifications = list(report.verifications.order_by("branch_order", "branch"))
    version_rows = version_rollup(verifications)
    return [row["name"] for row in version_rows if row["status"] == "affected"]


def _render_versions_area(
    request: HttpRequest,
    report: SecurityReport,
    *,
    notice: str = "",
    notice_level: str = "queued",
) -> HttpResponse:
    return render(
        request,
        "dashboard/_security_versions.html",
        {
            "report": report,
            "affected_versions": _affected_version_names(report),
            "notice": notice,
            "notice_level": notice_level,
        },
    )


@require_POST
def security_report_versions(request: HttpRequest, report_id: int) -> HttpResponse:
    """Set the operator's affected-versions field, or seed it from verification (htmx).

    Two actions on one endpoint: ``copy`` writes the verification/version-map
    rollup (the affected release lines from the branch table) into the field,
    and ``save`` writes the operator's edited textarea. Both re-render the
    partial. The field is the operator's verdict — the agent's rollup is a
    suggestion, never an overwrite — so ``copy`` is a seed, not a live link.
    """
    report = get_object_or_404(SecurityReport.objects.select_related("project"), pk=report_id)
    action = request.POST.get("action", "save")

    if action == "copy":
        names = _affected_version_names(report)
        if not names:
            return _render_versions_area(
                request,
                report,
                notice="No affected rows from verification to copy yet — run Verify first.",
                notice_level="failed",
            )
        report.affected_versions = ", ".join(names)
        report.save(update_fields=["affected_versions", "updated_at"])
        logger.info("Copied %d affected version(s) onto report #%d", len(names), report.pk)
        return _render_versions_area(
            request,
            report,
            notice="Copied from verification — edit above if the advisory needs different wording.",
        )

    # save: take the operator's text as-is. Empty is allowed (clears the field).
    # Cleaned, not just stripped: same class of input as the branch field below, and
    # this one is an export column too, so a NUL stored here rides into the CSV a PMC
    # opens. Multi-line, so newlines survive.
    from franktheunicorn.security.sheet_sync import clean_multi_line

    report.affected_versions = clean_multi_line(request.POST.get("affected_versions", ""))
    report.save(update_fields=["affected_versions", "updated_at"])
    logger.info(
        "Saved affected versions for report #%d (%d chars)",
        report.pk,
        len(report.affected_versions),
    )
    return _render_versions_area(request, report, notice="Saved.")


#: What Save Verdict writes. Named once because the two save paths below differ
#: only by ``auto_triage_status``, and a field added to one list and not the other
#: is a field that silently doesn't persist on half the reports.
_VERDICT_FIELDS = (
    "status",
    "operator_notes",
    "matched_cve_id",
    "fixed_in_branch",
    "branch_match_applied",
)


@require_POST
def security_report_verdict(request: HttpRequest, report_id: int) -> HttpResponse:
    """Set operator verdict on a security report (htmx)."""
    report = get_object_or_404(SecurityReport, pk=report_id)
    new_status = request.POST.get("status", "")
    # Presence-guarded, like the CVE and the branch below: read with a default, a
    # POST that doesn't carry the textarea blanks it. That matters because
    # ``operator_notes`` is in sheet_sync.WRITABLE_COLUMNS, so it has the same
    # second writer that made the CVE guard necessary — an imported ruling should
    # not be destroyed by a submission that never showed the operator the field.
    notes = report.operator_notes
    if "operator_notes" in request.POST:
        notes = request.POST["operator_notes"]

    valid_statuses = {choice[0] for choice in SecurityReport.STATUS_CHOICES}
    if new_status not in valid_statuses:
        report.operator_notes = notes
        return _verdict_refused(request, report, "Unknown status — nothing was saved.")

    # Read before the assignment below: whether the CVE reference still means
    # anything depends on where the status came *from*, not just where it lands.
    was_duplicate = report.status == "duplicate"
    report.status = new_status
    report.operator_notes = notes

    # Take what the form submitted, whatever the status. This used to blank the
    # CVE for every status but "duplicate", which was a harmless tidy-up while
    # this form was the only thing that could write the field — and became silent
    # data loss the moment the review sheet could too (security.sheet_sync): a PMC
    # rules "valid, and here's the related CVE", the operator opens the report,
    # hits Save Verdict without touching a thing, and the reference is gone,
    # including out of the next export. Guarded on presence rather than read with
    # a default, so a POST that doesn't carry the field can't blank it either.
    # Did the operator *change* the value, or did the form just echo back what was
    # already there? That is the real distinction, and testing field presence got
    # it wrong twice in opposite directions.
    #
    # Blanking unconditionally after the assignment deleted a CVE typed in the same
    # submission ("distinct valid bug, related to CVE-2026-2222" saved with an empty
    # reference). Making it an `elif` on presence then made it dead code, because
    # _security_verdict.html always renders the input — so *every* dashboard POST
    # carries the field, the drop never fired, and a duplicate's CVE stuck to a
    # report just ruled valid and rendered as a badge on the list page. The test
    # covering that branch posted a shape the UI never produces, so the suite was
    # green on a path nothing reached.
    previous_cve = report.matched_cve_id
    submitted_cve = previous_cve
    if "matched_cve_id" in request.POST:
        # Validated with sheet_sync's own pattern, not a looser one: this column
        # has two writers and they must agree about what fits in it. Bounded
        # because the field is CharField(max_length=50) and SQLite doesn't enforce
        # that — a 309-character "CVE" persisted here and would be a DataError,
        # i.e. an unhandled 500 losing the status and notes in the same save(), on
        # the Postgres install DATABASE_URL promises.
        from franktheunicorn.security.sheet_sync import looks_like_cve

        candidate = request.POST["matched_cve_id"].strip()
        if candidate and not looks_like_cve(candidate):
            # Echo what they typed back into the form, unsaved, so fixing the id
            # is one edit rather than retyping the whole ruling.
            report.matched_cve_id = candidate[:50]
            if "fixed_in_branch" in request.POST:
                from franktheunicorn.security.sheet_sync import clean_single_line

                report.fixed_in_branch = clean_single_line(request.POST["fixed_in_branch"])
            return _verdict_refused(
                request,
                report,
                "That doesn't look like a CVE id (CVE-2026-1234) — nothing was saved.",
            )
        submitted_cve = candidate.upper()

    if submitted_cve != previous_cve:
        # The operator said something. Honour it, whatever the status.
        report.matched_cve_id = submitted_cve
    elif was_duplicate and new_status != "duplicate":
        # Untouched, and no longer a duplicate: "actually valid" means the CVE this
        # duplicated no longer describes it.
        report.matched_cve_id = ""
    else:
        report.matched_cve_id = submitted_cve

    # Which branch carries the fix. Cleaned rather than rejected: the characters
    # worth worrying about here — a NUL, a zero-width space carried along by a copy
    # out of a rendered page, a newline from a two-line paste — are ones the operator
    # cannot see, so a 400 tells them nothing, and htmx does not swap a non-2xx body
    # anyway. Same normaliser the importer uses, so the column's two write paths
    # agree about what fits in it. Cleared by submitting it empty, which is how a
    # branch that turned out not to fix it gets taken back off.
    if "fixed_in_branch" in request.POST:
        from franktheunicorn.security.sheet_sync import clean_single_line

        submitted_branch = clean_single_line(request.POST["fixed_in_branch"])
        # Whose answer the field now holds. ``branch_match_applied`` means "the git
        # sweep wrote this", and ``operator_has_ruled`` reads it to decide that a
        # machine tie is not a ruling — so a branch the operator typed over the
        # top of one has to clear the flag, or their own answer keeps not counting
        # and the report stays in every bulk path.
        #
        # Submitting it *empty* deliberately leaves the flag set: that is the
        # documented rejection, and the flag plus an empty field is the only record
        # that the sweep already offered this branch and was told no. See
        # ``branch_scan._apply``, which reads exactly that pair.
        if submitted_branch and submitted_branch != report.branch_match_branch:
            report.branch_match_applied = False
        report.fixed_in_branch = submitted_branch

    # The operator ruled, so the machine's staged suggestion is consumed:
    # leaving it would re-offer an Agree button for a verdict the operator just
    # overrode. A re-triage later would populate it again if wanted.
    if report.auto_triage_status:
        # The ruling is also learning material: whether the operator's verdict
        # matched the staged one is exactly the agree/disagree signal the
        # guidance loop runs on, and most rulings never get a feedback-widget
        # click.
        from franktheunicorn.config.loader import get_operator_config
        from franktheunicorn.security.learning import record_triage_feedback

        record_triage_feedback(
            report,
            report.auto_triage_status.strip() == new_status,
            notes,
            get_operator_config(),
            distill=False,
        )
        report.auto_triage_status = ""
        report.save(update_fields=[*_VERDICT_FIELDS, "auto_triage_status", "updated_at"])
    else:
        report.save(update_fields=[*_VERDICT_FIELDS, "updated_at"])

    return render(request, "dashboard/_security_verdict.html", {"report": report})


def _verdict_refused(request: HttpRequest, report: SecurityReport, error: str) -> HttpResponse:
    """Re-render the verdict panel with *error* and the operator's unsaved input.

    A bare 400 was the old answer, and the form is htmx: htmx 1.9 swaps only 2xx
    and 3xx, and nothing here hooks its error events — so a mistyped CVE meant
    nothing on screen changed, the status and notes from the same submission were
    silently not saved, and the operator moved on believing they had ruled. htmx
    gets a 200 so the panel actually swaps; any other client still gets the 400
    the submission deserves. *report* carries the submitted values in memory only.
    """
    status = 200 if request.headers.get("HX-Request") == "true" else 400
    return render(
        request,
        "dashboard/_security_verdict.html",
        {"report": report, "verdict_error": error},
        status=status,
    )


@require_POST
def security_report_feedback(request: HttpRequest, report_id: int) -> HttpResponse:
    """Record agree/disagree feedback on a triage verdict (htmx).

    Feeds the iterative learning loop: feedback is distilled into
    ``SecurityTriageGuidance``, which future triage prompts pick up via
    ``security.learning.resolve_triage_guidance``.
    """
    report = get_object_or_404(SecurityReport.objects.select_related("project"), pk=report_id)
    agreed = request.POST.get("agreed", "") == "yes"
    comment = request.POST.get("comment", "").strip()

    from franktheunicorn.config.loader import get_operator_config
    from franktheunicorn.security.learning import record_triage_feedback, resolve_triage_guidance

    operator_config = get_operator_config()
    record_triage_feedback(report, agreed, comment, operator_config)
    learned_guidance = resolve_triage_guidance(report.project)

    return render(
        request,
        "dashboard/_security_feedback.html",
        {"report": report, "agreed": agreed, "learned_guidance": learned_guidance},
    )


@require_POST
def security_report_sandbox(request: HttpRequest, report_id: int) -> HttpResponse:
    """Queue a sandbox POC execution for the worker (htmx)."""
    report = get_object_or_404(SecurityReport.objects.select_related("project"), pk=report_id)

    if not _is_sandbox_enabled():
        return HttpResponse(
            '<div class="sandbox-result error-note">Sandbox execution is not enabled.</div>'
        )

    # The web container does not have Docker access; enqueue a WorkerCommand for
    # the worker to pick up. Through security.queue, not objects.create: the
    # in-flight constraint covers every command type, and the worker only sets
    # sandbox_requested when the run *finishes*, so any reload re-offers the
    # button and the second click was an uncaught IntegrityError — a 500 that htmx
    # doesn't swap, so it looked like the click did nothing.
    from franktheunicorn.security.queue import PRIORITY_INTERACTIVE, queue_command

    created = queue_command("run_security_sandbox", report, priority=PRIORITY_INTERACTIVE)
    message = (
        "Sandbox run queued. Reload this page in a few minutes to see the verdict."
        if created
        else "A sandbox run is already queued for this report."
    )
    return HttpResponse(f'<div class="sandbox-result queued-note">{message}</div>')


@require_POST
def security_report_verify(request: HttpRequest, report_id: int) -> HttpResponse:
    """Queue the deep verifier: go and read the code, is this vulnerability real (htmx).

    Not the same question as triage. Triage rules on the report; this puts an agent
    in a checkout of the project — a distinct one, so it can check out release
    branches without disturbing the review pipeline's tree — and has it look, once
    per active branch.

    Queued rather than run in-request for the obvious reason: it is minutes of
    agent time per branch. The gate is reported rather than hidden, because a
    button that silently does nothing when ``verifier.enabled`` is false is the
    exact failure this codebase keeps writing rules about.
    """
    report = get_object_or_404(SecurityReport.objects.select_related("project"), pk=report_id)

    from franktheunicorn.config.loader import get_operator_config
    from franktheunicorn.security.queue import PRIORITY_INTERACTIVE, queue_verification
    from franktheunicorn.security.verifier import resolve_verifier_reviewer

    operator_config = get_operator_config()
    verifier = operator_config.security_triage.verifier
    if not verifier.enabled:
        return render(
            request,
            "dashboard/_security_verify_queued.html",
            {
                "report": report,
                "blocked": (
                    "Verification has been switched off. It defaults on, so something "
                    "set security_triage.verifier.enabled: false in operator.yaml — or "
                    "the file failed to load and took every other setting with it "
                    "(run `manage.py show_config` to tell those apart)."
                ),
            },
        )
    # Checked here rather than left to the worker because it is the one remaining
    # way this can be genuinely unconfigured, and the answer belongs on the page
    # with the button on it. `verifier.enabled` defaults True now, so an install
    # with no agent_cli_reviewers at all would otherwise queue a command whose only
    # output is a line in a log nobody is tailing.
    if resolve_verifier_reviewer(operator_config, verifier) is None:
        have = ", ".join(rc.name for rc in operator_config.agent_cli_reviewers)
        return render(
            request,
            "dashboard/_security_verify_queued.html",
            {
                "report": report,
                "blocked": (
                    f"No agent_cli_reviewers entry named '{verifier.reviewer}', so there "
                    "is no coding-agent CLI to run. "
                    + (
                        f"Configured entries: {have}. Point "
                        "security_triage.verifier.reviewer at one of them."
                        if have
                        else "Add one to operator.yaml — it describes the CLI to invoke "
                        "and, for a remote setup, how to reach the box it runs on."
                    )
                ),
            },
        )
    if report.project is None:
        return render(
            request,
            "dashboard/_security_verify_queued.html",
            {
                "report": report,
                "blocked": (
                    "This report isn't attached to a project, so there's no repository "
                    "to check it against. Set one and try again."
                ),
            },
        )

    created = queue_verification(report, priority=PRIORITY_INTERACTIVE)
    return render(
        request,
        "dashboard/_security_verify_queued.html",
        {"report": report, "created": created, "verifier": verifier},
    )


@require_POST
def security_report_verify_exploit(request: HttpRequest, report_id: int) -> HttpResponse:
    """Queue the exploit verifier: attempt to reproduce the exploit (htmx).

    Sibling of :func:`security_report_verify`. That puts an agent in a checkout
    to read the code and say whether the vulnerability is there; this puts an
    agent in a checkout and asks it to actually reproduce the exploit — set up
    the preconditions, run the PoC, observe. One agent run on the default branch,
    not per-branch. Queued rather than run in-request for the same reason the
    deep verifier is: minutes of agent time.
    """
    report = get_object_or_404(SecurityReport.objects.select_related("project"), pk=report_id)

    from franktheunicorn.config.loader import get_operator_config
    from franktheunicorn.security.queue import PRIORITY_INTERACTIVE, queue_exploit_verification
    from franktheunicorn.security.verifier import resolve_verifier_reviewer

    operator_config = get_operator_config()
    verifier = operator_config.security_triage.verifier
    exploit = operator_config.security_triage.exploit_verify
    if not exploit.enabled:
        return render(
            request,
            "dashboard/_security_verify_queued.html",
            {
                "report": report,
                "blocked": (
                    "Exploit verification has been switched off. It defaults on, so "
                    "something set security_triage.exploit_verify.enabled: false in "
                    "operator.yaml — or the file failed to load and took every other "
                    "setting with it (run `manage.py show_config` to tell those apart)."
                ),
            },
        )
    # Borrows the verifier's reviewer, so the reviewer gate is the same one and
    # the answer belongs on the page with the button on it.
    if resolve_verifier_reviewer(operator_config, verifier) is None:
        have = ", ".join(rc.name for rc in operator_config.agent_cli_reviewers)
        return render(
            request,
            "dashboard/_security_verify_queued.html",
            {
                "report": report,
                "blocked": (
                    f"No agent_cli_reviewers entry named '{verifier.reviewer}', so there "
                    "is no coding-agent CLI to run. "
                    + (
                        f"Configured entries: {have}. Point "
                        "security_triage.verifier.reviewer at one of them."
                        if have
                        else "Add one to operator.yaml — it describes the CLI to invoke "
                        "and, for a remote setup, how to reach the box it runs on."
                    )
                ),
            },
        )
    if report.project is None:
        return render(
            request,
            "dashboard/_security_verify_queued.html",
            {
                "report": report,
                "blocked": (
                    "This report isn't attached to a project, so there's no repository "
                    "to run the exploit against. Set one and try again."
                ),
            },
        )

    created = queue_exploit_verification(report, priority=PRIORITY_INTERACTIVE)
    return render(
        request,
        "dashboard/_security_verify_queued.html",
        {"report": report, "created": created, "exploit": exploit},
    )


@require_POST
def security_report_evaluate_patch(request: HttpRequest, report_id: int) -> HttpResponse:
    """Queue the patch evaluator: is this proposed patch a good change, security aside (htmx).

    Third sibling of :func:`security_report_verify` and
    :func:`security_report_verify_exploit`. This puts a read-only coding agent
    in the checkout on the default branch and asks it whether the patch is a good
    change setting aside whether it fixes a security hole, and drafts a
    JIRA-style ticket for the non-security version of it. Queued rather than run
    in-request for the same reason the siblings are: minutes of agent time.
    """
    report = get_object_or_404(SecurityReport.objects.select_related("project"), pk=report_id)

    from franktheunicorn.config.loader import get_operator_config
    from franktheunicorn.security.queue import PRIORITY_INTERACTIVE, queue_patch_evaluation
    from franktheunicorn.security.verifier import resolve_verifier_reviewer

    operator_config = get_operator_config()
    verifier = operator_config.security_triage.verifier
    patch_eval = operator_config.security_triage.patch_eval
    if not patch_eval.enabled:
        return render(
            request,
            "dashboard/_security_verify_queued.html",
            {
                "report": report,
                "blocked": (
                    "Patch evaluation has been switched off. It defaults on, so "
                    "something set security_triage.patch_eval.enabled: false in "
                    "operator.yaml — or the file failed to load and took every other "
                    "setting with it (run `manage.py show_config` to tell those apart)."
                ),
            },
        )
    # Cheapest-first, matching evaluate_patch's own gate order, so the message
    # the button names is the one the worker will name too.
    if not report.proposed_patch:
        return render(
            request,
            "dashboard/_security_verify_queued.html",
            {
                "report": report,
                "blocked": (
                    "This report has no proposed patch, so there is nothing to "
                    "evaluate. Scanner archives attach one per finding; a paste "
                    "report only has one if you pasted a diff."
                ),
            },
        )
    if report.project is None:
        return render(
            request,
            "dashboard/_security_verify_queued.html",
            {
                "report": report,
                "blocked": (
                    "This report isn't attached to a project, so there's no repository "
                    "to review the patch against. Set one and try again."
                ),
            },
        )
    # Borrows the verifier's reviewer, so the reviewer gate is the same one.
    if resolve_verifier_reviewer(operator_config, verifier) is None:
        have = ", ".join(rc.name for rc in operator_config.agent_cli_reviewers)
        return render(
            request,
            "dashboard/_security_verify_queued.html",
            {
                "report": report,
                "blocked": (
                    f"No agent_cli_reviewers entry named '{verifier.reviewer}', so there "
                    "is no coding-agent CLI to run. "
                    + (
                        f"Configured entries: {have}. Point "
                        "security_triage.verifier.reviewer at one of them."
                        if have
                        else "Add one to operator.yaml — it describes the CLI to invoke "
                        "and, for a remote setup, how to reach the box it runs on."
                    )
                ),
            },
        )

    created = queue_patch_evaluation(report, priority=PRIORITY_INTERACTIVE)
    return render(
        request,
        "dashboard/_security_verify_queued.html",
        {"report": report, "created": created, "patch_eval": patch_eval},
    )


@require_POST
def security_report_mine_hardening(request: HttpRequest, report_id: int) -> HttpResponse:
    """Queue mining ordinary hardening ideas from one CVE report (htmx)."""
    report = get_object_or_404(SecurityReport.objects.select_related("project"), pk=report_id)

    from franktheunicorn.config.loader import get_operator_config
    from franktheunicorn.security.queue import PRIORITY_INTERACTIVE, queue_hardening_mine
    from franktheunicorn.security.verifier import resolve_verifier_reviewer

    operator_config = get_operator_config()
    hardening = operator_config.security_triage.hardening_ideas
    verifier = operator_config.security_triage.verifier
    if not hardening.enabled:
        return render(
            request,
            "dashboard/_security_verify_queued.html",
            {
                "report": report,
                "blocked": (
                    "Hardening-idea mining has been switched off "
                    "(security_triage.hardening_ideas.enabled: false)."
                ),
            },
        )
    if report.hardening_scanned_at is not None:
        return render(
            request,
            "dashboard/_security_verify_queued.html",
            {
                "report": report,
                "blocked": (
                    f"Already mined on {report.hardening_scanned_at:%Y-%m-%d %H:%M} "
                    f"({report.hardening_idea_count} idea"
                    f"{'' if report.hardening_idea_count == 1 else 's'}). "
                    "Clear hardening_scanned_at in the admin to re-run."
                ),
            },
        )
    if not (report.matched_cve_id or report.cve_matches):
        return render(
            request,
            "dashboard/_security_verify_queued.html",
            {
                "report": report,
                "blocked": "This mine is for CVE-carrying reports — match or assign a CVE first.",
            },
        )
    if report.project is None:
        return render(
            request,
            "dashboard/_security_verify_queued.html",
            {
                "report": report,
                "blocked": "No project attached, so there is no repo to read against.",
            },
        )
    if resolve_verifier_reviewer(operator_config, verifier) is None:
        return render(
            request,
            "dashboard/_security_verify_queued.html",
            {
                "report": report,
                "blocked": (
                    f"No agent_cli_reviewers entry named '{verifier.reviewer}' "
                    "to borrow for the mine."
                ),
            },
        )

    created = queue_hardening_mine(report, priority=PRIORITY_INTERACTIVE)
    return render(
        request,
        "dashboard/_security_verify_queued.html",
        {"report": report, "created": created, "hardening_ideas": hardening},
    )


@require_POST
def security_mine_hardening_ideas(request: HttpRequest) -> HttpResponse:
    """Queue the bulk hardening-ideas mine over unscanned CVE reports."""
    from franktheunicorn.config.loader import get_operator_config
    from franktheunicorn.security.hardening_ideas import (
        cve_report_candidates,
        projects_with_cve_candidates,
    )
    from franktheunicorn.security.queue import queue_hardening_sweep
    from franktheunicorn.security.verifier import resolve_verifier_reviewer

    scope = _bulk_scope(request)
    if scope is None:
        return _back_to_security_list(request)
    operator_config = get_operator_config()
    hardening = operator_config.security_triage.hardening_ideas
    if not hardening.enabled:
        messages.error(
            request,
            "Hardening-idea mining is off (security_triage.hardening_ideas.enabled: false).",
        )
        return _back_to_security_list(request)
    if resolve_verifier_reviewer(operator_config, operator_config.security_triage.verifier) is None:
        messages.error(
            request,
            "No coding-agent reviewer is configured for the verifier to borrow — "
            "point security_triage.verifier.reviewer at an agent_cli_reviewers entry.",
        )
        return _back_to_security_list(request)
    if not projects_with_cve_candidates(scope):
        messages.info(
            request,
            f"No unscanned CVE-carrying report{agent_source.scope_suffix(scope)} to mine. "
            "Reports already stamped, without a CVE, or closed/invalid/duplicate are skipped.",
        )
        return _back_to_security_list(request)

    pending = cve_report_candidates(scope).count()
    cap = hardening.max_reports_per_run
    if queue_hardening_sweep(agent_scope=scope):
        messages.success(
            request,
            f"Queued the hardening-ideas mine{agent_source.scope_suffix(scope)}: "
            f"up to {min(pending, cap)} of {pending} unscanned CVE report"
            f"{'' if pending == 1 else 's'} (cap {cap}/press). "
            "Each report is stamped so a re-press picks up the rest. "
            "Ideas land under Hardening Ideas.",
        )
    else:
        messages.info(
            request,
            "A hardening-ideas mine covering these reports is already queued or running.",
        )
    return _back_to_security_list(request)


@require_POST
def security_report_fix(request: HttpRequest, report_id: int) -> HttpResponse:
    """Launch the one-click fix agent (htmx).

    In-request because the launch is one POST to the Cursor API and the
    operator is standing there — the answer (an agent id, or exactly why not)
    is the feedback. The run itself takes minutes on Cursor's infra and nothing
    here waits on it; the branch lands on the fork when it lands.
    """
    report = get_object_or_404(SecurityReport.objects.select_related("project"), pk=report_id)

    from franktheunicorn.config.loader import get_operator_config
    from franktheunicorn.security.fix_agent import FixAgentError, launch_fix_agent

    try:
        launch_fix_agent(report, get_operator_config())
    except FixAgentError as exc:
        return render(
            request,
            "dashboard/_security_fix_status.html",
            {"report": report, "blocked": str(exc)},
        )
    return render(request, "dashboard/_security_fix_status.html", {"report": report})


@require_POST
def security_report_fix_refresh(request: HttpRequest, report_id: int) -> HttpResponse:
    """Ask the Cursor API and the fork where the fix run got to (htmx)."""
    report = get_object_or_404(SecurityReport.objects.select_related("project"), pk=report_id)

    from franktheunicorn.config.loader import get_operator_config
    from franktheunicorn.security.fix_agent import refresh_fix_status

    note = refresh_fix_status(report, get_operator_config())
    return render(request, "dashboard/_security_fix_status.html", {"report": report, "note": note})


@require_POST
def security_match_branches(request: HttpRequest) -> HttpResponse:
    """Queue the git sweep that ties a fix branch to every report lacking one.

    Fetches origin and matches CVE ids, scanner finding ids and cited paths
    against every recently-touched branch. Git only — no agent, no model — but
    slow: a fetch plus two ``git log`` calls per branch per project, and there
    can be a few hundred branches. So it is a worker command at bulk priority
    rather than in-request work, and the flash says where to watch for it.
    """
    from franktheunicorn.config.loader import get_operator_config
    from franktheunicorn.security.branch_scan import projects_with_open_reports
    from franktheunicorn.security.queue import queue_branch_sweep

    scope = _bulk_scope(request)
    if scope is None:
        return _back_to_security_list(request)
    reason = _branch_sweep_gate_reason(get_operator_config())
    if reason:
        messages.error(request, reason)
        return _back_to_security_list(request)
    if not projects_with_open_reports(scope):
        messages.info(
            request,
            f"No open report{agent_source.scope_suffix(scope)} is attached to a project, so "
            "there is no repo to look at. A report needs a project before either git sweep "
            "can run.",
        )
        return _back_to_security_list(request)

    if queue_branch_sweep("match_security_branches", agent_scope=scope):
        messages.success(
            request,
            f"Queued the branch sweep{agent_source.scope_suffix(scope)}: frank will fetch "
            "origin and look for the branch "
            "carrying each report's fix. Slow — a few hundred branches per project — and "
            "it runs at bulk priority, so it waits behind nothing but other bulk work. "
            "Confident matches are recorded as the fix branch; the rest show as "
            "suggestions on the reports.",
        )
    else:
        messages.info(
            request, "A branch sweep covering these reports is already queued or running."
        )
    return _back_to_security_list(request)


@require_POST
def security_scan_fixed(request: HttpRequest) -> HttpResponse:
    """Queue the git sweep that reverse-applies proposed patches to find fixed reports.

    The cheap, definitive sibling of :func:`security_recheck_fixed`: where that
    one pays a cloud agent to read a month of commits and form an opinion,
    ``git apply --check -R`` succeeds only when the patch's change is already in
    the tree. It only works on reports that shipped a patch, and the flash says
    so rather than reporting a silent zero.
    """
    from franktheunicorn.config.loader import get_operator_config
    from franktheunicorn.security.branch_scan import projects_with_open_reports
    from franktheunicorn.security.queue import queue_branch_sweep

    scope = _bulk_scope(request)
    if scope is None:
        return _back_to_security_list(request)
    reason = _branch_sweep_gate_reason(get_operator_config())
    if reason:
        messages.error(request, reason)
        return _back_to_security_list(request)
    if not projects_with_open_reports(scope):
        # Asked first and separately: the count below also requires a project, so
        # a backlog of pasted reports that all carry patches and none of which has
        # a project produced "no report carries a proposed patch" — a false reason,
        # pointing at a sibling button that cannot run for the same unmentioned
        # one. The other sweep's button already diagnoses this correctly.
        messages.info(
            request,
            f"No open report{agent_source.scope_suffix(scope)} is attached to a project, so "
            "there is no repo to look at. A report needs a project before either git sweep "
            "can run.",
        )
        return _back_to_security_list(request)
    patchable = (
        SecurityReport.objects.filter(project__isnull=False, status__in=("new", "valid"))
        .filter(fixed_in_branch="")
        .filter(agent_source.scope_q(scope))
        .exclude(proposed_patch="")
        .count()
    )
    if not patchable:
        messages.info(
            request,
            f"No open report{agent_source.scope_suffix(scope)} carries a proposed patch, "
            "and reverse-applying one is the "
            "whole trick here. Use “Check Untriaged vs Recent Changes” for reports "
            "without a patch — that one reads commits with a cloud agent.",
        )
        return _back_to_security_list(request)

    if queue_branch_sweep("scan_security_fixed", agent_scope=scope):
        messages.success(
            request,
            f"Queued the already-fixed sweep over {patchable} report(s) with a proposed "
            f"patch{agent_source.scope_suffix(scope)}. It fetches origin and reverse-applies each patch, which is proof "
            "rather than a guess — but it is a checkout per branch, so give it a while.",
        )
    else:
        messages.info(
            request, "An already-fixed sweep covering these reports is already queued or running."
        )
    return _back_to_security_list(request)


@require_POST
def security_close_addressed(request: HttpRequest) -> HttpResponse:
    """Move reports the checks ruled fixed into the closed archive.

    The last step after the checks: "Check Fixed (git)" reverse-applies each
    patch and writes ``recheck_status="likely-fixed"``, "Check Fixes Landed"
    walks ancestry and writes ``fix_landed_status="merged"``/``"released"``.
    This button reads those verdicts and closes the reports that have them —
    a single SQL pass, no git, no agent, so it runs in-request like the other
    bulk DB-only buttons.

    Only reports that still owe a fix can close: ``new``, ``triaging``,
    ``valid`` and ``defense-in-depth``. Reports already ruled no-fix
    (``invalid``, ``expected-behavior``, ``duplicate``, ``info-only``) keep
    that verdict — "closed" means was real and is done, not "was never real".
    Pending worker commands are cancelled first so a queued triage or verify
    doesn't burn an agent run on a report that just left the queue.
    """
    scope = _bulk_scope(request)
    if scope is None:
        return _back_to_security_list(request)

    addressed = (
        SecurityReport.objects.exclude(status__in=SecurityReport.NO_FIX_OWED_STATUSES)
        .filter(agent_source.scope_q(scope))
        .filter(Q(recheck_status="likely-fixed") | Q(fix_landed_status__in=("merged", "released")))
    )
    report_ids = list(addressed.values_list("pk", flat=True))
    total = len(report_ids)
    if not total:
        messages.info(
            request,
            f"No open report{agent_source.scope_suffix(scope)} has a fix-landed or "
            "likely-fixed verdict yet. Run “Check Fixed (git)” or “Check Fixes Landed” "
            "first — this button closes what those checks already found.",
        )
        return _back_to_security_list(request)

    from franktheunicorn.security.queue import cancel_pending_for_reports

    with transaction.atomic():
        cancelled = cancel_pending_for_reports(report_ids)
        addressed.update(status="closed")
    note = f" (cancelled {cancelled} queued job(s))" if cancelled else ""
    messages.success(
        request,
        f"Closed {total} report(s) the checks ruled fixed{note}. They are now on the "
        "Closed tab — re-open one from its detail page if a check was wrong.",
    )
    logger.info(
        "Closed %d addressed security report(s); cancelled %d pending command(s)", total, cancelled
    )
    return _back_to_security_list(request)


@require_POST
def security_check_fix_landed(request: HttpRequest, report_id: int) -> HttpResponse:
    """Queue the git ancestry check for one report's fix branch (htmx).

    The detail page's "Check if landed" button. Queued rather than run
    in-request because the fetch alone is seconds and the merge-base walk is
    per branch; the verdict lands on the row and the operator reloads. The
    gate is reported rather than hidden, same as the verifier's button.
    """
    report = get_object_or_404(SecurityReport.objects.select_related("project"), pk=report_id)

    from franktheunicorn.config.loader import get_operator_config
    from franktheunicorn.security.queue import queue_fix_landed

    reason = _branch_sweep_gate_reason(get_operator_config())
    if reason:
        return render(
            request, "dashboard/_security_fix_landed.html", {"report": report, "blocked": reason}
        )
    if report.project is None:
        return render(
            request,
            "dashboard/_security_fix_landed.html",
            {
                "report": report,
                "blocked": (
                    "This report isn't attached to a project, so there's no repository "
                    "to check it against. Set one and try again."
                ),
            },
        )
    created = queue_fix_landed(report)
    return render(
        request, "dashboard/_security_fix_landed.html", {"report": report, "created": created}
    )


@require_POST
def security_check_fixes_landed(request: HttpRequest) -> HttpResponse:
    """Queue the sweep: did the branches the backlog knows about land upstream?

    Git only — a fetch plus ancestry and tag checks per report — so cents, not
    dollars, but slow enough to be a worker command at bulk priority like the
    other sweeps. Reports git can't prove either way come back indeterminate,
    which is what the cloud-agent fallback button below is for.
    """
    from franktheunicorn.config.loader import get_operator_config
    from franktheunicorn.security.branch_scan import projects_with_open_reports
    from franktheunicorn.security.queue import queue_branch_sweep

    scope = _bulk_scope(request)
    if scope is None:
        return _back_to_security_list(request)
    reason = _branch_sweep_gate_reason(get_operator_config())
    if reason:
        messages.error(request, reason)
        return _back_to_security_list(request)
    if not projects_with_open_reports(scope):
        messages.info(
            request,
            f"No open report{agent_source.scope_suffix(scope)} is attached to a project, so "
            "there is no repo to look at. A report needs a project before any git sweep "
            "can run.",
        )
        return _back_to_security_list(request)
    checkable = (
        SecurityReport.objects.filter(project__isnull=False)
        .filter(agent_source.scope_q(scope))
        .exclude(status__in=SecurityReport.NO_FIX_OWED_STATUSES)
        .filter(Q(fix_branch__gt="") | Q(fix_branch_sha__gt="") | Q(fixed_in_branch__gt=""))
        .exclude(fix_landed_status="released")
        .count()
    )
    if not checkable:
        messages.info(
            request,
            f"No open report{agent_source.scope_suffix(scope)} carries a fix branch to "
            "check — the “Find Fix Branches” "
            "sweep is the one that records them.",
        )
        return _back_to_security_list(request)

    if queue_branch_sweep("check_fixes_landed", agent_scope=scope):
        messages.success(
            request,
            f"Queued the fix-landed check over {checkable} report(s) with a fix branch"
            f"{agent_source.scope_suffix(scope)}. "
            "It fetches origin and tests each branch's tip against master, the release "
            "lines and the release tags — proof, not a guess. Verdicts land on the "
            "reports; the ones git can't prove come back indeterminate.",
        )
    else:
        messages.info(
            request, "A fix-landed check covering these reports is already queued or running."
        )
    return _back_to_security_list(request)


@require_POST
def security_check_cve_fixes_landed(request: HttpRequest) -> HttpResponse:
    """Queue the combined CVE sweep: tie CVE-named branches, then test ancestry.

    One press for "have fixes landed for everything with a CVE". The match half
    runs first because its strongest signal is the report's CVE id in a branch
    name — a CVE-carrying report with no recorded branch gets one there, and
    the landed half then has a ref to test. Both halves are git-only worker
    work at bulk priority.
    """
    from franktheunicorn.config.loader import get_operator_config
    from franktheunicorn.security.branch_scan import projects_with_open_reports
    from franktheunicorn.security.queue import queue_branch_sweep

    scope = _bulk_scope(request)
    if scope is None:
        return _back_to_security_list(request)
    reason = _branch_sweep_gate_reason(get_operator_config())
    if reason:
        messages.error(request, reason)
        return _back_to_security_list(request)
    if not projects_with_open_reports(scope):
        messages.info(
            request,
            f"No open report{agent_source.scope_suffix(scope)} is attached to a project, so "
            "there is no repo to look at. A report needs a project before any git sweep "
            "can run.",
        )
        return _back_to_security_list(request)
    with_cve = (
        SecurityReport.objects.exclude(status__in=SecurityReport.NO_FIX_OWED_STATUSES)
        .filter(matched_cve_id__gt="")
        .filter(agent_source.scope_q(scope))
        .count()
    )
    if not with_cve:
        messages.info(
            request,
            f"No open report{agent_source.scope_suffix(scope)} has a CVE id assigned, and "
            "tying CVE-named branches is "
            "this sweep's starting point. The plain “Check Fixes Landed (git)” button "
            "covers reports that already have a branch.",
        )
        return _back_to_security_list(request)

    if queue_branch_sweep("check_cve_fixes_landed", agent_scope=scope):
        messages.success(
            request,
            f"Queued the CVE fix check ({with_cve} open report(s) carry a CVE"
            f"{agent_source.scope_suffix(scope)}). It "
            "fetches origin, ties CVE-named branches to reports that lack one, then "
            "tests every recorded branch against master, the release lines and the "
            "release tags. Slow — a branch walk plus ancestry checks per project — "
            "and it runs at bulk priority.",
        )
    else:
        messages.info(
            request, "A CVE fix check covering these reports is already queued or running."
        )
    return _back_to_security_list(request)


@dataclass(frozen=True)
class _LiveRun:
    """One launched cloud-agent run, as much of it as a press needs to know."""

    pk: int
    agent_scope: str
    chunk_index: int


def _live_runs_by_project(live: QuerySet[SecurityRecheckRun]) -> dict[int, list[_LiveRun]]:
    """The launched, not-stale runs of one kind, grouped by project."""
    grouped: dict[int, list[_LiveRun]] = {}
    for pk, project_id, scope, chunk in live.values_list(
        "pk", "project_id", "agent_scope", "chunk_index"
    ):
        grouped.setdefault(project_id, []).append(_LiveRun(pk, scope, chunk))
    return grouped


def _left_to_launch(
    reports: list[SecurityReport], live: list[_LiveRun], scope: str
) -> tuple[list[SecurityReport], int, str]:
    """What a scoped cloud-agent press still has to launch for one project.

    Returns ``(reports, chunk_start, blocked)``; *blocked* non-empty means launch
    nothing and say that. A live run over a scope that covers this press's answers
    it — a second run would ask the same question twice at full price. One over a
    narrower scope does not: before runs recorded their scope, a run over one
    agent's reports read as "already running" to a press over everything, and the
    rest of that project's reports were in nobody's prompt. So the press launches
    exactly the reports no live run was asked about, in chunks numbered after the
    live ones, and the (project, kind, chunk) constraint still arbitrates two
    presses racing for the same slot.
    """
    if not live:
        return reports, 0, ""
    running = sorted({run.agent_scope for run in live})
    labels = " and ".join(agent_source.scope_label(s) for s in running)
    if any(agent_source.scope_covers(s, scope) for s in running):
        return [], 0, f"a run over {labels} is already running and covers these reports"
    left = [
        report
        for report in reports
        if not any(agent_source.matches(s, report.source_agent) for s in running)
    ]
    if not left:
        return [], 0, f"the run(s) already going over {labels} cover every report here"
    return left, max(run.chunk_index for run in live) + 1, ""


@require_POST
def security_fix_landed_recheck(request: HttpRequest) -> HttpResponse:
    """Launch the cloud-agent fallback for the reports git couldn't settle (bulk).

    One agent per project over the indeterminate set — the ones whose fix
    branch isn't on origin, or whose recorded location is a mainline branch
    name there is no topic ref to test. Real money, so it is a separate button
    from the git sweep rather than an automatic follow-on.
    """
    from franktheunicorn.config.loader import get_operator_config
    from franktheunicorn.security.fix_agent import FixAgentError, cursor_api_key
    from franktheunicorn.security.queue import PRIORITY_INTERACTIVE, queue_recheck_poll
    from franktheunicorn.security.recheck import fix_landed_candidates, launch_fix_landed_recheck

    scope = _bulk_scope(request)
    if scope is None:
        return _back_to_security_list(request)
    operator_config = get_operator_config()
    config = operator_config.security_triage.fix_agent
    if not config.enabled:
        messages.error(
            request,
            "The fix agent is switched off (security_triage.fix_agent.enabled: false "
            "in operator.yaml), and the fix-landed fallback rides on it.",
        )
        return _back_to_security_list(request)
    if not cursor_api_key(config):
        messages.error(
            request,
            f"This needs a Cursor API key — set {config.api_key_env} in the environment.",
        )
        return _back_to_security_list(request)

    grouped = fix_landed_candidates(scope)
    if not grouped:
        messages.info(
            request,
            "No report is waiting on this — the fallback covers reports whose git "
            f"fix-landed check came back indeterminate, and there are none"
            f"{agent_source.scope_suffix(scope)}.",
        )
        return _back_to_security_list(request)

    # Same stale-run rule as the recheck button, scoped to this kind.
    stale_before = timezone.now() - timedelta(seconds=config.recheck_timeout_seconds)
    launched_runs = SecurityRecheckRun.objects.filter(
        status="launched", kind=SecurityRecheckRun.KIND_FIX_LANDED
    )
    stale = launched_runs.filter(created_at__lt=stale_before)
    if stale.exists():
        stale.update(
            status="error",
            detail="the poll never finished it — marked stale by a later press",
            updated_at=timezone.now(),
        )
    live_by_project = _live_runs_by_project(launched_runs.filter(created_at__gte=stale_before))
    launched = 0
    covered = 0
    needs_poll = False
    failures: list[str] = []
    for project, all_reports in grouped.items():
        live = live_by_project.get(project.pk, [])
        reports, chunk_start, blocked = _left_to_launch(all_reports, live, scope)
        if blocked:
            failures.append(f"{project.full_name}: {blocked}")
            continue
        try:
            launch_fix_landed_recheck(
                project,
                reports,
                operator_config,
                agent_scope=scope,
                chunk_start=chunk_start,
            )
        except FixAgentError as exc:
            # This press's chunks only: a run that was already live is not
            # something this press launched.
            partial = SecurityRecheckRun.objects.filter(
                project=project, kind=SecurityRecheckRun.KIND_FIX_LANDED, status="launched"
            ).exclude(pk__in=[run.pk for run in live])
            if partial.exists():
                needs_poll = True
                failures.append(
                    f"{project.full_name}: {exc} — {partial.count()} chunk(s) did "
                    "launch and will be polled"
                )
            else:
                failures.append(f"{project.full_name}: {exc}")
        else:
            launched += 1
            covered += len(reports)
    if launched or needs_poll or launched_runs.exists():
        queue_recheck_poll(priority=PRIORITY_INTERACTIVE)
    if launched:
        messages.success(
            request,
            f"Fix-landed agent launched for {launched} project(s) covering {covered} "
            f"report(s){agent_source.scope_suffix(scope)} — verdicts land on the reports "
            "as the runs finish. The agent's "
            "answer is a pointer; git's ancestry check is the proof.",
        )
    for failure in failures:
        messages.error(request, f"Fix-landed check not launched for {failure}.")
    return _back_to_security_list(request)


@require_POST
def security_recheck_fixed(request: HttpRequest) -> HttpResponse:
    """Launch the batch "did recent commits fix these?" recheck (bulk).

    One cloud agent per project over the untriaged backlog; the launches are
    one POST each and happen here, and the waiting is queued for the worker —
    a recheck run is minutes, which is worker time, not request time.
    """
    from franktheunicorn.config.loader import get_operator_config
    from franktheunicorn.security.fix_agent import FixAgentError, cursor_api_key
    from franktheunicorn.security.queue import PRIORITY_INTERACTIVE, queue_recheck_poll
    from franktheunicorn.security.recheck import launch_recheck, untriaged_by_project

    scope = _bulk_scope(request)
    if scope is None:
        return _back_to_security_list(request)
    operator_config = get_operator_config()
    config = operator_config.security_triage.fix_agent
    if not config.enabled:
        messages.error(
            request,
            "The fix agent is switched off (security_triage.fix_agent.enabled: false "
            "in operator.yaml), and the recheck rides on it.",
        )
        return _back_to_security_list(request)
    if not cursor_api_key(config):
        messages.error(
            request,
            f"Recheck needs a Cursor API key — set {config.api_key_env} in the environment.",
        )
        return _back_to_security_list(request)

    grouped = untriaged_by_project(scope)
    if not grouped:
        messages.info(
            request,
            f"No untriaged reports with a project to check{agent_source.scope_suffix(scope)}.",
        )
        return _back_to_security_list(request)

    # A launched run older than the poll's own timeout outlived its poll
    # without being marked — the worker died or the command was lost. It is
    # not coming back, and leaving it "launched" would block the button for
    # that project forever.
    stale_before = timezone.now() - timedelta(seconds=config.recheck_timeout_seconds)
    launched_runs = SecurityRecheckRun.objects.filter(status="launched")
    stale = launched_runs.filter(created_at__lt=stale_before)
    if stale.exists():
        stale.update(
            status="error",
            detail="the poll never finished it — marked stale by a later recheck press",
            updated_at=timezone.now(),
        )
    # Scoped to this button's kind: a fix-landed run in flight says nothing
    # about whether a month-of-commits recheck should launch, or vice versa.
    live_by_project = _live_runs_by_project(
        launched_runs.filter(created_at__gte=stale_before, kind=SecurityRecheckRun.KIND_RECHECK)
    )
    launched = 0
    covered = 0
    needs_poll = False
    failures: list[str] = []
    for project, all_reports in grouped.items():
        live = live_by_project.get(project.pk, [])
        reports, chunk_start, blocked = _left_to_launch(all_reports, live, scope)
        if blocked:
            failures.append(f"{project.full_name}: {blocked}")
            continue
        try:
            launch_recheck(
                project, reports, operator_config, agent_scope=scope, chunk_start=chunk_start
            )
        except FixAgentError as exc:
            # A mid-loop failure can leave earlier chunks launched and billing;
            # those runs still need their poll, and the message shouldn't claim
            # nothing happened. This press's chunks only, of this kind — a run
            # already live, or one of another kind, is not something it launched.
            partial = SecurityRecheckRun.objects.filter(
                project=project, kind=SecurityRecheckRun.KIND_RECHECK, status="launched"
            ).exclude(pk__in=[run.pk for run in live])
            if partial.exists():
                needs_poll = True
                failures.append(
                    f"{project.full_name}: {exc} — {partial.count()} chunk(s) did "
                    "launch and will be polled"
                )
            else:
                failures.append(f"{project.full_name}: {exc}")
        else:
            launched += 1
            covered += len(reports)
    # Any live run needs a poll, not just one this press started. A run whose
    # poll command died — worker restart, budget spent — was otherwise never
    # asked about again: it stayed launched, this branch declined to queue
    # anything because `launched` was 0, and the stale sweep above eventually
    # binned it. Its verdicts were paid for and thrown away every time.
    if launched or needs_poll or SecurityRecheckRun.objects.filter(status="launched").exists():
        queue_recheck_poll(priority=PRIORITY_INTERACTIVE)
    if launched:
        messages.success(
            request,
            f"Recheck launched for {launched} project(s) covering {covered} report(s)"
            f"{agent_source.scope_suffix(scope)} — verdicts land on the reports as the "
            "runs finish.",
        )
    for failure in failures:
        messages.error(request, f"Recheck not launched for {failure}.")
    return _back_to_security_list(request)


@require_POST
def security_check_valid_fixed(request: HttpRequest) -> HttpResponse:
    """Fan out one cloud agent per triaged-real report: is it fixed yet?

    The per-report sibling of :func:`security_recheck_fixed`: that one batches
    the untriaged backlog into one agent per project, this one spends one cheap
    agent run on each report the operator has already ruled valid. The launches
    are one POST each and happen here; the waiting is the same
    ``poll_security_rechecks`` worker command the other rechecks ride on.
    """
    from franktheunicorn.config.loader import get_operator_config
    from franktheunicorn.security.fix_agent import FixAgentError, cursor_api_key
    from franktheunicorn.security.queue import PRIORITY_INTERACTIVE, queue_recheck_poll
    from franktheunicorn.security.recheck import (
        MAX_VALID_CHECK_LAUNCHES,
        launch_valid_check,
        valid_reports,
    )

    scope = _bulk_scope(request)
    if scope is None:
        return _back_to_security_list(request)
    operator_config = get_operator_config()
    config = operator_config.security_triage.fix_agent
    if not config.enabled:
        messages.error(
            request,
            "The fix agent is switched off (security_triage.fix_agent.enabled: false "
            "in operator.yaml), and the valid-report check rides on it.",
        )
        return _back_to_security_list(request)
    if not cursor_api_key(config):
        messages.error(
            request,
            f"The valid-report check needs a Cursor API key — set {config.api_key_env} "
            "in the environment.",
        )
        return _back_to_security_list(request)

    reports = valid_reports(scope)
    if not reports:
        messages.info(
            request, f"No valid reports with a project to check{agent_source.scope_suffix(scope)}."
        )
        return _back_to_security_list(request)

    # Same stale-run rule as the other recheck buttons: a launched run older
    # than the poll's own timeout is not coming back, and leaving it
    # "launched" would block that report's slot forever.
    stale_before = timezone.now() - timedelta(seconds=config.recheck_timeout_seconds)
    launched_runs = SecurityRecheckRun.objects.filter(status="launched")
    stale = launched_runs.filter(created_at__lt=stale_before)
    if stale.exists():
        stale.update(
            status="error",
            detail="the poll never finished it — marked stale by a later recheck press",
            updated_at=timezone.now(),
        )
    # In-flight is per report here: chunk_index carries the report pk.
    in_flight = set(
        launched_runs.filter(
            created_at__gte=stale_before, kind=SecurityRecheckRun.KIND_VALID_CHECK
        ).values_list("chunk_index", flat=True)
    )
    launched = 0
    skipped = 0
    failures: list[str] = []
    for report in reports:
        if report.pk in in_flight:
            # The running agent is already answering this report; a second run
            # would answer the same question twice at full price.
            skipped += 1
            continue
        if launched + len(failures) >= MAX_VALID_CHECK_LAUNCHES:
            # One press is capped on *attempts*, not successes: these POSTs
            # happen in this request, and a revoked key or a Cursor outage
            # fails every one of them — counting only successes would walk the
            # whole backlog issuing failed POSTs and one flash message each.
            # valid_reports() puts never-checked reports first, so the next
            # press picks up where this one stopped.
            break
        try:
            launch_valid_check(report, operator_config)
        except FixAgentError as exc:
            failures.append(f"#{report.pk}: {exc}")
        else:
            launched += 1
    remaining = len(reports) - skipped - launched - len(failures)
    # Any live run needs the poll, not just the ones this press started — an
    # orphaned run's verdicts were paid for and should not be thrown away.
    if launched or SecurityRecheckRun.objects.filter(status="launched").exists():
        queue_recheck_poll(priority=PRIORITY_INTERACTIVE)
    if launched:
        messages.success(
            request,
            f"Launched {launched} agent(s), one per valid report"
            f"{agent_source.scope_suffix(scope)} — verdicts land on the reports as the "
            "runs finish.",
        )
    if skipped:
        messages.info(request, f"{skipped} report(s) already have a check running.")
    if remaining > 0:
        # Never silently: the cap is the difference between "the backlog is
        # checked" and "the first 25 of it are".
        messages.info(
            request,
            f"Stopped at {MAX_VALID_CHECK_LAUNCHES} launch attempts — {remaining} valid "
            "report(s) not checked this press. Press again to carry on; the "
            "never-checked ones go first.",
        )
    if failures:
        # One message, however many failed: they share a cause (key, quota,
        # Cursor itself) far more often than not, and N flashes in the session
        # cookie is its own problem.
        shown = "; ".join(failures[:5])
        more = f" (+{len(failures) - 5} more)" if len(failures) > 5 else ""
        messages.error(request, f"Valid-check not launched for {shown}{more}.")
    return _back_to_security_list(request)


@require_POST
def security_reverify(request: HttpRequest) -> HttpResponse:
    """Confirm / re-verify open reports against the code (bulk, scoped).

    The question to ask of another agent's findings before anyone spends time on
    them — is the hole actually in this code? — and the one worth asking again of
    any report once the code has moved. Triage judges the *report*; this reads
    the *repository*, so it is the check that catches the commonest failure of
    machine-written findings: a cited file or function that isn't there, or a
    patch that doesn't apply to anything.

    Two depths, picked beside the button:

    * ``git`` queues the version map for every candidate — ``git ls-tree`` of the
      cited files and ``git apply --check`` of the proposed patch on each active
      release branch. No agent, so no cap.
    * ``agent`` does that and also queues the deep verifier (a coding agent in a
      checkout, once per active branch), least recently sent first, keeping at most
      ``MAX_BULK_VERIFY`` verifications queued or running at once.

    The cap counts what is already outstanding, not what this press sends. A
    per-press cap bounded nothing: a press moved its 25 to the back of the order,
    so the next press — the flash said "press again" — found 25 different reports
    with nothing in flight, and three quick presses were 75 reports times every
    active branch of coding-agent runs. Both depths are worker commands through
    the one queue, so a report already queued is never queued twice. Skips what
    :func:`reverify_candidates` skips, and the flash says how many and why.
    """
    from franktheunicorn.config.loader import get_operator_config
    from franktheunicorn.security.queue import (
        PRIORITY_BULK,
        in_flight_statuses,
        queue_verification,
        queue_version_map,
        verifier_gate_reason,
    )
    from franktheunicorn.security.verifier import MAX_BULK_VERIFY, reverify_candidates

    scope = _bulk_scope(request)
    if scope is None:
        return _back_to_security_list(request)
    depth = request.POST.get("depth", "git")
    if depth not in ("git", "agent"):
        messages.error(request, f"Unknown verification depth {depth!r} — nothing was queued.")
        return _back_to_security_list(request)

    # Both depths share the verifier's checkout, so they share its gate — asked
    # here so a press that can't work says why on the page.
    reason = verifier_gate_reason(get_operator_config())
    if reason:
        messages.error(request, f"Can't verify against the code: {reason}.")
        return _back_to_security_list(request)

    candidates = list(reverify_candidates(scope))
    suffix = agent_source.scope_suffix(scope)
    if not candidates:
        messages.info(
            request,
            f"Nothing to verify{suffix}: no open report with a project and no confirmed "
            "fix branch. Reports ruled invalid, expected or duplicate are never re-verified, "
            "and one with no project has no repo to read.",
        )
        return _back_to_security_list(request)

    # Bulk priority even though a person pressed it: this is many commands, and
    # the interactive lane exists so a single click doesn't wait behind them.
    mapped = sum(queue_version_map(report, priority=PRIORITY_BULK) for report in candidates)
    parts = [f"{mapped} queued for the git check (cited files + patch, every active branch)"]
    if len(candidates) > mapped:
        parts.append(f"{len(candidates) - mapped} already had one in flight")

    remaining = 0
    outstanding = 0
    if depth == "agent":
        # Every verification in the queue counts, whichever scope or button queued
        # it: the cap bounds agent spend, and that queue is shared.
        in_flight_ids = set(
            WorkerCommand.objects.filter(
                command="verify_security_report", status__in=in_flight_statuses()
            ).values_list("security_report_id", flat=True)
        )
        outstanding = len(in_flight_ids)
        idle = [report for report in candidates if report.pk not in in_flight_ids]
        batch = idle[: max(0, MAX_BULK_VERIFY - outstanding)]
        verified = sum(queue_verification(report, priority=PRIORITY_BULK) for report in batch)
        parts.append(f"{verified} sent to the coding agent")
        busy = (len(candidates) - len(idle)) + (len(batch) - verified)
        if busy:
            parts.append(f"{busy} already being verified")
        remaining = len(idle) - len(batch)

    messages.success(request, f"Confirm / re-verify{suffix}: " + ", ".join(parts) + ".")
    if remaining > 0:
        # Never silently: the cap is the difference between "the backlog is being
        # verified" and "the first 25 of it are".
        messages.info(
            request,
            f"The coding agent takes at most {MAX_BULK_VERIFY} verifications at a time "
            f"and had {outstanding} queued or running — {remaining} more not sent. Press "
            "again once those finish; least recently verified go first.",
        )
    logger.info(
        "Bulk re-verify (agent scope %s, depth %s): %d candidate(s), %d version map(s) "
        "queued, %d left for a later press",
        scope,
        depth,
        len(candidates),
        mapped,
        remaining,
    )
    return _back_to_security_list(request)


def _git_scan_blocker(report: SecurityReport, what: str, needs: str) -> str:
    """Why a git-only scan of *report* can't run, or "" if it can.

    Shared by version mapping and introduction dating: both want the verifier's
    checkout and neither wants an agent, so both are stopped by exactly the same
    three things. *what* names the feature and *needs* what the checkout is for,
    since a message that doesn't say which button you pressed is no better than
    a silent no-op.
    """
    from franktheunicorn.config.loader import get_operator_config
    from franktheunicorn.security.verifier import resolve_verifier_reviewer

    operator_config = get_operator_config()
    verifier = operator_config.security_triage.verifier
    if not verifier.enabled:
        return (
            f"{what} has been switched off with the rest of verification. "
            "security_triage.verifier.enabled is false in operator.yaml."
        )
    if resolve_verifier_reviewer(operator_config, verifier) is None:
        have = ", ".join(rc.name for rc in operator_config.agent_cli_reviewers)
        return (
            f"No agent_cli_reviewers entry named '{verifier.reviewer}', so there is no "
            f"checkout to {needs}. "
            + (f"Configured entries: {have}." if have else "Add one to operator.yaml.")
        )
    if report.project is None:
        return (
            "This report isn't attached to a project, so there's no repository to "
            f"{needs}. Set one and try again."
        )
    return ""


@require_POST
def security_report_map_versions(request: HttpRequest, report_id: int) -> HttpResponse:
    """Queue cheap version mapping: cited files vs every active release branch (htmx).

    Not the deep verifier. Git ls-tree only, no agent, no branch count cap. The box
    you want on a 143-report archive.
    """
    report = get_object_or_404(SecurityReport.objects.select_related("project"), pk=report_id)

    from franktheunicorn.security.queue import PRIORITY_INTERACTIVE, queue_version_map

    blocked = _git_scan_blocker(report, "Version mapping", "list branches in")
    if blocked:
        return render(
            request,
            "dashboard/_security_version_map_queued.html",
            {"report": report, "blocked": blocked},
        )

    created = queue_version_map(report, priority=PRIORITY_INTERACTIVE)
    return render(
        request,
        "dashboard/_security_version_map_queued.html",
        {"report": report, "created": created},
    )


@require_POST
def security_report_find_introduction(request: HttpRequest, report_id: int) -> HttpResponse:
    """Queue git-history dating: which commit introduced this, which releases have it.

    The other half of the version question. Version mapping asks whether the cited
    files are *present* on a branch; this asks when the vulnerable code arrived and
    which released tags contain that commit — which is the answer a maintainer
    actually publishes. Git only, no agent.
    """
    report = get_object_or_404(SecurityReport.objects.select_related("project"), pk=report_id)

    from franktheunicorn.security.queue import PRIORITY_INTERACTIVE, queue_introduction_scan

    blocked = _git_scan_blocker(report, "Introduction dating", "search history in")
    if blocked:
        return render(
            request,
            "dashboard/_security_introduction_queued.html",
            {"report": report, "blocked": blocked},
        )

    created = queue_introduction_scan(report, priority=PRIORITY_INTERACTIVE)
    return render(
        request,
        "dashboard/_security_introduction_queued.html",
        {"report": report, "created": created},
    )


@require_POST
def security_report_cve_check(request: HttpRequest, report_id: int) -> HttpResponse:
    """Trigger CVE lookup (htmx)."""
    report = get_object_or_404(SecurityReport, pk=report_id)

    try:
        from franktheunicorn.config.loader import get_operator_config

        operator_config = get_operator_config()

        # Not gated on security_triage.enabled, for the reason spelled out in
        # security.queue.queue_triage_on_request: it defaults False and the
        # example operator.yaml ships the whole block commented out, so on the
        # install our own docs produce this button became a permanent no-op
        # pointing at a key that isn't in the operator's file — while the page it
        # sits on, the paste form and Run LLM Triage all worked. One NVD lookup
        # for the report you're looking at is the click, not automatic behaviour.
        # nvd_api_key_env is optional and search_cves works without it.
        keyword = report.parsed_component or report.title
        if not keyword:
            return HttpResponse('<div class="cve-result">No component or title to search.</div>')

        from franktheunicorn.security.cve_lookup import search_cves

        api_key_env = operator_config.security_triage.nvd_api_key_env
        matches = search_cves(keyword, api_key_env=api_key_env)
        report.cve_matches = [m.to_dict() for m in matches]
        report.save(update_fields=["cve_matches", "updated_at"])
    except Exception:
        logger.exception("CVE check failed for report %d", report.pk)
        return HttpResponse('<div class="cve-result error-note">CVE lookup failed.</div>')

    return render(request, "dashboard/_security_cve_matches.html", {"report": report})


# --- ASF CVE process API (security.cve_api) -----------------------------------
#
# All five endpoints work in-request: each is one HTTP call to
# cveprocess.apache.org and the operator is standing there — the same call the
# NVD check above makes. Tokens come from the paste card on the list page and
# live in the CVEAPIToken table; a 401/redirect from the service deletes the
# row, because an auth failure is the only "this token is dead" signal there
# is. The token value is never put in a template context, a flash, or a log.


def _cve_api_panel_context(report: SecurityReport) -> dict[str, object]:
    """Everything the CVE API panel needs, recomputed on every render.

    Recomputed rather than passed around because the endpoints mutate the
    state it shows (a token dropped on a 401, a fresh record state) and a
    stale context would render the token the operator just watched die.
    """
    from django.utils import timezone

    from franktheunicorn.config.loader import get_operator_config, get_project_config
    from franktheunicorn.core.models import CVEAPIToken
    from franktheunicorn.security.cve_api import resolve_pmc

    try:
        operator_config = get_operator_config()
        project_config = get_project_config(report.project.full_name) if report.project else None
    except Exception as exc:
        # A broken config must not take the report page down with it — the
        # panel renders with no PMC and the buttons explain themselves dead.
        logger.warning("CVE panel for report #%s: could not read the config: %s", report.pk, exc)
        return {"cve_pmc": "", "cve_tokens": {}, "cve_config_error": str(exc)}
    cve_config = operator_config.security_triage.cve_api
    pmc = resolve_pmc(report.project, project_config)

    max_age = timedelta(hours=cve_config.token_max_age_hours)
    now = timezone.now()
    tokens: dict[str, dict[str, object]] = {}
    for op in ("allocate", "write"):
        row = CVEAPIToken.objects.filter(pmc=pmc, op=op).first() if pmc else None
        tokens[op] = {
            "present": row is not None,
            "created_at": row.created_at if row else None,
            "stale": row is not None and now - row.created_at > max_age,
        }
    return {
        "cve_pmc": pmc,
        "cve_tokens": tokens,
        "cve_token_max_age_hours": cve_config.token_max_age_hours,
    }


def _cve_token_card_context() -> list[dict[str, object]]:
    """One row per configured PMC for the paste card on the security list page.

    A broken operator.yaml must not take the list page down with it — the page
    renders with the config error flashed, and the card simply has no rows to
    offer until the file parses again.
    """
    from django.utils import timezone

    from franktheunicorn.config.loader import get_operator_config
    from franktheunicorn.core.models import CVEAPIToken
    from franktheunicorn.security.cve_api import configured_pmcs

    try:
        cve_config = get_operator_config().security_triage.cve_api
        pmcs = configured_pmcs()
    except Exception as exc:
        logger.warning("CVE token card: could not read the config: %s", exc)
        return []
    max_age = timedelta(hours=cve_config.token_max_age_hours)
    now = timezone.now()
    rows: list[dict[str, object]] = []
    for pmc in pmcs:
        ops: dict[str, dict[str, object]] = {}
        for op in ("allocate", "write"):
            token_row = CVEAPIToken.objects.filter(pmc=pmc, op=op).first()
            ops[op] = {
                "present": token_row is not None,
                "created_at": token_row.created_at if token_row else None,
                "stale": token_row is not None and now - token_row.created_at > max_age,
            }
        rows.append({"pmc": pmc, "ops": ops, "max_age_hours": cve_config.token_max_age_hours})
    return rows


@require_POST
def security_cve_token_save(request: HttpRequest) -> HttpResponse:
    """Paste (or clear) a PMC-scoped Bearer token for the CVE process service."""
    pmc = request.POST.get("pmc", "").strip().lower()
    op = request.POST.get("op", "")
    token = request.POST.get("token", "").strip()

    from franktheunicorn.security.cve_api import drop_token, save_token

    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", pmc) or op not in ("allocate", "write"):
        messages.error(
            request, "Token not saved: a PMC and an operation (allocate/write) are required."
        )
        return _back_to_security_list(request)
    if token:
        save_token(pmc, op, token)
        messages.success(
            request,
            f"Saved the {op} token for {pmc}. It lives for a few hours — the service "
            "issues them short-lived — and is never shown again.",
        )
    else:
        drop_token(pmc, op)
        messages.info(request, f"Dropped the {op} token for {pmc}.")
    return _back_to_security_list(request)


@require_POST
def security_cve_allocate(request: HttpRequest, report_id: int) -> HttpResponse:
    """Allocate a CVE id for this report's PMC (htmx).

    A reserved id is written straight into ``matched_cve_id``: the button
    press is the operator assigning it, which is exactly what that field
    means. The title that goes into the request (and the email to the PMC's
    security address) comes from the editable field in the panel, not blind
    from the report — report titles are attacker-supplied.
    """
    report = get_object_or_404(SecurityReport.objects.select_related("project"), pk=report_id)

    from franktheunicorn.security.cve_api import (
        CVEAPIError,
        CVETokenExpiredError,
        allocate_cve,
        drop_token,
        get_token,
    )

    blocked = ""
    note = ""
    ctx = _cve_api_panel_context(report)
    pmc = str(ctx["cve_pmc"])
    if not pmc:
        blocked = (
            "No PMC mapping for this project. Set cve_process_pmc in the project YAML "
            "(apache/* repos fall back to the repo name)."
        )
    else:
        token = get_token(pmc, "allocate")
        if not token:
            blocked = (
                f"No allocate token for {pmc}. Paste one on the security list page — "
                "cveprocess.apache.org/users/token issues them after a browser login."
            )
        else:
            title = request.POST.get("title", "").strip() or report.title
            try:
                from franktheunicorn.config.loader import get_operator_config

                base_url = get_operator_config().security_triage.cve_api.base_url
                result = allocate_cve(
                    pmc,
                    title,
                    token=token,
                    messageid=report.email_message_id,
                    base_url=base_url,
                )
            except CVETokenExpiredError:
                drop_token(pmc, "allocate")
                blocked = (
                    "The service rejected the allocate token — they live for hours, so "
                    "it has probably expired. It was deleted; paste a fresh one."
                )
            except CVEAPIError as exc:
                blocked = str(exc)
            else:
                note = result.detail
                if result.status == "reserved":
                    previous = report.matched_cve_id
                    report.matched_cve_id = result.cve_id
                    report.cve_record_state = "RESERVED"
                    from django.utils import timezone

                    report.cve_record_checked_at = timezone.now()
                    report.save(
                        update_fields=[
                            "matched_cve_id",
                            "cve_record_state",
                            "cve_record_checked_at",
                            "updated_at",
                        ]
                    )
                    if previous and previous != result.cve_id:
                        note += f" (Replaces {previous}, which stays RESERVED — release it via the PMC.)"

    return render(
        request,
        "dashboard/_security_cve_api.html",
        {"report": report, "blocked": blocked, "note": note, **ctx},
    )


@require_POST
def security_cve_state(request: HttpRequest, report_id: int) -> HttpResponse:
    """Refresh the record state (RESERVED/PUBLISHED/...) from the service (htmx)."""
    report = get_object_or_404(SecurityReport.objects.select_related("project"), pk=report_id)

    from franktheunicorn.security.cve_api import (
        CVEAPIError,
        CVETokenExpiredError,
        drop_token,
        fetch_record,
        get_token,
    )

    blocked = ""
    note = ""
    ctx = _cve_api_panel_context(report)
    pmc = str(ctx["cve_pmc"])
    if not report.matched_cve_id:
        blocked = "No CVE id on this report yet."
    elif not pmc:
        blocked = "No PMC mapping for this project (cve_process_pmc in the project YAML)."
    else:
        token = get_token(pmc, "write")
        if not token:
            blocked = f"No write token for {pmc}. Paste one on the security list page."
        else:
            try:
                from franktheunicorn.config.loader import get_operator_config

                base_url = get_operator_config().security_triage.cve_api.base_url
                record = fetch_record(report.matched_cve_id, token=token, base_url=base_url)
            except CVETokenExpiredError:
                drop_token(pmc, "write")
                blocked = "The service rejected the write token (they live for hours). Deleted; paste a fresh one."
            except CVEAPIError as exc:
                blocked = str(exc)
            else:
                if record.found:
                    from django.utils import timezone

                    report.cve_record_state = record.state
                    report.cve_record_checked_at = timezone.now()
                    report.save(
                        update_fields=["cve_record_state", "cve_record_checked_at", "updated_at"]
                    )
                    note = f"Record state: {record.state}."
                else:
                    note = (
                        f"No document for {report.matched_cve_id} on the service yet — if the "
                        "id came by email, the record appears when somebody creates it there."
                    )

    return render(
        request,
        "dashboard/_security_cve_api.html",
        {"report": report, "blocked": blocked, "note": note, **ctx},
    )


@require_POST
def security_cve_advisory_preview(request: HttpRequest, report_id: int) -> HttpResponse:
    """Build the CVE 5 JSON for this report and show it, editable (htmx).

    When a write token is available the record on the service is fetched
    first and the draft merges into it (cveMetadata and CNA_private survive);
    without one the draft is a fresh record and the preview says so.
    """
    report = get_object_or_404(SecurityReport.objects.select_related("project"), pk=report_id)

    from franktheunicorn.security.cve_advisory import build_cve5_json
    from franktheunicorn.security.cve_api import (
        CVEAPIError,
        CVETokenExpiredError,
        drop_token,
        fetch_record,
        get_token,
    )

    blocked = ""
    note = ""
    record_json = ""
    ctx = _cve_api_panel_context(report)
    pmc = str(ctx["cve_pmc"])
    if not report.matched_cve_id:
        blocked = (
            "No CVE id on this report yet — allocate one above or type one into the verdict form."
        )
    elif not pmc:
        blocked = "No PMC mapping for this project (cve_process_pmc in the project YAML)."
    else:
        existing = None
        token = get_token(pmc, "write")
        if token:
            try:
                from franktheunicorn.config.loader import get_operator_config

                base_url = get_operator_config().security_triage.cve_api.base_url
                fetched = fetch_record(report.matched_cve_id, token=token, base_url=base_url)
            except CVETokenExpiredError:
                drop_token(pmc, "write")
                blocked = "The service rejected the write token (they live for hours). Deleted; paste a fresh one."
            except CVEAPIError as exc:
                blocked = str(exc)
            else:
                if fetched.found:
                    existing = fetched.raw
                else:
                    note = "No record on the service yet — this draft creates one."
        else:
            note = "No write token pasted, so this is a fresh record, not a merge with what's on the service."
        if not blocked:
            try:
                record = build_cve5_json(report, pmc=pmc, existing=existing)
            except ValueError as exc:
                blocked = str(exc)
            else:
                record_json = json.dumps(record, indent=2)

    return render(
        request,
        "dashboard/_security_cve_advisory.html",
        {
            "report": report,
            "blocked": blocked,
            "note": note,
            "record_json": record_json,
            "merged": bool(record_json and not note),
            **ctx,
        },
    )


@require_POST
def security_cve_advisory_push(request: HttpRequest, report_id: int) -> HttpResponse:
    """Push the (operator-edited) CVE 5 JSON to the service (htmx).

    The record is read back afterwards so the panel shows the state the
    service actually stored, not the state we hope it stored.
    """
    report = get_object_or_404(SecurityReport.objects.select_related("project"), pk=report_id)

    from franktheunicorn.security.cve_api import (
        CVEAPIError,
        CVETokenExpiredError,
        drop_token,
        fetch_record,
        get_token,
        update_record,
    )

    blocked = ""
    note = ""
    pushed = False
    ctx = _cve_api_panel_context(report)
    pmc = str(ctx["cve_pmc"])
    token = get_token(pmc, "write") if pmc else ""
    if not report.matched_cve_id:
        blocked = "No CVE id on this report."
    elif not token:
        blocked = (
            f"No write token for {pmc or 'this project'}. Paste one on the security list page."
        )
    else:
        try:
            record = json.loads(request.POST.get("record_json", ""))
        except json.JSONDecodeError as exc:
            blocked = f"The edited record is not valid JSON: {exc}"
            record = None
        if record is not None:
            if not isinstance(record, dict):
                blocked = "The record must be a JSON object."
            else:
                try:
                    from franktheunicorn.config.loader import get_operator_config
                    from franktheunicorn.security.cve_merge import (
                        CVEMergeRefusedError,
                        apply_merge_guards,
                    )

                    base_url = get_operator_config().security_triage.cve_api.base_url
                    # The push is an upsert, so read what the service holds first
                    # and refuse the regressions a regenerated draft makes by
                    # accident (published state walked back, hand-added references
                    # dropped, the product renamed). One extra GET per push.
                    current = fetch_record(report.matched_cve_id, token=token, base_url=base_url)
                    record = apply_merge_guards(
                        current.raw if current.found else None,
                        record,
                        allow_state_downgrade=bool(request.POST.get("allow_state_downgrade")),
                        replace_references=bool(request.POST.get("replace_references")),
                        allow_product_change=bool(request.POST.get("allow_product_change")),
                    )
                    update_record(report.matched_cve_id, record, token=token, base_url=base_url)
                    refreshed = fetch_record(report.matched_cve_id, token=token, base_url=base_url)
                except CVETokenExpiredError:
                    drop_token(pmc, "write")
                    blocked = "The service rejected the write token (they live for hours). Deleted; paste a fresh one."
                except CVEMergeRefusedError as exc:
                    blocked = f"Not pushed. {exc}"
                except CVEAPIError as exc:
                    blocked = str(exc)
                else:
                    pushed = True
                    note = f"Pushed. The service now holds the record for {report.matched_cve_id}."
                    if refreshed.found:
                        from django.utils import timezone

                        report.cve_record_state = refreshed.state
                        report.cve_record_checked_at = timezone.now()
                        report.save(
                            update_fields=[
                                "cve_record_state",
                                "cve_record_checked_at",
                                "updated_at",
                            ]
                        )

    return render(
        request,
        "dashboard/_security_cve_advisory.html",
        {"report": report, "blocked": blocked, "note": note, "pushed": pushed, **ctx},
    )


def security_guidance_list(request: HttpRequest) -> HttpResponse:
    """Overview of learned triage guidance, per project and global.

    Mirrors ``anti_pattern_list`` — a view of what the iterative learning loop
    has distilled so far, plus the raw material waiting for the next
    distillation (feedback rows and the operator's own rulings), and the button
    that triggers it.
    """
    from franktheunicorn.security.learning import RULED_STATUSES

    guidance = SecurityTriageGuidance.objects.select_related("project").filter(is_active=True)
    return render(
        request,
        "dashboard/security_guidance.html",
        {
            "guidance_rows": guidance,
            "feedback_count": SecurityTriageFeedback.objects.count(),
            "rulings_count": SecurityReport.objects.filter(status__in=RULED_STATUSES).count(),
        },
    )


@require_POST
def security_guidance_distill(request: HttpRequest) -> HttpResponse:
    """Distill accumulated feedback and operator rulings into guidance, on demand.

    Explicit agree/disagree feedback distills itself as it's recorded; the loop's
    other inputs — verdict saves that overrode (or matched) a staged suggestion,
    the Agree button, rulings on never-triaged reports — only record, so without
    this button nothing turns them into guidance until the next feedback click.
    One LLM call per scope (global, plus each project with anything to learn
    from), in-request: no container, no queue.
    """
    from franktheunicorn.config.loader import get_operator_config
    from franktheunicorn.security.learning import RULED_STATUSES, distill_triage_guidance
    from franktheunicorn.security.triage import triage_backend_configured

    operator_config = get_operator_config()
    if not triage_backend_configured(operator_config):
        messages.error(
            request,
            "No triage backend configured. Add an llm_backends or agent_cli_reviewers entry.",
        )
        return _back_to_guidance(request)

    projects = list(
        Project.objects.filter(
            Q(triage_feedback__isnull=False) | Q(security_reports__status__in=RULED_STATUSES)
        ).distinct()
    )

    distilled = 0
    if distill_triage_guidance(None, operator_config) is not None:
        distilled += 1
    for project in projects:
        if distill_triage_guidance(project, operator_config) is not None:
            distilled += 1

    if distilled:
        messages.success(
            request,
            f"Distilled guidance for {distilled} scope(s) "
            f"(global plus {len(projects)} project(s) with feedback or rulings).",
        )
    else:
        messages.warning(
            request,
            "Nothing distilled — either there is no feedback and no operator ruling "
            "to learn from yet, or the LLM call failed (see the log).",
        )
    logger.info(
        "Guidance distillation on demand: %d scope(s) distilled across %d project(s)",
        distilled,
        len(projects),
    )
    return _back_to_guidance(request)


def _back_to_guidance(request: HttpRequest) -> HttpResponse:
    target = reverse("dashboard:security_guidance")
    if request.headers.get("HX-Request") == "true":
        return HttpResponse(status=204, headers={"HX-Redirect": target})
    return redirect(target)


def _auto_triage_report(report: SecurityReport) -> None:
    """Queue a security report for auto-triage via the worker if configured."""
    from franktheunicorn.config.loader import get_operator_config

    operator_config = get_operator_config()

    from franktheunicorn.security.queue import queue_triage_if_enabled

    if queue_triage_if_enabled(report, operator_config):
        logger.info("Queued auto-triage for security report #%d", report.pk)


def _is_sandbox_enabled() -> bool:
    """Check if sandbox execution is enabled in operator config."""
    try:
        from franktheunicorn.config.loader import get_operator_config

        return get_operator_config().security_triage.sandbox_enabled
    except Exception:
        return False


def _find_project_config(project: Project) -> ProjectConfig | None:
    """Look up the ProjectConfig YAML for a given Project model instance."""
    from django.conf import settings

    from franktheunicorn.config.loader import load_project_configs

    configs = load_project_configs(getattr(settings, "FRANK_PROJECTS_DIR", ""))
    return next(
        (c for c in configs if c.owner == project.owner and c.repo == project.repo),
        None,
    )


def _ingest_single_pr(owner: str, repo: str, pr_number: int) -> PullRequest:
    from franktheunicorn.backends.poller import ingest_single_pr

    return ingest_single_pr(owner, repo, pr_number, pace_requests=False)


@require_POST
def run_agents(request: HttpRequest, pr_id: int) -> HttpResponse:
    """Queue an on-demand LLM agent review for the worker (htmx)."""
    pr = get_object_or_404(PullRequest.objects.select_related("project"), pk=pr_id)
    from franktheunicorn.config.loader import get_project_config

    project_config = get_project_config(pr.project.full_name)
    if not project_config:
        return HttpResponse(
            '<div class="run-agents-result error-note">No project config found for this repo.</div>'
        )
    # Enqueue rather than run inline: process_pr makes external HTTP +
    # LLM calls and can take 30-120s, which would tie up the web request.
    #
    # Through security.queue, not straight to WorkerCommand — that is where the
    # in-flight dedup and the priority live. Without them this button queued a
    # second full pipeline run per impatient click, all of them behind whatever
    # bulk work the queue already held.
    from franktheunicorn.security.queue import PRIORITY_INTERACTIVE, queue_command

    created = queue_command("run_agents", pull_request=pr, priority=PRIORITY_INTERACTIVE)
    if not created:
        # Says so instead of silently queueing nothing. The old button gave the
        # same "queued" message either way, so a run already in flight looked
        # identical to a fresh one and the honest answer — "it is already going" —
        # was never shown.
        return HttpResponse(
            '<div class="run-agents-result queued-note">'
            "An agent run for this PR is already queued or running — "
            "reload to see it land.</div>"
        )
    return HttpResponse(
        '<div class="run-agents-result queued-note">'
        "Agent run queued at the front of the worker queue. "
        "Reload this page in a minute or two to see updated findings.</div>"
    )


@require_POST
def regenerate_findings(request: HttpRequest, pr_id: int) -> HttpResponse:
    """Wipe stale drafts (keep rejected) and queue a fresh agent run (htmx).

    Refuses to wipe while a run is already *running* — that run may have
    already written drafts, and the in-flight dedup would not queue a
    replacement. A *pending* run is fine: wipe first, it hasn't started.
    """
    pr = get_object_or_404(PullRequest.objects.select_related("project"), pk=pr_id)
    from franktheunicorn.config.loader import get_project_config

    project_config = get_project_config(pr.project.full_name)
    if not project_config:
        return HttpResponse(
            '<div class="run-agents-result error-note">No project config found for this repo.</div>'
        )

    from franktheunicorn.security.queue import PRIORITY_INTERACTIVE, queue_command

    running = WorkerCommand.objects.filter(
        command="run_agents", pull_request=pr, status="running"
    ).exists()
    if running:
        return HttpResponse(
            '<div class="run-agents-result queued-note">'
            "An agent run for this PR is already in progress — "
            "wait for it to finish before regenerating, or you would "
            "wipe findings it just wrote and get no replacement run.</div>"
        )

    kept = ReviewDraft.objects.filter(pull_request=pr, status="rejected").count()
    deleted = ReviewDraft.wipe_for_regenerate(pr)
    vibe_deleted, _ = AgentVibe.objects.filter(pull_request=pr).delete()
    logger.info(
        "Regenerate: deleted %d non-rejected draft(s) and %d vibe(s) on %s #%s; "
        "rejected drafts kept",
        deleted,
        vibe_deleted,
        pr.project.full_name,
        pr.number,
    )

    created = queue_command("run_agents", pull_request=pr, priority=PRIORITY_INTERACTIVE)
    kept_note = f" Kept {kept} rejected." if kept else ""
    follow = (
        "An agent run for this PR is already queued — reload to see it land."
        if not created
        else (
            "Agent run queued at the front of the worker queue. "
            "Reload this page in a minute or two to see updated findings."
        )
    )
    return HttpResponse(
        f'<div class="run-agents-result queued-note">Deleted {deleted} finding(s).{kept_note} {follow}</div>'
    )


@require_POST
def run_dual_tests(request: HttpRequest, pr_id: int) -> HttpResponse:
    """Queue a manual differential test run for the worker (htmx).

    The worker container runs the tests inside Docker; the web container
    must not (no Docker socket). Operator reloads the PR detail page to
    see the verdict once the worker drains the command.
    """
    pr = get_object_or_404(PullRequest.objects.select_related("project"), pk=pr_id)

    from franktheunicorn.config.loader import get_project_config

    project_config = get_project_config(pr.project.full_name)
    if not project_config:
        return HttpResponse(
            '<div class="run-tests-result error-note">No project config found for this repo.</div>'
        )
    if not project_config.tests.enabled:
        return HttpResponse(
            '<div class="run-tests-result error-note">'
            "Differential tests are not enabled for this project. "
            "Add <code>tests: enabled: true</code> to the project YAML.</div>"
        )

    # Same door as the other buttons: dedup so a double-click is one container
    # run, and interactive priority so it does not wait behind bulk work.
    from franktheunicorn.security.queue import PRIORITY_INTERACTIVE, queue_command

    if not queue_command("run_dual_tests", pull_request=pr, priority=PRIORITY_INTERACTIVE):
        return HttpResponse(
            '<div class="run-tests-result queued-note">'
            "A test run for this PR is already queued or running.</div>"
        )
    return HttpResponse(
        '<div class="run-tests-result queued-note">'
        "Test run queued. Reload this page in a few minutes to see the verdict.</div>"
    )


@require_POST
def analyze_ci(request: HttpRequest, pr_id: int) -> HttpResponse:
    """Queue CI-failure analysis for one PR (htmx).

    Compares the PR's failing checks against the base branch and, when a
    backend is configured, has an LLM read each failure against the diff. The
    verdicts land in the merge-readiness detail; reload to see them.
    """
    pr = get_object_or_404(PullRequest.objects.select_related("project"), pk=pr_id)

    from franktheunicorn.security.queue import queue_ci_analysis

    if not queue_ci_analysis(pr):
        return HttpResponse(
            '<div class="run-tests-result queued-note">'
            "CI analysis for this PR is already queued or running.</div>"
        )
    return HttpResponse(
        '<div class="run-tests-result queued-note">'
        "CI analysis queued. Reload this page in a minute to see the flake/real verdicts.</div>"
    )


def _resolve_and_redirect_pr(
    request: HttpRequest, owner: str, repo: str, pr_number: int
) -> HttpResponse:
    """Look up a PR in the DB; ingest on-demand from the forge if absent.

    Redirects to pr_detail on success, or to index with an error message on failure.
    """
    try:
        pr = PullRequest.objects.select_related("project").get(
            project__owner=owner, project__repo=repo, number=pr_number
        )
        return redirect("dashboard:pr_detail", pr_id=pr.pk)
    except PullRequest.DoesNotExist:
        pass

    try:
        pr = _ingest_single_pr(owner, repo, pr_number)
        return redirect("dashboard:pr_detail", pr_id=pr.pk)
    except Exception as exc:
        logger.warning("On-demand ingest failed for %s/%s#%d: %s", owner, repo, pr_number, exc)
        messages.error(request, f"Could not fetch PR #{pr_number} from {owner}/{repo}.")
        return redirect("dashboard:index")


def lookup_pr(request: HttpRequest) -> HttpResponse:
    """Look up a PR by project + number; ingest on-demand if not yet in the DB."""
    if request.method != "POST":
        return redirect("dashboard:index")

    project_str = request.POST.get("project", "").strip()
    raw_number = request.POST.get("pr_number", "").strip()

    if "/" not in project_str or not raw_number.isdigit():
        messages.error(request, "Enter a valid project and PR number.")
        return redirect("dashboard:index")

    owner, repo = project_str.split("/", 1)
    return _resolve_and_redirect_pr(request, owner, repo, int(raw_number))


def pr_by_coords(request: HttpRequest, owner: str, repo: str, pr_number: int) -> HttpResponse:
    """Resolve a PR by owner/repo/number via a bookmarkable GET URL.

    Redirects to pr_detail if already in the DB; ingests on-demand otherwise.
    Useful for deep-linking directly to a PR from external tools or browser bookmarks.
    """
    return _resolve_and_redirect_pr(request, owner, repo, pr_number)


# --- CVE match: paste assigned-but-not-public CVEs, agent ties them to reports ---


def _cve_match_reviewer_name(operator_config: OperatorConfig) -> str | None:
    """The agent_cli_reviewers name the matcher would borrow, or None if none configured.

    The page shows the form either way; the Match button explains itself dead
    when this is None, same pattern as the CVE API panel.
    """
    config = operator_config.security_triage.cve_match
    if not any(rc.name == config.reviewer for rc in operator_config.agent_cli_reviewers):
        return None
    return config.reviewer


def security_cve_match(request: HttpRequest) -> HttpResponse:
    """The CVE-match page: paste assigned-but-not-public CVEs, agent matches them.

    GET shows the paste form plus the existing TentativeCveMatch rows (grouped
    by project). POST parses the paste, upserts the rows, queues the matcher
    for the selected project, and redirects back with a flash.
    """
    from franktheunicorn.config.loader import get_operator_config

    operator_config = get_operator_config()
    reviewer_name = _cve_match_reviewer_name(operator_config)

    if request.method == "POST":
        raw_text = request.POST.get("raw_text", "").strip()
        project_id = request.POST.get("project_id", "").strip()

        if not raw_text:
            messages.error(request, "Paste at least one CVE id.")
            return redirect("dashboard:security_cve_match")
        if not project_id or not project_id.isdigit():
            messages.error(request, "Pick a project to match the CVEs against.")
            return redirect("dashboard:security_cve_match")

        project = Project.objects.filter(pk=int(project_id)).first()
        if project is None:
            messages.error(request, "That project no longer exists — nothing was saved.")
            return redirect("dashboard:security_cve_match")

        from franktheunicorn.security.cve_paste_match import parse_pasted_cves, upsert_matches

        pasted = parse_pasted_cves(raw_text)
        if not pasted:
            messages.error(
                request,
                "No CVE ids found in the paste — expected lines like "
                "'CVE-2026-12345: short description'.",
            )
            return redirect("dashboard:security_cve_match")

        rows = upsert_matches(project, pasted)
        pending = [r for r in rows if r.status == "pending"]

        if reviewer_name is None:
            messages.warning(
                request,
                f"Saved {len(pasted)} CVE(s) for {project.full_name}, but no "
                f"agent_cli_reviewers entry named "
                f"{operator_config.security_triage.cve_match.reviewer!r} is configured, so "
                "the matcher cannot run. Add one to operator.yaml and press Match again.",
            )
        else:
            from franktheunicorn.security.queue import queue_cve_match

            queued = queue_cve_match(project) if pending else False
            if not pending:
                messages.info(
                    request,
                    f"All {len(pasted)} CVE(s) for {project.full_name} were already matched or "
                    "ruled on — nothing to re-run.",
                )
            elif queued:
                messages.success(
                    request,
                    f"Queued the matcher for {len(pending)} CVE(s) on {project.full_name}. "
                    "Results land on this page as the agent runs.",
                )
            else:
                messages.info(
                    request,
                    f"A match run is already in flight for {project.full_name}; the "
                    f"{len(pending)} newly-pending CVE(s) will be picked up by it.",
                )
        return redirect("dashboard:security_cve_match")

    # GET: the form plus the existing matches.
    projects = (
        Project.objects.filter(enabled=True)
        .filter(Project.configured_q())
        .order_by("owner", "repo")
    )
    matches = TentativeCveMatch.objects.select_related("project", "report").order_by(
        "project__owner", "project__repo", "-created_at"
    )
    return render(
        request,
        "dashboard/security_cve_match.html",
        {
            "projects": projects,
            "matches": matches,
            "reviewer_name": reviewer_name,
            "reviewer_expected": operator_config.security_triage.cve_match.reviewer,
        },
    )


def _cve_match_row_or_404(match_id: int) -> TentativeCveMatch:
    return get_object_or_404(
        TentativeCveMatch.objects.select_related("project", "report"), pk=match_id
    )


def security_cve_match_confirm(request: HttpRequest, match_id: int) -> HttpResponse:
    """Confirm a tentative match: write the CVE id onto the report, mark confirmed."""
    match = _cve_match_row_or_404(match_id)
    report = match.report
    if report is None:
        messages.error(request, "That match has no report to confirm.")
        return redirect("dashboard:security_cve_match")

    if request.method == "POST":
        report.matched_cve_id = match.cve_id
        report.save(update_fields=["matched_cve_id", "updated_at"])
        match.status = "confirmed"
        match.save(update_fields=["status", "updated_at"])
        where = report.project.full_name if report.project else "no project"
        messages.success(request, f"Recorded {match.cve_id} on report #{report.pk} ({where}).")
    return redirect("dashboard:security_cve_match")


def security_cve_match_reject(request: HttpRequest, match_id: int) -> HttpResponse:
    """Reject a tentative match: mark rejected, leave the report alone."""
    match = _cve_match_row_or_404(match_id)
    if request.method == "POST":
        match.status = "rejected"
        match.save(update_fields=["status", "updated_at"])
        messages.info(request, f"Rejected the tentative match for {match.cve_id}.")
    return redirect("dashboard:security_cve_match")


def security_cve_match_rerun(request: HttpRequest, match_id: int) -> HttpResponse:
    """Re-queue matching for one CVE: mark pending and queue the matcher."""
    match = _cve_match_row_or_404(match_id)
    if request.method == "POST":
        from franktheunicorn.config.loader import get_operator_config
        from franktheunicorn.security.queue import queue_cve_match

        operator_config = get_operator_config()
        if _cve_match_reviewer_name(operator_config) is None:
            messages.error(
                request,
                f"No agent_cli_reviewers entry named "
                f"{operator_config.security_triage.cve_match.reviewer!r} is configured.",
            )
            return redirect("dashboard:security_cve_match")

        match.status = "pending"
        match.report = None
        match.confidence = ""
        match.reasoning = ""
        match.matched_at = None
        match.save()
        queue_cve_match(match.project)
        messages.info(request, f"Re-queued matching for {match.cve_id}.")
    return redirect("dashboard:security_cve_match")


# ---------------------------------------------------------------------------
# Bug Review — non-security bugs found by the introduced-CVE scan, with
# proposed patches. A separate queue so correctness/performance/logic bugs
# don't drown the security triage backlog.
# ---------------------------------------------------------------------------

_BUG_SORTS: dict[str, list[str]] = {
    "newest": ["-created_at"],
    "severity": ["-severity_rank", "-created_at"],
}
_DEFAULT_BUG_SORT = "newest"
#: Severity → numeric rank for ordering (major first). Mirrors the security
#: report sort's severity rank.
_BUG_SEVERITY_RANK = {"major": 0, "important": 1, "minor": 2}


def _bug_severity_rank(severity: str) -> int:
    return _BUG_SEVERITY_RANK.get(severity.lower(), 3)


def bug_review_list(request: HttpRequest) -> HttpResponse:
    """List non-security bugs found by the introduced-CVE scan, with status tabs."""
    status_filter = request.GET.get("status", "all")
    if status_filter != "all" and status_filter not in IntroducedBug.list_filters():
        status_filter = "all"
    sort = request.GET.get("sort", _DEFAULT_BUG_SORT)
    if sort not in _BUG_SORTS:
        sort = _DEFAULT_BUG_SORT

    parsed_project = _parse_project_slug(request.GET.get("project", ""))
    bugs = IntroducedBug.objects.select_related("project", "scan_run")
    if parsed_project is not None:
        bugs = bugs.filter(project__owner=parsed_project[0], project__repo=parsed_project[1])

    # Tab counts — one per status plus the cross-cutting "bug-review" (new) filter.
    tab_qs: dict[str, QuerySet[IntroducedBug]] = {}
    for key, _label in IntroducedBug.STATUS_CHOICES:
        tab_qs[key] = bugs.filter(status=key)
    tab_qs[IntroducedBug.BUG_REVIEW_FILTER] = bugs.filter(IntroducedBug.bug_review_q())
    tab_counts = {key: qs.count() for key, qs in tab_qs.items()}
    tab_counts["all"] = bugs.count()
    # The template cannot read a hyphenated key ({{ tab_counts.bug-review }} is a
    # subtraction), so the "New" tab's count rendered blank.
    tab_counts["bug_review"] = tab_counts[IntroducedBug.BUG_REVIEW_FILTER]

    if status_filter == IntroducedBug.BUG_REVIEW_FILTER:
        bugs = bugs.filter(IntroducedBug.bug_review_q())
    elif status_filter != "all":
        bugs = bugs.filter(status=status_filter)

    bugs = bugs.order_by(*_BUG_SORTS[sort])
    active_project = request.GET.get("project", "") if parsed_project is not None else ""
    context = {
        "bugs": list(bugs[:200]),
        "tab_counts": tab_counts,
        "active_status": status_filter,
        "active_sort": sort,
        "active_project": active_project,
        "project_query": f"&project={active_project}" if active_project else "",
    }
    return render(request, "dashboard/bug_review_list.html", context)


def bug_review_detail(request: HttpRequest, bug_id: int) -> HttpResponse:
    """Detail view for a single non-security bug and its proposed patch."""
    bug = get_object_or_404(IntroducedBug.objects.select_related("project", "scan_run"), pk=bug_id)
    return render(request, "dashboard/bug_review_detail.html", {"bug": bug})


@require_POST
def bug_review_dismiss(request: HttpRequest, bug_id: int) -> HttpResponse:
    """Dismiss a bug — the operator ruled it not a real defect."""
    bug = get_object_or_404(IntroducedBug, pk=bug_id)
    bug.status = IntroducedBug.STATUS_DISMISSED
    bug.save()
    logger.info("Bug #%s dismissed", bug_id)
    if request.headers.get("HX-Request"):
        return HttpResponse(bug.status)
    return redirect("dashboard:bug_review_detail", bug_id=bug_id)


@require_POST
def bug_review_fix(request: HttpRequest, bug_id: int) -> HttpResponse:
    """Mark a bug as fixed — the operator applied the proposed patch (or their own)."""
    bug = get_object_or_404(IntroducedBug, pk=bug_id)
    bug.status = IntroducedBug.STATUS_FIXED
    bug.save()
    logger.info("Bug #%s marked fixed", bug_id)
    if request.headers.get("HX-Request"):
        return HttpResponse(bug.status)
    return redirect("dashboard:bug_review_detail", bug_id=bug_id)


def hardening_ideas_list(request: HttpRequest) -> HttpResponse:
    """Action-item queue for ordinary hardening ideas mined from CVE reports."""
    status_filter = request.GET.get("status", HardeningIdea.WORKLIST_FILTER)
    if status_filter != "all" and status_filter not in HardeningIdea.list_filters():
        status_filter = HardeningIdea.WORKLIST_FILTER
    sort = request.GET.get("sort", "-created_at")
    if sort not in {"-created_at", "created_at", "severity", "-severity", "title"}:
        sort = "-created_at"
    parsed_project = _parse_project_slug(request.GET.get("project", ""))
    active_project = request.GET.get("project", "") if parsed_project is not None else ""

    ideas = HardeningIdea.objects.select_related("project", "source_report")
    if parsed_project is not None:
        ideas = ideas.filter(project__owner=parsed_project[0], project__repo=parsed_project[1])

    tab_qs: dict[str, QuerySet[HardeningIdea]] = {
        key: ideas.filter(status=key) for key, _label in HardeningIdea.STATUS_CHOICES
    }
    tab_qs[HardeningIdea.WORKLIST_FILTER] = ideas.filter(HardeningIdea.worklist_q())
    tab_qs["all"] = ideas

    if status_filter == HardeningIdea.WORKLIST_FILTER:
        ideas = ideas.filter(HardeningIdea.worklist_q())
    elif status_filter != "all":
        ideas = ideas.filter(status=status_filter)
    ideas = ideas.order_by(sort)

    context = {
        "ideas": ideas[:200],
        "active_status": status_filter,
        "active_sort": sort,
        "active_project": active_project,
        "tab_counts": {
            "all": tab_qs["all"].count(),
            "worklist": tab_qs[HardeningIdea.WORKLIST_FILTER].count(),
            "new": tab_qs["new"].count(),
            "confirmed": tab_qs["confirmed"].count(),
            "filed": tab_qs["filed"].count(),
            "fixed": tab_qs["fixed"].count(),
            "dismissed": tab_qs["dismissed"].count(),
        },
    }
    return render(request, "dashboard/hardening_ideas_list.html", context)


def hardening_idea_detail(request: HttpRequest, idea_id: int) -> HttpResponse:
    idea = get_object_or_404(
        HardeningIdea.objects.select_related("project", "source_report"), pk=idea_id
    )
    return render(request, "dashboard/hardening_idea_detail.html", {"idea": idea})


@require_POST
def hardening_idea_dismiss(request: HttpRequest, idea_id: int) -> HttpResponse:
    idea = get_object_or_404(HardeningIdea, pk=idea_id)
    idea.status = HardeningIdea.STATUS_DISMISSED
    idea.save(update_fields=["status", "updated_at"])
    return redirect("dashboard:hardening_idea_detail", idea_id=idea_id)


@require_POST
def hardening_idea_filed(request: HttpRequest, idea_id: int) -> HttpResponse:
    idea = get_object_or_404(HardeningIdea, pk=idea_id)
    idea.status = HardeningIdea.STATUS_FILED
    idea.save(update_fields=["status", "updated_at"])
    return redirect("dashboard:hardening_idea_detail", idea_id=idea_id)


@require_POST
def hardening_idea_fixed(request: HttpRequest, idea_id: int) -> HttpResponse:
    idea = get_object_or_404(HardeningIdea, pk=idea_id)
    idea.status = HardeningIdea.STATUS_FIXED
    idea.save(update_fields=["status", "updated_at"])
    return redirect("dashboard:hardening_idea_detail", idea_id=idea_id)


@require_POST
def hardening_idea_confirm(request: HttpRequest, idea_id: int) -> HttpResponse:
    """Queue a re-confirm that the idea still exists in the tree."""
    from franktheunicorn.security.queue import queue_hardening_confirm

    idea = get_object_or_404(HardeningIdea, pk=idea_id)
    if queue_hardening_confirm(idea.pk):
        messages.success(request, "Queued a re-check that this idea still exists.")
    else:
        messages.info(request, "A re-check for this idea is already queued or running.")
    return redirect("dashboard:hardening_idea_detail", idea_id=idea_id)


def health(request: HttpRequest) -> HttpResponse:
    """Liveness probe: 200 with no database query and no template.

    The container healthcheck used to fetch ``/``, the full index view — on a
    Spark-sized install a page of PR rows and queue counts every five seconds,
    and a slow or locked database read failed the probe and restarted a web
    process that was fine. Readiness (k8s) still uses ``/``.
    """
    return HttpResponse("ok", content_type="text/plain")


# --------------------------------------------------------------------------
# Branch CI (review/branch_ci.py): CI on the projects' own branches
# --------------------------------------------------------------------------


def _branch_ci_banner() -> list[dict[str, object]]:
    """Open branch-CI incidents for the CI Failures tab's banner, with their blast radius."""
    from franktheunicorn.core.models import BranchCIIncident
    from franktheunicorn.review.branch_ci import affected_assessments

    rows: list[dict[str, object]] = []
    for incident in (
        BranchCIIncident.objects.filter(status="open")
        .select_related("series", "project")
        .order_by("-created_at")[:20]
    ):
        try:
            affected = len(affected_assessments(incident))
        except Exception:
            logger.debug("Could not count PRs hit by incident #%d", incident.pk, exc_info=True)
            affected = 0
        rows.append({"incident": incident, "affected": affected})
    return rows


def branch_ci_list(request: HttpRequest) -> HttpResponse:
    """Every watched series' latest verdict, and the incidents, open ones first."""
    from franktheunicorn.core.models import BranchCIIncident, BranchCISeries
    from franktheunicorn.review.branch_ci import SWEEP_COMMAND

    parsed_project = _parse_project_slug(request.GET.get("project", ""))
    series_qs = BranchCISeries.objects.select_related("project")
    incidents_qs = BranchCIIncident.objects.select_related("series", "project")
    if parsed_project is not None:
        series_qs = series_qs.filter(
            project__owner=parsed_project[0], project__repo=parsed_project[1]
        )
        incidents_qs = incidents_qs.filter(
            project__owner=parsed_project[0], project__repo=parsed_project[1]
        )
    open_incidents = list(incidents_qs.filter(status="open").order_by("-created_at"))
    # CI that has passed since is not something to act on: the page lists what
    # is still red, and keeps the back-to-green ones folded away (the template's
    # <details>, closed unless ?show=resolved).
    resolved_qs = incidents_qs.filter(status="resolved")
    resolved_total = resolved_qs.count()
    resolved = list(resolved_qs.order_by("-resolved_at")[:50])
    series = list(series_qs.order_by("project__owner", "project__repo", "branch", "workflow_name"))
    last_sweep = WorkerCommand.objects.filter(command=SWEEP_COMMAND).order_by("-created_at").first()
    configs = _project_configs_by_name()
    enabled = sorted(name for name, pc in configs.items() if pc.enabled and pc.branch_ci.enabled)
    return render(
        request,
        "dashboard/branch_ci_list.html",
        {
            "open_incidents": open_incidents,
            "resolved_incidents": resolved,
            "resolved_total": resolved_total,
            "show_resolved": request.GET.get("show") == "resolved",
            "series": series,
            "red_series": sum(1 for s in series if s.is_red),
            "last_sweep": last_sweep,
            "enabled_projects": enabled,
            "active_project": request.GET.get("project", "") if parsed_project else "",
        },
    )


def branch_ci_detail(request: HttpRequest, incident_id: int) -> HttpResponse:
    """One breakage: the dig, the suspects, the PRs it hits in the CI Failures queue."""
    from franktheunicorn.core.models import BranchCIIncident
    from franktheunicorn.review.branch_ci import DIG_COMMAND, affected_assessments, causes_from

    incident = get_object_or_404(
        BranchCIIncident.objects.select_related("series", "project"), pk=incident_id
    )
    suspects = [s for s in incident.suspects if isinstance(s, dict)]
    by_sha = {str(s.get("sha") or ""): s for s in suspects}
    causes = []
    for cause in causes_from(incident.root_causes):
        causes.append({"cause": cause, "suspect": by_sha.get(cause.culprit)})
    dig_in_flight = any(
        (kwargs or {}).get("incident_id") == incident.pk
        for kwargs in WorkerCommand.objects.filter(
            command=DIG_COMMAND, status__in=in_flight_statuses()
        ).values_list("kwargs", flat=True)
    )
    return render(
        request,
        "dashboard/branch_ci_detail.html",
        {
            "incident": incident,
            "series": incident.series,
            "causes": causes,
            "suspects": suspects,
            "affected": affected_assessments(incident),
            "alerts": list(incident.alerts.order_by("created_at")),
            "dig_in_flight": dig_in_flight,
            "verdict_choices": [c for c in BranchCIIncident.VERDICT_CHOICES if c[0]],
            **_branch_ci_bisect_context(incident),
        },
    )


def _bisect_gate(incident: BranchCIIncident) -> str:
    """Why the incident cannot be bisected from here, or ``""``."""
    from franktheunicorn.review.branch_ci import _project_config_for

    pc = _project_config_for(incident.project)
    if not pc.tests.enabled:
        return (
            f"Bisecting re-runs the failed part in the test runner's container, so it needs "
            f"tests.enabled (and an image: container_image, dockerfile or auto_build) in "
            f"{incident.project.full_name}'s project config."
        )
    return ""


def _branch_ci_bisect_context(incident: BranchCIIncident) -> dict[str, object]:
    from franktheunicorn.review.branch_bisect import COMMAND, in_flight, latest_bisect, results_from

    bisect = latest_bisect(incident)
    results = results_from(bisect.targets) if bisect is not None else []
    for result in results:
        result.steps.reverse()  # newest first
    return {
        "bisect": bisect,
        "bisect_results": results,
        "bisect_in_flight": incident.pk in in_flight([incident.pk]),
        "bisect_gate": _bisect_gate(incident),
        "bisect_command": COMMAND,
    }


@require_POST
def branch_ci_bisect(request: HttpRequest, incident_id: int) -> HttpResponse:
    """ "Bisect": re-run only the failed part on the range until one commit is to blame."""
    from franktheunicorn.core.models import BranchCIIncident
    from franktheunicorn.security.queue import queue_branch_ci_bisect

    incident = get_object_or_404(
        BranchCIIncident.objects.select_related("series", "project"), pk=incident_id
    )
    gate = _bisect_gate(incident)
    if gate:
        messages.error(request, gate)
    elif queue_branch_ci_bisect(incident.pk):
        messages.success(
            request,
            "Queued the bisect for the worker. Each step is one container run of the failed "
            "part; this page shows the steps as they finish.",
        )
    else:
        messages.info(request, "A bisect of this incident is already queued or running.")
    return redirect(reverse("dashboard:branch_ci_detail", args=[incident.pk]))


@require_POST
def branch_ci_check_now(request: HttpRequest) -> HttpResponse:
    """ "Check now": sweep every enabled project's branches, due or not (worker command)."""
    from franktheunicorn.security.queue import PRIORITY_INTERACTIVE, queue_branch_ci_sweep

    if queue_branch_ci_sweep(priority=PRIORITY_INTERACTIVE, force=True):
        messages.success(
            request,
            "Queued a branch-CI sweep of every project with branch_ci.enabled. Reload in a "
            "minute; a new breakage is dug into and alerted from the same sweep.",
        )
    else:
        messages.info(request, "A branch-CI sweep is already queued or running.")
    return redirect(reverse("dashboard:branch_ci_list"))


@require_POST
def branch_ci_redig(request: HttpRequest, incident_id: int) -> HttpResponse:
    """ "Dig again": re-read the failed jobs and the suspects, ask the model again."""
    from franktheunicorn.core.models import BranchCIIncident
    from franktheunicorn.security.queue import queue_branch_ci_dig

    incident = get_object_or_404(BranchCIIncident, pk=incident_id)
    if queue_branch_ci_dig(incident.pk):
        messages.success(request, "Queued the dig for the worker; reload in a minute.")
    else:
        messages.info(request, "A dig of this incident is already queued or running.")
    return redirect(reverse("dashboard:branch_ci_detail", args=[incident.pk]))


@require_POST
def branch_ci_verdict(request: HttpRequest, incident_id: int) -> HttpResponse:
    """The operator's call. "Flake" / "real" teach ``CICheckHistory`` about the jobs."""
    from franktheunicorn.core.models import BranchCIIncident
    from franktheunicorn.review.branch_ci import record_verdict

    incident = get_object_or_404(
        BranchCIIncident.objects.select_related("series", "project"), pk=incident_id
    )
    verdict = request.POST.get("verdict", "")
    note = request.POST.get("note", "").strip()[:2000]
    try:
        record_verdict(incident, verdict, note)
    except ValueError:
        messages.error(request, f"Unknown verdict {verdict!r}.")
    else:
        label = dict(BranchCIIncident.VERDICT_CHOICES).get(verdict, verdict)
        messages.success(
            request,
            f"Recorded: {label}."
            + (
                " Counted against the failed jobs in the flake history, which the CI Failures "
                "queue reads too."
                if verdict in ("flake", "real")
                else ""
            ),
        )
    return redirect(reverse("dashboard:branch_ci_detail", args=[incident.pk]))
