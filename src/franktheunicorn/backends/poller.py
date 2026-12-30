"""
PR polling service.

Loads configured projects, fetches PRs from a forge backend, scores them,
and stores results in the database. Works with any ``ForgeClient``
(GitHub, Forgejo, mock).
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from django.db import transaction
from django.utils import timezone

from franktheunicorn.backends.base import MAX_LISTED_PULL_REQUESTS, ForgeClient
from franktheunicorn.config.models import MergeIntentConfig, ProjectConfig
from franktheunicorn.core.concurrency import map_ordered
from franktheunicorn.core.models import Project, PullRequest, ReviewDraft
from franktheunicorn.core.session_detector import detect_agent_session
from franktheunicorn.scoring.areas import match_pr_areas
from franktheunicorn.scoring.attention import ATTENTION_FIELDS, apply_attention, read_attention
from franktheunicorn.scoring.merge_readiness import (
    LISTED_VERDICTS,
    READINESS_UPDATE_FIELDS,
    clear_merge_readiness,
    refresh_merge_readiness,
    refresh_review_and_ci_state,
)
from franktheunicorn.scoring.scorer import score_pull_request_from_model
from franktheunicorn.worker.merge_intent import (
    MERGE_INTENT_FIELDS,
    MergeIntent,
    apply_merge_intent,
    count_approvals,
    detect_merge_intent,
)

logger = logging.getLogger(__name__)

# YAML governance value → Project.project_type choice.
_GOVERNANCE_TO_PROJECT_TYPE = {"asf": "asf", "personal": "personal", "corporate": "org"}

#: Projects this process has already warned are configured-but-disabled. The
#: warning is for the operator who just switched one off, not for every poll
#: cycle afterwards.
_warned_disabled_projects: set[tuple[str, str]] = set()

# Stored fields the (free) open-PR listing payload can be compared against,
# so a routing-relevant edit is never skipped as "unchanged".
_LISTING_FIELDS = (
    "title",
    "body",
    "state",
    "is_draft",
    "labels",
    "requested_reviewers",
    "assignees",
    "head_sha",
)

# What the unchanged-PR skip reads off a stored row (see _needs_refresh).
_KNOWN_FIELDS = (
    "id",
    "number",
    "github_updated_at",
    "last_polled_at",
    "base_sha",
    "score_breakdown",
    "is_operator_pr",
    "merge_readiness_verdict",
    "rebase_requested_sha",
    "ci_status",
    "is_mentioned",
    "merge_intent",
    "author",
    *_LISTING_FIELDS,
)

# Ceiling on how long the operator's own PRs may go without a full refresh,
# regardless of poll_refresh_hours: shepherding and the merge queue read
# pr.mergeable, which only the per-PR detail call updates.
_OPERATOR_PR_REFRESH_HOURS = 1

# The same ceiling for almost-ready candidates and PRs we asked to rebase: a
# check finishing does not bump the PR's updated_at, so without this a merge
# candidate whose CI went green at 09:05 showed "CI still running" until the
# next day. Candidates are a handful of rows; PRs with CI merely pending are
# many more, so they get a longer window.
_CANDIDATE_REFRESH_HOURS = 1
_CI_PENDING_REFRESH_HOURS = 6

# Consecutive per-PR refresh failures before abandoning the project this cycle.
# The three network calls are caught individually, so what reaches the guard is
# the DB or the scorer — usually project-wide, and 1000 PRs of doomed API calls
# per cycle is a worse failure than stopping early.
_MAX_CONSECUTIVE_REFRESH_FAILURES = 5

_CONTRIBUTORS_CACHE_FETCHED = "fetched"
_CONTRIBUTORS_CACHE_EMPTY = "empty"
_CONTRIBUTORS_CACHE_FAILED = "failed"


def _project_row(project_config: ProjectConfig) -> Project:
    """The configured project's row, created (enabled) if this is its first sight."""
    shared = {
        "review_context": project_config.review_context,
        # Sync the dashboard's type filter from YAML governance — nothing
        # else ever wrote this field, so the filter was dead on arrival.
        "project_type": _GOVERNANCE_TO_PROJECT_TYPE.get(project_config.governance, "personal"),
    }
    project, _created = Project.objects.update_or_create(
        owner=project_config.owner,
        repo=project_config.repo,
        # ``enabled`` in create_defaults, not defaults: Django applies defaults on
        # update too, so putting it there re-enabled the row on every cycle and
        # made the admin's own toggle write-only. A row created here is enabled
        # because a config exists for it; a row an operator switched off stays off.
        create_defaults={**shared, "enabled": True},
        defaults=shared,
    )
    return project


def _known_rows(project: Project, numbers: Sequence[int]) -> dict[int, dict[str, Any]]:
    """What we already know about *numbers*, for the unchanged-PR skip.

    Scoped to the PRs asked about — a long-lived project accumulates every PR it
    has ever ingested, and score_breakdown is a JSONField that has to be
    deserialized per row.
    """
    return {
        row["number"]: row
        for row in PullRequest.objects.filter(project=project, number__in=list(numbers)).values(
            *_KNOWN_FIELDS
        )
    }


def poll_project(
    client: ForgeClient,
    project_config: ProjectConfig,
    operator_username: str,
    *,
    repo_path: Path | None = None,
    skipped_prs: list[PullRequest] | None = None,
    merge_intent: MergeIntentConfig | None = None,
    concurrency: int = 1,
) -> list[PullRequest]:
    """
    Poll a single project for PRs, score them, and store in the DB.

    The changed PRs are refreshed *concurrency* at a time
    (``worker_pool.refresh_concurrency``); 1 is one at a time on this thread.

    If repo_path is provided and points to a valid git clone, blame data
    is fetched for changed files and passed to the scorer.

    *merge_intent* says whose approvals put a PR in the intending-to-merge
    queue; ``None`` means the defaults, i.e. the operator's own.

    Returns the list of PullRequest objects that were created or updated.
    PRs skipped as unchanged are not in the returned list; pass a list as
    *skipped_prs* to collect them. Callers that treat "not returned" as "never
    seen" need that — the review backfill would otherwise review every skipped
    PR, and the shepherding / dependency-changelog passes would ignore them.
    """
    project = _project_row(project_config)
    if not project.enabled:
        # Configured and disabled is a legitimate state, and also invisible: every
        # view gates on enabled AND configured. Said out loud, because the way this
        # is usually reached is an ad-hoc ingest creating the row before the config
        # existed, and then there is no symptom at all.
        #
        # Once per process, not once per cycle: after the first telling, a
        # deliberately-disabled project is a WARNING every few minutes forever,
        # which is how the one useful warning gets lost in the noise.
        key = (project_config.owner, project_config.repo)
        if key not in _warned_disabled_projects:
            _warned_disabled_projects.add(key)
            logger.warning(
                "%s/%s has a config but its Project row is disabled, so it stays off the "
                "dashboard. Re-enable it in the admin or run manage.py add_project.",
                project_config.owner,
                project_config.repo,
            )

    logger.debug("Listing pull requests for %s/%s ...", project_config.owner, project_config.repo)
    raw_prs = client.list_pull_requests(project_config.owner, project_config.repo)
    logger.debug(
        "GitHub returned %d open PR(s) for %s/%s",
        len(raw_prs),
        project_config.owner,
        project_config.repo,
    )

    _refresh_contributors_cache(client, project, project_config.owner, project_config.repo)

    # Rows for PRs that vanished from the open listing were closed or merged
    # upstream; polling only ever lists open PRs, so nothing else would clear
    # them and they linger in the dashboard queues forever.
    closed_count = _close_missing_pull_requests(project, raw_prs, client)
    if closed_count:
        logger.info(
            "Polled %s: %d PR(s) closed upstream, dropped from the queues",
            project.full_name,
            closed_count,
        )

    # Snapshot of what we already know, for the unchanged-PR skip below.
    # Scoped to the PRs actually listed — a long-lived project accumulates
    # every PR it has ever ingested, and score_breakdown is a JSONField that
    # has to be deserialized per row.
    listed_numbers = [pr_data["number"] for pr_data in raw_prs if pr_data.get("number")]
    known = _known_rows(project, listed_numbers)

    results: list[PullRequest] = []
    skipped_numbers: list[int] = []
    consecutive_failures = 0

    # Decide first (free: the listing is in hand), then spend the per-PR calls on
    # up to *concurrency* PRs at once. Outcomes come back in listing order, so the
    # consecutive-failure guard below counts exactly what it counted serially.
    to_refresh: list[dict[str, Any]] = []
    # Refreshed PRs with an unchanged one before them in the listing. A skip
    # resets the failure run: in the steady state almost every PR is skipped, and
    # counting only across failures meant five bad rows scattered anywhere in a
    # 900-PR listing tripped the bail-out and abandoned every PR after the fifth,
    # deterministically and for good, since the listing order is stable and the
    # same rows fail next cycle. Those PRs reached neither results nor
    # skipped_prs, so the worker dropped them from the whole cycle: no review, no
    # shepherding, no dependency pass.
    after_skip: set[int] = set()
    skipped_since_last = False
    for pr_data in raw_prs:
        if _needs_refresh(known.get(pr_data["number"]), pr_data, project_config.poll_refresh_hours):
            if skipped_since_last:
                after_skip.add(pr_data["number"])
            skipped_since_last = False
            to_refresh.append(pr_data)
        else:
            skipped_since_last = True
            skipped_numbers.append(pr_data["number"])
            logger.debug("PR #%d unchanged since last poll; skipping", pr_data["number"])

    def refresh(pr_data: dict[str, Any]) -> PullRequest:
        try:
            return _refresh_pull_request(
                client,
                project,
                project_config,
                pr_data,
                operator_username,
                repo_path,
                merge_intent=merge_intent,
            )
        except Exception:
            # Rewound on the thread that failed, before the outcome is read: a
            # refresh still in flight when the guard below gives up is finished
            # (and rewound if it failed) before map_ordered lets go of it.
            _rewind_refresh_marker(project, pr_data["number"], known.get(pr_data["number"]))
            raise

    outcomes = map_ordered(refresh, to_refresh, concurrency, name="poll")
    for outcome in outcomes:
        pr_data = outcome.item
        pr_number: int = pr_data["number"]
        if pr_number in after_skip:
            consecutive_failures = 0
        if outcome.error is not None:
            # Per-PR, not per-project: this used to raise out of poll_project, and
            # every PR after the bad one went unpolled.
            logger.error(
                "Could not refresh PR #%d for %s; skipping it this cycle",
                pr_number,
                project.full_name,
                exc_info=outcome.error,
            )
            consecutive_failures += 1
            if consecutive_failures >= _MAX_CONSECUTIVE_REFRESH_FAILURES:
                # Hand the untouched tail back as skipped. Bailing out is about not
                # spending API calls on a project that's failing everything — it is
                # not a reason to drop those PRs from the cycle, which is exactly
                # the cycle-wide loss the counter-reset above exists to prevent:
                # rows in neither results nor skipped_numbers never reach
                # skipped_prs, so the worker gives them no review, no shepherding
                # and no dependency pass. Their stored state is still perfectly
                # usable by every pass that doesn't re-fetch.
                # Closing the iterator cancels what hasn't started and waits out
                # what has; those few in-flight rows are handed back as skipped
                # too — whatever they wrote, the stored state is usable.
                outcomes.close()
                remaining = [
                    d["number"]
                    for d in to_refresh[to_refresh.index(pr_data) + 1 :]
                    if d.get("number") is not None
                ]
                skipped_numbers.extend(remaining)
                logger.error(
                    "Giving up on %s after %d consecutive refresh failures; "
                    "%d PR(s) left unrefreshed this cycle",
                    project.full_name,
                    consecutive_failures,
                    len(remaining),
                )
                break
            continue

        consecutive_failures = 0
        assert outcome.result is not None
        results.append(outcome.result)

    _reroute_pull_requests(results, operator_username, project_config)

    if skipped_prs is not None and skipped_numbers:
        # Hand the skipped rows back so cycle-level passes that only needed the
        # existing state — shepherding, dependency changelogs — still see them.
        skipped_prs.extend(PullRequest.objects.filter(project=project, number__in=skipped_numbers))

    queue_summary: dict[str, int] = {}
    for pr in results:
        queue_summary[pr.queue] = queue_summary.get(pr.queue, 0) + 1
    queue_str = ", ".join(f"{q}={n}" for q, n in sorted(queue_summary.items()))
    logger.info(
        "Polled %s: %d PRs ingested/updated, %d unchanged and skipped (%s)",
        project.full_name,
        len(results),
        len(skipped_numbers),
        queue_str or "none",
    )
    return results


#: (project pk, PR number) of every refresh running right now, on any thread.
#: The watcher runs beside the cycle and skips a PR the poll or the operator
#: scan is already refreshing: two refreshes of one row at once both spend the
#: per-PR reads and race on the final save.
_refreshes_in_flight: set[tuple[int, int]] = set()
_refreshes_lock = threading.Lock()


def refresh_in_progress(project: Project, pr_number: int) -> bool:
    """Whether some thread is refreshing *pr_number* right now."""
    with _refreshes_lock:
        return (project.pk, pr_number) in _refreshes_in_flight


def _refresh_pull_request(
    client: ForgeClient,
    project: Project,
    project_config: ProjectConfig,
    pr_data: dict[str, Any],
    operator_username: str,
    repo_path: Path | None,
    *,
    merge_intent: MergeIntentConfig | None = None,
    pr_detail: dict[str, Any] | None = None,
) -> PullRequest:
    """``_refresh_one_pull_request``, registered in ``_refreshes_in_flight`` while it runs.

    Advisory: a refresh that finds the PR already registered still runs (the
    poll must not drop a PR from its cycle); it is the watcher that checks
    :func:`refresh_in_progress` first and stands aside.
    """
    key = (project.pk, int(pr_data["number"]))
    with _refreshes_lock:
        owned = key not in _refreshes_in_flight
        _refreshes_in_flight.add(key)
    try:
        return _refresh_one_pull_request(
            client,
            project,
            project_config,
            pr_data,
            operator_username,
            repo_path,
            merge_intent=merge_intent,
            pr_detail=pr_detail,
        )
    finally:
        if owned:
            with _refreshes_lock:
                _refreshes_in_flight.discard(key)


def _refresh_one_pull_request(
    client: ForgeClient,
    project: Project,
    project_config: ProjectConfig,
    pr_data: dict[str, Any],
    operator_username: str,
    repo_path: Path | None,
    *,
    merge_intent: MergeIntentConfig | None = None,
    pr_detail: dict[str, Any] | None = None,
) -> PullRequest:
    """Spend the per-PR API calls on one PR: upsert, enrich, score, route.

    Was inline in ``poll_project``'s loop; extracted so it fits in one
    try/except. See the guard at the call site.

    *pr_detail* is the PR's detail payload when the caller already fetched it
    (the operator scan starts from a search hit, which has no refs, so it has
    to): the refresh then skips its own detail read.
    """
    pr_number: int = pr_data["number"]
    logger.debug("Fetching changed files for PR #%d ...", pr_number)

    # Fetch changed files for scoring. On failure pass None (not []) so
    # the upsert preserves any previously-ingested file list instead of
    # wiping it during a rate-limit window.
    changed_files: list[str] | None
    try:
        files_data = client.get_pull_request_files(
            project_config.owner, project_config.repo, pr_number
        )
        changed_files = [f["filename"] for f in files_data]
        logger.debug("PR #%d touches %d file(s)", pr_number, len(changed_files))
    except Exception:
        logger.warning("Could not fetch files for PR #%d; preserving existing list", pr_number)
        changed_files = None

    pr_obj = _upsert_pull_request(project, pr_data, changed_files)

    # Fetch PR detail (includes mergeable status + base/head refs).
    detail: dict[str, Any] = pr_detail or {}
    try:
        if pr_detail is None:
            detail = client.get_pull_request(project_config.owner, project_config.repo, pr_number)
        raw_mergeable = detail.get("mergeable")
        if isinstance(raw_mergeable, bool):
            pr_obj.mergeable = raw_mergeable
        # The list endpoint doesn't carry diff stats, so every
        # list-ingested PR showed up on the dashboard as "0+ / 0-". The
        # detail response has them — keep them.
        raw_additions = detail.get("additions")
        raw_deletions = detail.get("deletions")
        if isinstance(raw_additions, int):
            pr_obj.additions = raw_additions
        if isinstance(raw_deletions, int):
            pr_obj.deletions = raw_deletions
    except Exception:
        logger.debug("Could not fetch PR detail for #%d", pr_number)

    # Extract base/head SHAs and branch refs for blame (v1.25).
    base_sha = ""
    head_sha = ""
    base_branch = ""
    head_branch = ""
    fork_clone_url = ""
    base_data = detail.get("base")
    head_data = detail.get("head")
    if isinstance(base_data, dict):
        base_sha = base_data.get("sha", "")
        base_branch = base_data.get("ref", "")
    if isinstance(head_data, dict):
        head_sha = head_data.get("sha", "")
        head_branch = head_data.get("ref", "")
        head_repo_data = head_data.get("repo") or {}
        fork_clone_url_raw = head_repo_data.get("clone_url", "")
        head_full_name = head_repo_data.get("full_name", "")
        is_fork = head_repo_data.get("fork", False) or (
            bool(head_full_name)
            and head_full_name != f"{project_config.owner}/{project_config.repo}"
        )
        fork_clone_url = fork_clone_url_raw if is_fork else ""

    # Persist SHAs on the PR so downstream consumers (differential test
    # runner, blame, etc.) don't need to re-hit the GitHub API.
    # A new head is a push. Re-review it when the PR has moved recently;
    # an untouched PR from last year is not worth another agent run.
    previous_head = pr_obj.head_sha
    if (
        head_sha
        and previous_head
        and head_sha != previous_head
        and activity_is_recent(pr_obj.github_updated_at, project_config.review_activity_days)
    ):
        _mark_reviews_stale(pr_obj)
    if base_sha and pr_obj.base_sha != base_sha:
        pr_obj.base_sha = base_sha
    # When we first saw this head: now, on creation or on a push. The
    # re-review debounce measures the quiet window from here; an unchanged
    # head keeps its original stamp. Rows that predate the field are stamped
    # on their next refresh (a one-time window), and NULL only ever means
    # "not refreshed since tracking existed" — never "settling forever".
    head_is_new = bool(head_sha) and pr_obj.head_sha != head_sha
    if head_is_new:
        pr_obj.head_sha = head_sha
        # A push invalidates the stored CI verdict. Cleared here, not where
        # the fresh one is read, so a failed read leaves "unknown" and never
        # an old head's "pass" that the merge queue would act on.
        pr_obj.ci_status = ""
    if head_sha and (pr_obj.head_seen_at is None or head_is_new):
        pr_obj.head_seen_at = timezone.now()
    if head_branch and pr_obj.head_branch != head_branch:
        pr_obj.head_branch = head_branch
    if base_branch and pr_obj.base_branch != base_branch:
        pr_obj.base_branch = base_branch
    note_default_branch(project, detail)

    # Reviews and CI for the almost-ready-to-merge queue: three more read
    # calls, each degrading on its own (scoring/merge_readiness.py). The
    # merge-intent sync below reuses the reviews and, with checks read, skips
    # its own CI call.
    readiness_on = project_config.merge_readiness.enabled
    # The CI Failures queue (review/ci_failure.py) needs the same check runs on
    # the row and is switched independently: a project can classify red CI
    # without ranking merge candidates. Reading them here for either keeps it
    # one read, and the verdict below is still gated on readiness alone.
    ci_state_on = readiness_on or project_config.ci_failure.enabled
    reviews = refresh_review_and_ci_state(client, pr_obj, project_config) if ci_state_on else None

    # Fetch blame data if repo clone is available (v1.25).
    blame_data: list[dict[str, object]] | None = None
    if repo_path is not None and repo_path.is_dir() and changed_files and base_sha:
        try:
            from franktheunicorn.scoring.blame_fetcher import fetch_blame_for_files
            from franktheunicorn.worker.repo_manager import ensure_sha_fetched

            # Fetch refs if not available locally, then run blame.
            base_ok = ensure_sha_fetched(
                repo_path,
                base_sha,
                branch=base_branch,
                pr_number=pr_number,
            )
            head_ok = (
                ensure_sha_fetched(
                    repo_path,
                    head_sha,
                    branch=head_branch,
                    pr_number=pr_number,
                    fork_clone_url=fork_clone_url,
                )
                if head_sha
                else False
            )

            if base_ok and head_ok:
                blame_data = fetch_blame_for_files(
                    repo_path, changed_files, base_ref=base_sha, head_ref=head_sha
                )
            elif base_ok:
                # Head not available but base is — diff will be against
                # working tree. Only useful if repo happens to be on the
                # right branch, so log a warning.
                logger.debug(
                    "Head SHA %s not available locally for PR #%d; blame diff may be inaccurate",
                    head_sha[:12],
                    pr_number,
                )
                blame_data = fetch_blame_for_files(repo_path, changed_files, base_ref=base_sha)
            else:
                logger.debug(
                    "Base SHA %s not available locally for PR #%d; skipping blame",
                    base_sha[:12],
                    pr_number,
                )
        except Exception:
            logger.debug("Blame fetch failed for PR #%d", pr_number, exc_info=True)

    # Fetch CVE-affected files from git history.
    cve_affected_files: list[str] | None = None
    if repo_path is not None and repo_path.is_dir():
        try:
            from franktheunicorn.scoring.cve_history import fetch_cve_affected_files

            cve_affected_files = fetch_cve_affected_files(
                repo_path,
                governance=project_config.governance,
                extra_cve_files=project_config.cve_files,
            )
        except Exception:
            logger.debug("CVE history fetch failed for PR #%d", pr_number, exc_info=True)

    # Fetch all PR comments once: used for both mention scoring and
    # pending-response detection. The since filter is applied below only
    # for the author-reply subset.
    operator_review_posted_at: str | None = None
    author_replies: list[str] | None = None
    comment_bodies: list[str] | None = None
    comment_events: list[dict[str, str]] | None = None
    fetched_comments: list[dict[str, Any]] | None = None

    try:
        all_comments = client.get_issue_comments(
            project_config.owner,
            project_config.repo,
            pr_number,
        )
        fetched_comments = all_comments
        comment_bodies = [str(c.get("body", "")) for c in all_comments if c.get("body")]
        comment_events = _comment_events(all_comments)
        operator_review_posted_at, author_replies = _replies_since_posted_review(
            pr_obj, all_comments
        )
    except Exception:
        logger.debug("Could not fetch comments for PR #%d", pr_number)

    # One reviews read serves merge intent and attention when the readiness
    # read above did not already make it.
    reviews = _sync_attention(
        client, project_config.owner, project_config.repo, pr_obj, fetched_comments, reviews
    )

    # Has an approver already said yes? Reads the comments and reviews fetched
    # above; routes to the intending-to-merge queue below.
    _sync_merge_intent(
        client,
        project_config.owner,
        project_config.repo,
        pr_obj,
        operator_username,
        merge_intent,
        comments=fetched_comments,
        reviews=reviews,
        read_ci=not ci_state_on,
    )

    # Populate JIRA cache before scoring so JIRA-derived ranking signals are
    # available during normal poll-based ingest, not only during agent runs.
    try:
        from franktheunicorn.data_access.context_orchestrator import fetch_jira_context

        fetch_jira_context(pr_obj, project_config)
    except Exception:
        logger.debug("Could not fetch JIRA context for PR #%d", pr_number, exc_info=True)

    # Score the PR
    score, breakdown = score_pull_request_from_model(
        pr=pr_obj,
        project_config=project_config,
        operator_username=operator_username,
        blame_data=blame_data,
        cve_affected_files=cve_affected_files,
        operator_review_posted_at=operator_review_posted_at,
        author_replies_after_review=author_replies,
        comment_bodies=comment_bodies,
        comment_events=comment_events,
    )
    pr_obj.interest_score = score
    pr_obj.interest_score_raw = sum(breakdown.values())
    pr_obj.score_breakdown = breakdown
    # Marks a completed full refresh — this, not the auto_now updated_at,
    # is what the unchanged-PR skip times against.
    pr_obj.last_polled_at = timezone.now()

    # Compute moderation flags and route to queue (§2.2).
    _route_pr_to_queue(
        pr_obj,
        operator_username,
        list(project.contributors_cache or []),
        _has_contributor_evidence(project),
        project_config,
    )

    # CI-failure analysis runs just before readiness so classify_ci can read
    # its verdicts: Layer 1 compares the PR's failing checks against the base
    # branch, Layer 2 (opt-in) has an LLM read each still-unexplained failure.
    # Gated to merge candidates so it is not run on every failing PR on Spark.
    if readiness_on and _should_analyze_ci(pr_obj, project_config):
        _run_ci_analysis(pr_obj, client, project_config)

    # Merge readiness reads the routing flags and the fresh review/CI state,
    # so it goes last. The review pipeline re-evaluates after it runs, since
    # "your review found nothing serious" is one of the signals.
    if readiness_on:
        refresh_merge_readiness(pr_obj, project_config, operator_username, save=False)
    else:
        clear_merge_readiness(pr_obj)

    pr_obj.save(
        update_fields=[
            "interest_score",
            "interest_score_raw",
            "score_breakdown",
            "queue",
            "queues",
            "is_operator_pr",
            "is_new_contributor",
            "is_mentioned",
            "is_low_context",
            "is_likely_unowned",
            "areas_of_interest",
            "mergeable",
            "additions",
            "deletions",
            "base_sha",
            "head_sha",
            "head_branch",
            "base_branch",
            "last_polled_at",
            "title",
            "body",
            *READINESS_UPDATE_FIELDS,
            *MERGE_INTENT_FIELDS,
            *ATTENTION_FIELDS,
        ]
    )
    return pr_obj


def _rewind_refresh_marker(
    project: Project,
    pr_number: int,
    known: Mapping[str, object] | None,
) -> None:
    """Undo everything the failed refresh told ``_needs_refresh`` it had handled.

    ``_upsert_pull_request`` commits at the top of a refresh, ``last_polled_at``
    and the scores at the bottom. In between, the row claims to have seen the new
    version with none of the work done, so the next cycle reads "unchanged" and
    the change waits out ``poll_refresh_hours``.

    Every field the skip reads, not just the timestamp — a reviewer-add doesn't
    bump ``updated_at``. New rows need nothing: no ``base_sha`` or
    ``score_breakdown`` yet already counts as degraded.
    """
    if known is None:
        return
    prior = {"github_updated_at": known.get("github_updated_at")}
    # Everything except state. The open listing just told us this PR is open, so
    # restoring a stored "closed" writes a value we know to be false: the row then
    # hides from _backfill_unreviewed_prs and the dashboard queues, and
    # _close_missing_pull_requests only ever closes, so nothing corrects it until
    # a refresh succeeds. The github_updated_at rewind alone already forces the
    # re-poll, which is the point of this function.
    prior.update({f: known.get(f) for f in _LISTING_FIELDS if f != "state"})
    try:
        PullRequest.objects.filter(project=project, number=pr_number).update(**prior)
    except Exception:
        # A DB that just refused the refresh may refuse this too. Losing the
        # rewind delays a re-poll; raising would cost the rest of the project.
        logger.warning(
            "Could not rewind the refresh marker for PR #%d; it may not re-poll "
            "until poll_refresh_hours lapses",
            pr_number,
            exc_info=True,
        )


def _needs_refresh(
    known: Mapping[str, object] | None,
    pr_data: dict[str, Any],
    refresh_hours: int,
    *,
    partial: bool = False,
    timer: bool = True,
) -> bool:
    """Decide whether *pr_data* is worth spending per-PR API calls on.

    A PR is refreshed when it's new, when anything visible in the (already
    fetched, therefore free) listing payload moved, when the stored row is
    incomplete because an earlier cycle was cut short, or when the last full
    refresh is old enough that state the listing can't see may have drifted.

    *partial* is for a payload that carries only some of the listing's fields —
    a search hit has no head and no requested reviewers — and compares only the
    fields it has, rather than reading every absent one as a change.

    ``timer=False`` asks only "did it move?": no refresh timer, no
    finishing of degraded rows, and ``refresh_hours <= 0`` doesn't mean
    "always". The watcher re-reads a two-minute overlap every minute; with
    either of those on, the last PR to move in a quiet repo would be refreshed
    every minute until something newer did — and an empty ``score_breakdown``,
    which reads as degraded, is also just a PR no scoring signal fired on.
    """
    if known is None or (timer and refresh_hours <= 0):
        return True

    # A degraded row from an earlier scrape fallback or interrupted cycle:
    # finish the job. (The cycle's job, not the watcher's.)
    if timer and (not known.get("base_sha") or not known.get("score_breakdown")):
        return True

    upstream_updated = _parse_github_datetime(pr_data.get("updated_at"))
    stored_updated = known.get("github_updated_at")
    if upstream_updated is None or not isinstance(stored_updated, datetime):
        return True
    if upstream_updated != stored_updated:
        return True

    # updated_at is the forge's summary of "something happened", but don't
    # trust it alone — reviewer/label/title edits drive routing, and the
    # listing already told us about them for free.
    for field_name, listed in _listing_values(pr_data, partial=partial).items():
        if listed != known.get(field_name):
            return True

    # Some state moves without touching the PR at all: mergeable flips when the
    # base branch advances, and staleness/waiting-on-author age on their own.
    # Only the per-PR detail call sees that, so re-poll on a timer. The
    # operator's own PRs get a much shorter one — shepherding and the merge
    # queue are built on pr.mergeable, and they're a handful of rows, not the
    # whole repo.
    if not timer:
        return False
    last_polled = known.get("last_polled_at")
    if not isinstance(last_polled, datetime):
        return True
    window = refresh_hours
    if known.get("is_operator_pr"):
        window = min(refresh_hours, _OPERATOR_PR_REFRESH_HOURS)
    # An almost-ready candidate, or a PR we asked to rebase, is waiting on CI
    # that reports nowhere the listing can see. Pending CI on everything else
    # gets a longer window: on a busy repo that is most of the open PRs.
    if known.get("merge_readiness_verdict") in LISTED_VERDICTS or known.get("rebase_requested_sha"):
        window = min(window, _CANDIDATE_REFRESH_HOURS)
    elif known.get("ci_status") == "pending":
        window = min(window, _CI_PENDING_REFRESH_HOURS)
    return timezone.now() - last_polled >= timedelta(hours=window)


def activity_is_recent(when: datetime | None, days: int) -> bool:
    """True when *when* is inside the last *days* days.

    ``days <= 0`` is no limit. A missing timestamp counts as recent: a push
    we can see should not be dropped because the listing forgot a clock.
    """
    if days <= 0 or when is None:
        return True
    if timezone.is_naive(when):
        when = timezone.make_aware(when, UTC)
    return timezone.now() - when <= timedelta(days=days)


def _listed_head_sha(pr_data: dict[str, Any]) -> str:
    """Head SHA from a listing payload, or "" when the listing has no head."""
    head = pr_data.get("head")
    if isinstance(head, dict):
        return str(head.get("sha") or "")
    return ""


def _listing_values(pr_data: dict[str, Any], *, partial: bool = False) -> dict[str, Any]:
    """Project a listing payload onto the stored fields it can be compared to.

    ``head_sha`` is included only when the listing actually carries one. An
    empty comparison would treat every stored SHA as a change. With *partial*
    the same goes for every field: one the payload doesn't carry is left out.
    """
    values: dict[str, Any] = {
        "title": pr_data.get("title", ""),
        "body": pr_data.get("body") or "",
        "state": pr_data.get("state", "open"),
        "is_draft": pr_data.get("draft", False),
        "labels": [lbl.get("name", "") for lbl in pr_data.get("labels", [])],
        "requested_reviewers": [r.get("login", "") for r in pr_data.get("requested_reviewers", [])],
        "assignees": [a.get("login", "") for a in pr_data.get("assignees", [])],
    }
    head_sha = _listed_head_sha(pr_data)
    if head_sha:
        values["head_sha"] = head_sha
    if partial:
        values = {
            field: value
            for field, value in values.items()
            if _PAYLOAD_KEY.get(field, field) in pr_data
        }
    return values


#: Stored field → the payload key it is read from, where they differ.
_PAYLOAD_KEY = {"is_draft": "draft", "head_sha": "head"}


def _mark_reviews_stale(pr_obj: PullRequest) -> None:
    """The commits these reviews read are no longer the PR head.

    Written here with a targeted ``update()`` rather than left for the refresh's
    ``save(update_fields=...)`` at the bottom of ``_refresh_pull_request``. The
    interactive drain runs ``run_agents`` concurrently with the poll cycle, and
    ``record_agent_run`` is a read-modify-write of this same field: carrying the
    dict loaded at the top of the refresh past the detail/comments/blame fetches
    and writing it back would drop a run recorded in that window, and the next
    cycle would re-run the whole pipeline at full cost to rediscover it.
    """
    # Re-read for the same reason record_agent_run does: the dict loaded by
    # _upsert_pull_request is a PR-detail and a changed-files fetch old by now,
    # and a run recorded in that window belongs in the merge.
    stored = None
    if pr_obj.pk:
        stored = (
            PullRequest.objects.filter(pk=pr_obj.pk).values_list("agent_runs", flat=True).first()
        )
    runs = dict(stored or pr_obj.agent_runs or {})
    updated: dict[str, object] = {}
    changed = False
    for source, info in runs.items():
        if isinstance(info, dict) and not info.get("stale"):
            updated[source] = {**info, "stale": True}
            changed = True
        else:
            updated[source] = info
    if not changed:
        return
    pr_obj.agent_runs = updated
    if pr_obj.pk:
        PullRequest.objects.filter(pk=pr_obj.pk).update(agent_runs=updated)


def _replies_since_posted_review(
    pr_obj: PullRequest, comments: list[dict[str, Any]]
) -> tuple[str | None, list[str] | None]:
    """When the operator's latest review on *pr_obj* was posted, and when the
    author commented since: the pending-response signal's two inputs. Both
    ``None`` while nothing has been posted."""
    latest_posted_at = (
        ReviewDraft.objects.filter(pull_request=pr_obj, status="posted", posted_at__isnull=False)
        .order_by("-posted_at")
        .values_list("posted_at", flat=True)
        .first()
    )
    if latest_posted_at is None:
        return None, None
    posted_at = latest_posted_at.isoformat()
    pr_author = pr_obj.author.lower()
    return posted_at, [
        c["created_at"]
        for c in comments
        if c.get("user", {}).get("login", "").lower() == pr_author
        and c.get("created_at", "") >= posted_at
    ]


def _comment_events(comments: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Who said what, when, in posting order: the "whose court is the ball in"
    signal needs the last human speaker, not just the words."""
    return sorted(
        (
            {
                "author": str((c.get("user") or {}).get("login", "")),
                "body": str(c.get("body", "") or ""),
                "created_at": str(c.get("created_at", "") or ""),
            }
            for c in comments
        ),
        key=lambda e: e["created_at"],
    )


def _read_reviews(
    client: ForgeClient, owner: str, repo: str, pr_number: int
) -> list[dict[str, Any]] | None:
    """The PR's reviews, or ``None`` when they could not be read."""
    try:
        return client.list_pull_request_reviews(owner, repo, pr_number)
    except Exception:
        logger.debug("Could not fetch reviews for PR #%d", pr_number, exc_info=True)
        return None


def _attention_settings() -> tuple[bool, list[str]]:
    """``(wanted, ignore_logins)`` from operator.yaml's ``attention`` block.

    Wanted while either tab that reads it is enabled (the default). An
    unreadable config counts as the defaults.
    """
    try:
        from franktheunicorn.config.loader import get_operator_config
        from franktheunicorn.config.models import AttentionConfig

        attention = get_operator_config().attention
        if isinstance(attention, AttentionConfig):
            wanted = attention.small_old.enabled or attention.seeking_review.enabled
            return wanted, list(attention.ignore_logins)
    except Exception:
        logger.debug("Could not read the attention config", exc_info=True)
    return True, []


def _sync_attention(
    client: ForgeClient,
    owner: str,
    repo: str,
    pr_obj: PullRequest,
    comments: list[dict[str, Any]] | None,
    reviews: list[dict[str, Any]] | None,
) -> list[dict[str, Any]] | None:
    """Who looked at the PR and which of the author's asks nobody answered
    (scoring/attention.py), onto the row. Not saved.

    Returns the reviews, read here when the caller had none, so the
    merge-intent sync that follows does not read them again. With both
    attention tabs switched off nothing is read or written: the reviews call
    is then merge intent's alone to make, or not.

    Needs both reads: with either missing the stored answer stands, because
    half a conversation reads as "nobody ever reviewed this" and that is the
    one thing the Small & Old and Asking for Review tabs must not get wrong.
    """
    wanted, ignore = _attention_settings()
    if not wanted:
        return reviews
    if reviews is None:
        reviews = _read_reviews(client, owner, repo, pr_obj.number)
    if comments is None or reviews is None:
        logger.debug(
            "Attention for PR #%d not refreshed: %s unread this refresh",
            pr_obj.number,
            "comments" if comments is None else "reviews",
        )
        return reviews
    apply_attention(pr_obj, read_attention(pr_obj.author, comments, reviews, ignore=ignore))
    return reviews


def _sync_merge_intent(
    client: ForgeClient,
    owner: str,
    repo: str,
    pr_obj: PullRequest,
    operator_username: str,
    config: MergeIntentConfig | None,
    *,
    comments: list[dict[str, Any]] | None = None,
    reviews: list[dict[str, Any]] | None = None,
    read_ci: bool = True,
) -> None:
    """Refresh the PR's merge intent, approval count and (when queued) CI status.

    One reviews read per PR; *comments* and *reviews* are passed in when the
    caller already fetched them, and ``read_ci=False`` when the merge-readiness
    checks read already set ``ci_status``. A failed read leaves the stored
    answer standing rather than clearing it — a rate-limit window must not
    empty the queue. The CI read is
    spent only on PRs that need it (queued, or the operator's own, which the
    merge queue reads), since it is two more calls per PR.
    """
    config = config or MergeIntentConfig()
    if not config.enabled:
        # Off means off for rows classified before it was switched off too:
        # routing reads the stored field, so leaving it would keep them in a
        # queue nothing can clear them from.
        apply_merge_intent(pr_obj, MergeIntent())
        return
    approvers = config.approvers_for(operator_username)
    if not approvers:
        logger.debug("Merge intent skipped for PR #%d: no approvers configured", pr_obj.number)
        return

    if reviews is None:
        try:
            reviews = client.list_pull_request_reviews(owner, repo, pr_obj.number)
        except Exception:
            logger.debug("Could not fetch reviews for PR #%d", pr_obj.number, exc_info=True)
            return
    if comments is None:
        try:
            comments = client.get_issue_comments(owner, repo, pr_obj.number)
        except Exception:
            # Same rule as the reviews read: no comments means no answer, not
            # "no approval" — an empty list here would clear a comment-based
            # intent on every rate-limited cycle.
            logger.debug("Could not fetch comments for PR #%d", pr_obj.number, exc_info=True)
            return

    intent = detect_merge_intent(reviews, comments, approvers)
    changed = apply_merge_intent(pr_obj, intent)
    if "merge_intent" in changed:
        logger.info(
            "PR #%d merge intent %s: %s",
            pr_obj.number,
            intent.kind or "cleared",
            intent.excerpt[:80] if intent.excerpt else f"by {intent.by}",
        )
    pr_obj.approval_count = count_approvals(reviews, exclude=pr_obj.author)

    # By author rather than is_operator_pr, which routing sets after this runs.
    is_own = bool(operator_username) and pr_obj.author.lower() == operator_username.lower()
    if read_ci and config.track_ci and (intent.is_set or is_own) and pr_obj.head_sha:
        try:
            pr_obj.ci_status = client.get_commit_ci_status(owner, repo, pr_obj.head_sha)
        except Exception:
            logger.debug("Could not fetch CI status for PR #%d", pr_obj.number, exc_info=True)


def _close_missing_pull_requests(
    project: Project,
    raw_prs: list[dict[str, Any]],
    client: ForgeClient,
) -> int:
    """Mark open rows absent from the open-PR listing as closed.

    Returns the number of rows updated. Absence only means "closed upstream" if
    the listing was complete, so this refuses to act on anything it can't
    trust — a client that doesn't paginate to exhaustion, an empty result, a
    result assembled from the HTML-scrape fallback, or one at the pagination
    cap. Any of those would close PRs that are merely on a page we never
    fetched.
    """
    if not getattr(client, "lists_all_open_pull_requests", False):
        logger.debug(
            "Skipping closed-PR reap for %s — %s does not list every open PR",
            project.full_name,
            type(client).__name__,
        )
        return 0
    if not raw_prs:
        return 0
    if any(pr_data.get("_scraped") for pr_data in raw_prs):
        logger.debug(
            "Skipping closed-PR reap for %s — listing came from the scrape fallback",
            project.full_name,
        )
        return 0
    # A truncated listing (pagination cap) is also unsafe to reap against.
    if len(raw_prs) >= MAX_LISTED_PULL_REQUESTS:
        logger.warning(
            "Skipping closed-PR reap for %s — open-PR listing hit the %d-PR cap",
            project.full_name,
            MAX_LISTED_PULL_REQUESTS,
        )
        return 0

    open_numbers = {pr_data["number"] for pr_data in raw_prs if pr_data.get("number")}
    stale = PullRequest.objects.filter(project=project, state="open").exclude(
        number__in=open_numbers
    )
    return int(stale.update(state="closed", updated_at=timezone.now()))


def reap_closed_pull_requests(project_config: ProjectConfig, client: ForgeClient) -> int:
    """Re-list *project_config*'s open PRs and close the rows that vanished."""
    project = Project.objects.filter(
        owner=project_config.owner, repo=project_config.repo, enabled=True
    ).first()
    if project is None:
        return 0
    raw_prs = client.list_pull_requests(project_config.owner, project_config.repo)
    return _close_missing_pull_requests(project, raw_prs, client)


#: How many never-seen PRs one mid-cycle sync ingests per project. A handful open
#: in ten minutes; the cap is for a project that has never been polled at all,
#: whose whole backlog belongs to the regular poll rather than a mid-cycle pass.
MAX_MID_CYCLE_NEW_PRS = 20


def sync_open_pull_requests(
    project_config: ProjectConfig,
    client: ForgeClient,
    operator_username: str,
    *,
    repo_path: Path | None = None,
    merge_intent: MergeIntentConfig | None = None,
    concurrency: int = 1,
) -> tuple[int, list[PullRequest]]:
    """One open-PR listing: close the rows that left it, ingest the ones new to it.

    ``poll_project`` lists each project once at the top of a cycle, and a cycle
    that reviews Spark's backlog runs for hours — so a PR opened after the listing
    was invisible until the next one, which could be most of a day. The mid-cycle
    reap was already paying for a fresh listing every ten minutes and only reading
    it for closures. Returns ``(closed, new_prs)``; ``new_prs`` are the rows
    created here, newest first, for the caller to review.
    """
    project = Project.objects.filter(
        owner=project_config.owner, repo=project_config.repo, enabled=True
    ).first()
    if project is None:
        return 0, []
    raw_prs = client.list_pull_requests(project_config.owner, project_config.repo)
    closed = _close_missing_pull_requests(project, raw_prs, client)

    listed = {pr_data["number"]: pr_data for pr_data in raw_prs if pr_data.get("number")}
    known = set(
        PullRequest.objects.filter(project=project, number__in=list(listed)).values_list(
            "number", flat=True
        )
    )
    unseen = sorted((n for n in listed if n not in known), reverse=True)
    if len(unseen) > MAX_MID_CYCLE_NEW_PRS:
        logger.info(
            "%s: %d PR(s) new since the last listing; ingesting the newest %d mid-cycle, "
            "the rest wait for the next poll",
            project.full_name,
            len(unseen),
            MAX_MID_CYCLE_NEW_PRS,
        )
        unseen = unseen[:MAX_MID_CYCLE_NEW_PRS]

    def ingest(number: int) -> PullRequest:
        return _refresh_pull_request(
            client,
            project,
            project_config,
            listed[number],
            operator_username,
            repo_path,
            merge_intent=merge_intent,
        )

    new_prs: list[PullRequest] = []
    for outcome in map_ordered(ingest, unseen, concurrency, name="sync"):
        if outcome.error is not None:
            logger.error(
                "Could not ingest new PR #%d for %s mid-cycle",
                outcome.item,
                project.full_name,
                exc_info=outcome.error,
            )
        elif outcome.result is not None:
            new_prs.append(outcome.result)
    _reroute_pull_requests(new_prs, operator_username, project_config)
    return closed, new_prs


@dataclass
class RecentSync:
    """What one changed-since listing did for a project (see :func:`sync_recent_pull_requests`)."""

    #: Rows the listing showed closed or merged upstream, now closed here.
    closed: int = 0
    #: PRs seen for the first time (or reopened), ingested, newest first.
    new: list[PullRequest] = field(default_factory=list)
    #: Known open PRs a watched user is involved in that moved, refreshed.
    refreshed: list[PullRequest] = field(default_factory=list)
    #: Moved PRs nobody watched is involved in: left to the cycle's poll.
    deferred: int = 0
    #: Moved PRs another thread was refreshing at that moment.
    in_flight: int = 0
    #: The newest ``updated_at`` the listing carried.
    newest: datetime | None = None
    #: Where the next check should start: ``newest``, unless the refresh cap cut
    #: PRs off, in which case the newest of those — so they are read again rather
    #: than skipped past.
    resume_from: datetime | None = None
    #: False when more changed than one check reads (``UpdatedPullRequests``).
    complete: bool = True


def _is_watched_involvement(
    pr_data: dict[str, Any],
    known: Mapping[str, object] | None,
    watched: frozenset[str],
    team: frozenset[str] = frozenset(),
) -> bool:
    """Whether a moved PR is one somebody watched is waiting on.

    From the listing (free): authored by, review requested of, or assigned to a
    watched user, or authored by a ``team.members`` login (author only: a
    teammate's review requests are theirs to follow, and on a busy project
    would spend the per-check refresh budget). From the stored row: the
    operator's own, already mentioned, already approved or a merge candidate, or
    a PR we asked to rebase. A mention in a fresh comment is not visible in
    either — that is the notifications' and the search's job.
    """
    author = str((pr_data.get("user") or {}).get("login", "")).lower()
    if author in watched or author in team:
        return True
    for key in ("requested_reviewers", "assignees"):
        for person in pr_data.get(key) or []:
            if str(person.get("login", "")).lower() in watched:
                return True
    if known is None:
        return False
    return bool(
        known.get("is_operator_pr")
        or known.get("is_mentioned")
        or known.get("merge_intent")
        or known.get("rebase_requested_sha")
        or known.get("merge_readiness_verdict") in LISTED_VERDICTS
    )


def _close_from_listing(project: Project, closed_items: Sequence[dict[str, Any]]) -> int:
    """Close the open rows the listing says are closed, keeping when they merged.

    Positive evidence, unlike ``_close_missing_pull_requests``'s inference from
    absence — so it works on a repo past the listing cap and records
    ``merged_at``, which the absence path never could.
    """
    closed = 0
    for pr_data in closed_items:
        fields: dict[str, Any] = {"state": "closed", "updated_at": timezone.now()}
        merged_at = _parse_github_datetime(pr_data.get("merged_at"))
        if merged_at is not None:
            fields["merged_at"] = merged_at
        closed += PullRequest.objects.filter(
            project=project, number=pr_data["number"], state="open"
        ).update(**fields)
    return closed


def sync_recent_pull_requests(
    project_config: ProjectConfig,
    client: ForgeClient,
    operator_username: str,
    since: datetime | None,
    *,
    watched_users: Sequence[str] = (),
    team_members: Sequence[str] = (),
    repo_path: Path | None = None,
    merge_intent: MergeIntentConfig | None = None,
    concurrency: int = 1,
    max_refreshes: int = MAX_MID_CYCLE_NEW_PRS,
    max_pages: int = 10,
) -> RecentSync:
    """Act on what changed in a project since *since*: the watcher's one listing.

    New (or reopened) PRs are ingested, closed and merged ones closed, and moved
    PRs a watched user is involved in (or a teammate authored) refreshed — at most *max_refreshes* of
    those two together, newest first. Anything else that moved is counted as
    deferred and left to the cycle's poll: on Spark, refreshing every PR the
    moment a bot comments on it would spend most of the hourly quota.

    A project with no row yet is left to the regular poll, as the mid-cycle
    sync does: its whole backlog belongs to a full poll, not to a one-page check.
    """
    result = RecentSync()
    project = Project.objects.filter(
        owner=project_config.owner, repo=project_config.repo, enabled=True
    ).first()
    if project is None:
        return result
    listing = client.list_pull_requests_updated_since(
        project_config.owner, project_config.repo, since, max_pages=max_pages
    )
    result.complete = listing.complete
    stamps = [
        stamp
        for stamp in (_parse_github_datetime(i.get("updated_at")) for i in listing.items)
        if stamp is not None
    ]
    result.newest = result.resume_from = max(stamps, default=None)

    items = [i for i in listing.items if i.get("number")]
    result.closed = _close_from_listing(project, [i for i in items if i.get("state") != "open"])

    open_items = [i for i in items if i.get("state") == "open"]
    known = _known_rows(project, [i["number"] for i in open_items])
    watched = frozenset(u.lower() for u in [operator_username, *watched_users] if u)
    team = frozenset(u.lower() for u in team_members if u)
    new_numbers: set[int] = set()
    to_refresh: list[dict[str, Any]] = []
    for pr_data in open_items:
        row = known.get(pr_data["number"])
        # A row whose first refresh died after the upsert: no base_sha and never
        # polled. Finishing it is cheap and rare; the moved-test below would call
        # it unchanged. (A polled row with no base_sha is one whose detail read
        # keeps failing — that is the cycle's to retry, not every check's.)
        is_new = (
            row is None
            or row.get("state") != "open"
            or (not row.get("base_sha") and not row.get("last_polled_at"))
        )
        if not is_new and not _needs_refresh(
            row, pr_data, project_config.poll_refresh_hours, timer=False
        ):
            continue
        if not is_new and not _is_watched_involvement(pr_data, row, watched, team):
            result.deferred += 1
            continue
        if refresh_in_progress(project, pr_data["number"]):
            result.in_flight += 1
            continue
        if is_new:
            new_numbers.add(pr_data["number"])
        to_refresh.append(pr_data)
    if len(to_refresh) > max_refreshes:
        logger.info(
            "%s: %d moved PR(s) to refresh; refreshing the newest %d now, the rest wait for "
            "the poll (watch.max_refreshes_per_check)",
            project.full_name,
            len(to_refresh),
            max_refreshes,
        )
        result.deferred += len(to_refresh) - max_refreshes
        cut_from = _parse_github_datetime(to_refresh[max_refreshes].get("updated_at"))
        if cut_from is not None and result.resume_from is not None:
            result.resume_from = min(result.resume_from, cut_from)
        to_refresh = to_refresh[:max_refreshes]

    def refresh(pr_data: dict[str, Any]) -> PullRequest:
        try:
            return _refresh_pull_request(
                client,
                project,
                project_config,
                pr_data,
                operator_username,
                repo_path,
                merge_intent=merge_intent,
            )
        except Exception:
            _rewind_refresh_marker(project, pr_data["number"], known.get(pr_data["number"]))
            raise

    done: list[PullRequest] = []
    for outcome in map_ordered(refresh, to_refresh, concurrency, name="watch"):
        if outcome.error is not None:
            logger.warning(
                "Could not refresh PR #%d for %s from the watcher; the poll will retry it",
                outcome.item["number"],
                project.full_name,
                exc_info=outcome.error,
            )
            continue
        assert outcome.result is not None
        done.append(outcome.result)
    _reroute_pull_requests(done, operator_username, project_config)
    result.new = [pr for pr in done if pr.number in new_numbers]
    result.refreshed = [pr for pr in done if pr.number not in new_numbers]
    return result


class RefreshInProgressError(Exception):
    """Another thread is refreshing this PR right now; ask again shortly.

    Not "done": that refresh may have read the comments before the activity a
    notification is about, so the notification must be retried, not dropped.
    """


def refresh_notified_pull_request(
    client: ForgeClient,
    project_config: ProjectConfig,
    pr_number: int,
    operator_username: str,
    *,
    repo_path: Path | None = None,
    merge_intent: MergeIntentConfig | None = None,
) -> PullRequest | None:
    """Refresh a PR a notification pointed at; None when there was nothing to do.

    Raises :class:`RefreshInProgressError` when another thread is refreshing it.

    Reads the detail first. A closed PR closes its row (with ``merged_at``) and
    is not ingested if we never had it — a notification about a merged PR in a
    configured project is not a reason to start tracking it.
    """
    project = _project_row(project_config)
    if refresh_in_progress(project, pr_number):
        raise RefreshInProgressError(f"{project.full_name}#{pr_number}")
    detail = client.get_pull_request(project_config.owner, project_config.repo, pr_number)
    if detail.get("state") != "open" or detail.get("merged_at"):
        _close_from_listing(project, [{**detail, "number": pr_number}])
        return None
    pr = _refresh_pull_request(
        client,
        project,
        project_config,
        detail,
        operator_username,
        repo_path,
        merge_intent=merge_intent,
        pr_detail=detail,
    )
    _reroute_pull_requests([pr], operator_username, project_config)
    return pr


@dataclass
class SearchHitPlan:
    """Which of a project's search hits are worth a refresh, and which are not.

    ``refresh`` and ``unchanged`` keep the order the hits came in.
    """

    project: Project
    refresh: list[int]
    unchanged: list[int]


def plan_search_hit_refresh(
    client: ForgeClient,
    project_config: ProjectConfig,
    items: Sequence[dict[str, Any]],
) -> SearchHitPlan:
    """Split one project's issue-search hits into "refresh" and "unchanged".

    The operator scan finds PRs by search, not by listing, and used to give every
    hit a full refresh every cycle — a few hundred PRs of detail, files, comments,
    reviews and CI reads for an account that is mostly the same as an hour ago.
    A search hit carries ``updated_at`` and most of the listing's fields, so it
    goes through the same :func:`_needs_refresh` as the poll: new, moved,
    degraded, or past its timer (an hour for the operator's own PRs). A PR the
    poll refreshed a minute ago is therefore not refreshed again.

    Runs on the calling thread and is where a project's first sighting creates
    its row and contributors cache, so the refreshes that follow, on several
    threads at once, never race to do either.
    """
    project = _project_row(project_config)
    if not project.contributors_cache:
        _refresh_contributors_cache(client, project, project_config.owner, project_config.repo)
    numbers = [int(item["number"]) for item in items if item.get("number")]
    known = _known_rows(project, numbers)
    refresh: list[int] = []
    unchanged: list[int] = []
    for item in items:
        number = item.get("number")
        if not number:
            continue
        if _needs_refresh(
            known.get(int(number)), item, project_config.poll_refresh_hours, partial=True
        ):
            refresh.append(int(number))
        else:
            unchanged.append(int(number))
    return SearchHitPlan(project, refresh, unchanged)


def refresh_pull_request_by_number(
    client: ForgeClient,
    project: Project,
    project_config: ProjectConfig,
    pr_number: int,
    operator_username: str,
    *,
    repo_path: Path | None = None,
    merge_intent: MergeIntentConfig | None = None,
) -> PullRequest:
    """The poll's full per-PR refresh, for a PR known only by number.

    The operator scan used ``ingest_single_pr`` for this, which is the dashboard's
    lighter on-demand ingest, and it was wrong for a recurring refresh in three
    ways: it scored without blame or CVE history, so every scan overwrote the
    poll's score for exactly the PRs the operator is engaged in; a push it saw
    never marked the earlier reviews stale, so a PR the listing didn't reach was
    never re-reviewed after one; and it never stamped ``last_polled_at``, so
    nothing could tell a fresh row from a stale one. This is the poll's refresh,
    started from the detail payload (a search hit has no refs).
    """
    detail = client.get_pull_request(project_config.owner, project_config.repo, pr_number)
    return _refresh_pull_request(
        client,
        project,
        project_config,
        detail,
        operator_username,
        repo_path,
        merge_intent=merge_intent,
        pr_detail=detail,
    )


def _should_analyze_ci(pr_obj: PullRequest, project_config: ProjectConfig) -> bool:
    """Whether to run CI-failure analysis on this PR.

    Only merge candidates — someone approved it, said they intend to merge, or
    it already scored onto the almost-ready list — so the analysis (and, with
    the LLM layer on, a call per failing check) is not spent on every failing
    PR on a repo the size of Spark.
    """
    cfg = project_config.merge_readiness
    if not cfg.ci_analysis:
        return False
    from franktheunicorn.scoring.merge_readiness import LISTED_VERDICTS

    return bool(
        pr_obj.approval_count
        or pr_obj.merge_intent
        or pr_obj.merge_readiness_verdict in LISTED_VERDICTS
    )


def _run_ci_analysis(
    pr_obj: PullRequest, client: ForgeClient, project_config: ProjectConfig
) -> None:
    """Fill ``pr_obj.ci_analysis`` (base comparison + opt-in LLM). Best-effort."""
    from franktheunicorn.scoring.ci_analysis import analyze_pr_ci

    use_llm = project_config.merge_readiness.ci_analysis_llm
    backend_cfg = None
    if use_llm:
        from franktheunicorn.config.loader import get_operator_config
        from franktheunicorn.config.model_routing import routed_backend

        oc = get_operator_config()
        backend_cfg = routed_backend(oc, "ci_analysis") or (
            oc.llm_backends[0] if oc.llm_backends else None
        )

    def _diff() -> str:
        # The LLM layer compares a failure against the changed code, so it needs
        # the diff — fetched only when a check is actually asked about (a
        # verdict for the same run is reused). Best-effort: a failed fetch just
        # falls back to name/conclusion/history.
        try:
            return client.get_pull_request_diff(
                pr_obj.project.owner, pr_obj.project.repo, pr_obj.number
            )
        except Exception:
            return ""

    try:
        analyze_pr_ci(pr_obj, client, backend_config=backend_cfg, use_llm=use_llm, diff=_diff)
    except Exception:
        logger.debug("CI analysis failed for PR #%d", pr_obj.number, exc_info=True)


def _route_pr_to_queue(
    pr_obj: PullRequest,
    operator_username: str,
    forge_contributors: list[str] | None = None,
    contributor_evidence_available: bool = False,
    project_config: ProjectConfig | None = None,
) -> None:
    """Set queue and boolean flags based on moderation flags."""
    from franktheunicorn.review.checks.backport import is_backport_pr
    from franktheunicorn.scoring.moderation import compute_moderation_flags

    pr_dict: dict[str, object] = {
        "author": pr_obj.author,
        "title": pr_obj.title,
        "is_draft": pr_obj.is_draft,
        "additions": pr_obj.additions,
        "deletions": pr_obj.deletions,
        "body": pr_obj.body,
        "labels": pr_obj.labels,
        "changed_files": pr_obj.changed_files,
        "requested_reviewers": pr_obj.requested_reviewers,
        "assignees": pr_obj.assignees,
        "author_association": pr_obj.author_association,
    }
    if pr_obj.github_created_at:
        from datetime import UTC, datetime

        age = (datetime.now(tz=UTC) - pr_obj.github_created_at).days
        pr_dict["pr_age_days"] = age

    db_authors = list(
        PullRequest.objects.filter(project=pr_obj.project)
        .exclude(pk=pr_obj.pk)
        .values_list("author", flat=True)
        .distinct()
    )
    # Union DB authors with forge contributor list so known contributors aren't
    # incorrectly flagged as new when the local DB is sparse.
    known_authors = list({*db_authors, *(forge_contributors or [])})

    # The scorer's mentioned_or_assigned signal covers a @-mention in a comment
    # (a contributor pinging the maintainer), which is_operator_involved does
    # not read. It is persisted on the row, so both routing entry points — the
    # full refresh (which just scored) and the batch re-route (which reads the
    # stored breakdown) — agree with the interest score without re-fetching
    # comments.
    mentioned_via_comment = bool((pr_obj.score_breakdown or {}).get("mentioned_or_assigned"))

    flags = compute_moderation_flags(
        pr_dict,
        operator_username,
        known_authors,
        contributor_evidence_available,
        mentioned_via_comment=mentioned_via_comment,
    )

    pr_obj.is_operator_pr = "is_operator_pr" in flags
    pr_obj.is_new_contributor = "new_contributor" in flags
    pr_obj.is_mentioned = "mentioned" in flags
    pr_obj.is_low_context = "low_context" in flags
    pr_obj.is_likely_unowned = "likely_unowned" in flags

    # A PR can belong to several queues at once — @-mentioned *and* from a new
    # contributor, say — and the dashboard surfaces it under every tab it is in.
    # queues[0] is the primary (highest-priority) routing decision, preserved as
    # pr_obj.queue so everything that reads a single queue is unchanged. The
    # append order below is that priority order.
    skip_wip = project_config is not None and getattr(project_config, "skip_wip", False)
    is_wip = pr_obj.is_draft or "wip_title" in flags
    queues: list[str] = []
    if skip_wip and is_wip:
        # Parked: deliberately exclusive. A WIP PR stays out of every other tab
        # until it graduates, at which point the next poll re-routes it.
        queues = ["wip"]
    else:
        # Already approved (or "LGTM pending CI"): waiting on a merge, not on a
        # review, whatever else is true of it — so it leads the list.
        # Only a PR into a non-primary branch can be a backport: a PR into
        # master that says "cherry-pick" is the original, or prose.
        is_backport = is_backport_pr(
            pr_obj.title,
            pr_obj.body,
            pr_obj.labels,
            pr_obj.base_branch,
            pr_obj.project.default_branch,
        )
        # The operator's *own* backport is there too, approved or not: the
        # change was reviewed where it first landed, so what it waits on is the
        # operator merging it. Somebody else's backport is theirs to land.
        if pr_obj.merge_intent or (pr_obj.is_operator_pr and is_backport):
            queues.append("intending-to-merge")
        if pr_obj.is_operator_pr:
            queues.append("your-prs")
        # Backports are reviewed upstream already and time-boxed by the release,
        # so they sit ahead of the general pile (but not the digest's Your PRs).
        if is_backport:
            queues.append("backport")
        if pr_obj.is_mentioned:
            queues.append("mentioned")
        if pr_obj.likely_ai_generated or "bot" in flags:
            queues.append("ai-generated")
        if pr_obj.is_new_contributor:
            queues.append("new-contributor")
        if pr_obj.is_likely_unowned:
            queues.append("consider-closing")
        if pr_obj.is_low_context:
            queues.append("needs-triage")
        if not queues:
            queues = ["review"]

    pr_obj.queues = queues
    pr_obj.queue = queues[0]

    # Which of the project's areas of interest the PR touches. Not a routing
    # queue (the tab cuts across them, like Security Findings), but written
    # here because the inputs are the same rows and the same rule applies: a
    # change to the config's areas should reach every open row through the
    # batch re-route (relabel_prs), not only the ones that happen to move.
    pr_obj.areas_of_interest = [match.to_dict() for match in match_pr_areas(pr_obj, project_config)]

    logger.debug(
        "PR #%d routed to queues=%s (flags=%s, areas=%s)",
        pr_obj.number,
        ", ".join(queues),
        ", ".join(flags) if flags else "none",
        ", ".join(str(area["name"]) for area in pr_obj.areas_of_interest) or "none",
    )


def _has_contributor_evidence(project: Project) -> bool:
    """Return True when cached forge contributors can prove an author is absent."""
    return bool(project.contributors_cache)


def _refresh_contributors_cache(
    client: ForgeClient,
    project: Project,
    owner: str,
    repo: str,
) -> None:
    """Refresh contributor cache while preserving fetch status for routing."""
    try:
        forge_contributors = client.list_contributors(owner, repo)
    except Exception:
        project.contributors_cache_status = _CONTRIBUTORS_CACHE_FAILED
        project.save(update_fields=["contributors_cache_status"])
        logger.debug("Could not fetch contributors for %s/%s", owner, repo, exc_info=True)
        return

    if forge_contributors:
        project.contributors_cache = forge_contributors
        project.contributors_cache_status = _CONTRIBUTORS_CACHE_FETCHED
        project.save(update_fields=["contributors_cache", "contributors_cache_status"])
        logger.debug("Cached %d contributor(s) for %s/%s", len(forge_contributors), owner, repo)
        return

    project.contributors_cache = []
    project.contributors_cache_status = _CONTRIBUTORS_CACHE_EMPTY
    project.save(update_fields=["contributors_cache", "contributors_cache_status"])
    logger.debug("Contributor fetch for %s/%s returned no contributors", owner, repo)


#: The fields ``_route_pr_to_queue`` writes. A re-route saves exactly these.
ROUTING_FIELDS = (
    "queue",
    "queues",
    "is_operator_pr",
    "is_new_contributor",
    "is_mentioned",
    "is_low_context",
    "is_likely_unowned",
    "areas_of_interest",
)

#: The JSON list fields among them, compared by content.
_ROUTING_LIST_FIELDS = frozenset({"queues", "areas_of_interest"})


def _routing_state(pr_obj: PullRequest) -> tuple[object, ...]:
    return tuple(
        json.dumps(getattr(pr_obj, field) or [], sort_keys=True)
        if field in _ROUTING_LIST_FIELDS
        else getattr(pr_obj, field)
        for field in ROUTING_FIELDS
    )


def reroute_pull_request(
    pr_obj: PullRequest,
    operator_username: str,
    project_config: ProjectConfig | None,
    *,
    save: bool = True,
) -> bool:
    """Recompute one PR's queues and flags from what is stored on it.

    No forge reads: the routing inputs (title, body, labels, base branch, the
    persisted score breakdown, the project's contributor cache) are all on the
    rows. Saves only when something moved (and *save* is set); returns whether
    it did move.
    """
    before = _routing_state(pr_obj)
    _route_pr_to_queue(
        pr_obj,
        operator_username,
        list(pr_obj.project.contributors_cache or []),
        _has_contributor_evidence(pr_obj.project),
        project_config,
    )
    changed = _routing_state(pr_obj) != before
    if changed and save:
        pr_obj.save(update_fields=list(ROUTING_FIELDS))
    return changed


def _reroute_pull_requests(
    pull_requests: list[PullRequest],
    operator_username: str,
    project_config: ProjectConfig,
) -> None:
    """Recompute moderation queues after a batch has fully populated local authors."""
    for pr_obj in pull_requests:
        reroute_pull_request(pr_obj, operator_username, project_config)


def _base_ref(pr_data: dict[str, Any]) -> str:
    """The PR's base branch name from a GitHub-shaped payload, or ""."""
    base = pr_data.get("base")
    if isinstance(base, dict):
        return str(base.get("ref") or "")
    return ""


def note_default_branch(project: Project, pr_data: dict[str, Any]) -> None:
    """Store the repo's default branch when a PR payload names it.

    GitHub and Gitea put the base repository (``default_branch`` included) on
    every PR, listing and detail alike; GitLab's normalised payload does not,
    and then nothing is written. Saved only on a change.
    """
    base = pr_data.get("base")
    repo = base.get("repo") if isinstance(base, dict) else None
    default = repo.get("default_branch") if isinstance(repo, dict) else None
    if isinstance(default, str) and default and project.default_branch != default:
        project.default_branch = default[:255]
        project.save(update_fields=["default_branch"])


def _parse_github_datetime(dt_str: str | None) -> datetime | None:
    if not dt_str:
        return None
    return datetime.fromisoformat(dt_str.replace("Z", "+00:00"))


@transaction.atomic
def _upsert_pull_request(
    project: Project,
    pr_data: dict[str, Any],
    changed_files: list[str] | None,
) -> PullRequest:
    """Create or update a PullRequest from raw GitHub API data.

    Handles two degraded-data cases so a rate-limit window doesn't gut
    already-ingested PRs:

    - ``pr_data["_scraped"]`` marks an HTML-scrape fallback record whose
      body/labels/additions/timestamps are placeholders. On an *existing*
      row those fields are preserved; only number/title/author/state/url
      (which the scrape reliably provides) are refreshed.
    - ``changed_files is None`` means the files fetch failed; the existing
      ``changed_files`` is preserved rather than overwritten with ``[]``.
    """
    pr_number: int = pr_data["number"]
    user_data = pr_data.get("user") or {}
    is_scraped = bool(pr_data.get("_scraped"))

    existing = PullRequest.objects.filter(project=project, number=pr_number).first()

    # Fields the scrape path provides reliably — always safe to refresh.
    defaults: dict[str, Any] = {
        "title": pr_data.get("title", ""),
        "author": user_data.get("login", "unknown"),
        "state": pr_data.get("state", "open"),
        "url": pr_data.get("html_url", ""),
        "diff_url": pr_data.get("diff_url", ""),
    }

    # Rich fields only the API provides. On a degraded scrape record for an
    # *existing* row, skip them entirely so we don't null out good data; a
    # brand-new PR (even one seen only via scrape) still gets seeded.
    if is_scraped and existing is not None:
        pass
    else:
        github_id = pr_data.get("id", 0)
        # Never overwrite a real stored id with a scrape's 0.
        if not github_id and existing is not None:
            github_id = existing.github_id
        defaults["github_id"] = github_id
        body = pr_data.get("body", "") or ""
        defaults.update(
            {
                "body": body,
                "labels": [lbl.get("name", "") for lbl in pr_data.get("labels", [])],
                "requested_reviewers": [
                    r.get("login", "") for r in pr_data.get("requested_reviewers", [])
                ],
                "assignees": [a.get("login", "") for a in pr_data.get("assignees", [])],
                "is_draft": pr_data.get("draft", False),
                "github_created_at": _parse_github_datetime(pr_data.get("created_at")),
                "github_updated_at": _parse_github_datetime(pr_data.get("updated_at")),
                # GitHub's own answer to "has this author committed here"; ""
                # from Gitea, GitLab and the scrape path, where the known-authors
                # rule decides as before.
                "author_association": str(pr_data.get("author_association", "") or "")[:32],
            }
        )

        # Detect AI agent session from PR description (v1.25). Always set
        # these fields so stale values are cleared on update — including the
        # boolean, otherwise a PR whose author edited the session link away
        # stays latched in the ai-generated queue forever.
        session = detect_agent_session(body) if body else None
        defaults["ai_agent_source"] = session.agent_source if session else ""
        defaults["agent_session_url"] = session.session_url if session else ""
        defaults["agent_task_id"] = session.task_id if session else ""
        defaults["likely_ai_generated"] = session is not None

        # The listing carries the base ref too, so a row that is only ever
        # listed (or re-routed in a batch before its refresh) still knows
        # where it lands — the Backports tab needs it.
        base_ref = _base_ref(pr_data)
        if base_ref:
            defaults["base_branch"] = base_ref
        note_default_branch(project, pr_data)

    # changed_files: None means "fetch failed, keep what we have".
    if changed_files is not None:
        defaults["changed_files"] = changed_files
    elif existing is None:
        defaults["changed_files"] = []

    # Diff stats get the same treatment. Only the single-PR detail endpoint
    # carries them, so the listing payload has no opinion — writing its absent
    # value as 0 would wipe good numbers off an already-ingested row every time
    # the detail fetch fails (i.e. across every PR at once, during a
    # rate-limit window). A scrape record's 0 is a placeholder, not a fact, so
    # it doesn't count either. New rows fall back to the field default of 0.
    if not (is_scraped and existing is not None):
        for stat in ("additions", "deletions"):
            if isinstance(pr_data.get(stat), int):
                defaults[stat] = pr_data[stat]

    pr_obj, _created = PullRequest.objects.update_or_create(
        project=project,
        number=pr_number,
        defaults=defaults,
    )
    return pr_obj


def ingest_single_pr(
    owner: str, repo: str, pr_number: int, *, pace_requests: bool = True
) -> PullRequest:
    """Fetch a single PR from the forge, score it, and store it in the DB.

    Creates the Project row if it doesn't exist yet. Safe to call repeatedly —
    uses update_or_create internally so it acts as a refresh when the PR is
    already in the DB.

    ``pace_requests=False`` skips the rate limiter's blocking wait, for callers
    running inside a web request.
    """
    from franktheunicorn.backends import make_client
    from franktheunicorn.config.loader import get_operator_config, get_project_config
    from franktheunicorn.config.resolver import get_forge_entry

    operator_config = get_operator_config()
    project_config = get_project_config(f"{owner}/{repo}")
    if project_config is not None:
        # The config lookup is case-insensitive; the (owner, repo) unique
        # constraint is not. Take the config's casing or a mention-scan hit for
        # "Apache/Spark" gets a second, separately-enabled row for a repo already
        # polled as "apache/spark". Forges are case-insensitive about this too.
        owner, repo = project_config.owner, project_config.repo
    forge_name = getattr(project_config, "forge", None) or "github"
    entry = get_forge_entry(operator_config, forge_name)
    client = make_client(entry, pace_requests=pace_requests)

    project, created = Project.objects.update_or_create(
        owner=owner,
        repo=repo,
        defaults={
            "review_context": getattr(project_config, "review_context", "") or "",
        },
    )
    if project_config is None and created:
        project.enabled = False
        project.save(update_fields=["enabled"])
        logger.info(
            "Created %s/%s disabled: no enabled config in the projects directory, so it "
            "stays off the dashboard. Write one (manage.py add_project) to turn it on.",
            owner,
            repo,
        )

    pr_data = client.get_pull_request(owner, repo, pr_number)
    changed_files: list[str] | None
    try:
        files_data = client.get_pull_request_files(owner, repo, pr_number)
        changed_files = [f["filename"] for f in files_data]
    except Exception:
        logger.warning("Could not fetch files for PR #%d during on-demand ingest", pr_number)
        changed_files = None

    pr_obj = _upsert_pull_request(project, pr_data, changed_files)

    # ``get_pull_request`` is the detail endpoint, so the refs and mergeable
    # state are already in hand. Keep them: the CI read below needs the head
    # SHA, and the merge queue reads mergeable off rows that may only ever be
    # reached through this path.
    raw_mergeable = pr_data.get("mergeable")
    if isinstance(raw_mergeable, bool):
        pr_obj.mergeable = raw_mergeable
    for side, sha_field, ref_field in (
        ("base", "base_sha", "base_branch"),
        ("head", "head_sha", "head_branch"),
    ):
        side_data = pr_data.get(side)
        if isinstance(side_data, dict):
            new_sha = side_data.get("sha")
            if new_sha and getattr(pr_obj, sha_field) != new_sha:
                setattr(pr_obj, sha_field, new_sha)
                if sha_field == "head_sha":
                    # Same rule as the poll path: a new head, no CI verdict yet.
                    pr_obj.ci_status = ""
            if side_data.get("ref"):
                setattr(pr_obj, ref_field, side_data["ref"])

    # One comments read for scoring and the merge-intent sync below. Scoring
    # without them wrote over the poll's mention bonus, "ball in our court" and
    # pending-response bumps — on every own-PR scan, back when the scan came
    # through here (it uses refresh_pull_request_by_number now), and still on
    # every dashboard lookup.
    fetched_comments: list[dict[str, Any]] | None = None
    comment_bodies: list[str] | None = None
    comment_events: list[dict[str, str]] | None = None
    operator_review_posted_at: str | None = None
    author_replies: list[str] | None = None
    try:
        fetched_comments = client.get_issue_comments(owner, repo, pr_number)
        comment_bodies = [str(c.get("body", "")) for c in fetched_comments if c.get("body")]
        comment_events = _comment_events(fetched_comments)
        operator_review_posted_at, author_replies = _replies_since_posted_review(
            pr_obj, fetched_comments
        )
    except Exception:
        logger.debug("Could not fetch comments for PR #%d during on-demand ingest", pr_number)

    readiness_on = bool(project_config and project_config.merge_readiness.enabled)
    reviews: list[dict[str, Any]] | None = None
    if project_config:
        try:
            from franktheunicorn.data_access.context_orchestrator import fetch_jira_context

            fetch_jira_context(pr_obj, project_config)
        except Exception:
            logger.debug(
                "Could not fetch JIRA context for PR #%d during on-demand ingest",
                pr_number,
                exc_info=True,
            )
        score, breakdown = score_pull_request_from_model(
            pr=pr_obj,
            project_config=project_config,
            operator_username=operator_config.github_username or "",
            operator_review_posted_at=operator_review_posted_at,
            author_replies_after_review=author_replies,
            comment_bodies=comment_bodies,
            comment_events=comment_events,
        )
        pr_obj.interest_score = score
        pr_obj.interest_score_raw = sum(breakdown.values())
        pr_obj.score_breakdown = breakdown
        if readiness_on:
            reviews = refresh_review_and_ci_state(client, pr_obj, project_config)

    # Hydrate contributors_cache if missing so new-contributor detection isn't
    # limited to DB-only PR authors (which are sparse on first/force ingest).
    if not project.contributors_cache:
        _refresh_contributors_cache(client, project, owner, repo)

    reviews = _sync_attention(client, owner, repo, pr_obj, fetched_comments, reviews)

    # A dashboard lookup reaches PRs the project poll could not list, and those
    # approvals belong in the intending-to-merge queue too. Same two reads as
    # the poll path.
    _sync_merge_intent(
        client,
        owner,
        repo,
        pr_obj,
        operator_config.github_username or "",
        operator_config.merge_intent,
        comments=fetched_comments,
        reviews=reviews,
        read_ci=not readiness_on,
    )

    _route_pr_to_queue(
        pr_obj,
        operator_config.github_username or "",
        list(project.contributors_cache or []),
        _has_contributor_evidence(project),
        project_config if isinstance(project_config, ProjectConfig) else None,
    )
    if project_config and readiness_on:
        refresh_merge_readiness(
            pr_obj, project_config, operator_config.github_username or "", save=False
        )
    elif project_config:
        clear_merge_readiness(pr_obj)

    pr_obj.save(
        update_fields=[
            "interest_score",
            "interest_score_raw",
            "score_breakdown",
            "queue",
            "queues",
            "is_operator_pr",
            "is_new_contributor",
            "is_mentioned",
            "is_low_context",
            "is_likely_unowned",
            "areas_of_interest",
            "mergeable",
            "base_sha",
            "head_sha",
            "base_branch",
            "head_branch",
            *READINESS_UPDATE_FIELDS,
            *MERGE_INTENT_FIELDS,
            *ATTENTION_FIELDS,
        ]
    )
    return pr_obj
