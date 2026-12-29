"""
Django models for franktheunicorn.

Local-first: all data lives in SQLite. No multi-tenancy, no user accounts.
These models track ingested PRs, draft reviews, anti-patterns, and operator actions.
"""

from __future__ import annotations

import hashlib
from decimal import Decimal

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import F, Q
from django.utils import timezone


class Project(models.Model):
    """A GitHub repository the operator is monitoring."""

    owner = models.CharField(max_length=255)
    repo = models.CharField(max_length=255)
    review_context = models.TextField(default="general open-source")
    name = models.CharField(max_length=255, blank=True, default="")
    project_type = models.CharField(
        max_length=20,
        choices=[("asf", "ASF"), ("personal", "Personal"), ("org", "Organization")],
        default="personal",
    )
    config_yaml = models.TextField(blank=True, default="")
    enabled = models.BooleanField(default=True)
    repo_health_snapshot = models.JSONField(default=dict, blank=True)
    repo_health_analyzed_at = models.DateTimeField(null=True, blank=True)
    contributors_cache = models.JSONField(default=list, blank=True)
    contributors_cache_status = models.CharField(max_length=20, blank=True, default="unknown")
    #: Committers read off the forge at worker boot: everyone with write
    #: access to the project config's ``committer_repos``
    #: (worker/committers.py). Unioned with the config's own ``committers``
    #: by core.committers.project_committers. A failed read keeps the last
    #: list; committers_cache_at says when it was taken.
    committers_cache = models.JSONField(default=list, blank=True)
    committers_cache_at = models.DateTimeField(null=True, blank=True)
    #: The repository's default (primary) branch as the forge reports it on a
    #: PR's base repo ("master" on Spark). Blank until a payload names it; the
    #: Backports tab then falls back to the well-known names
    #: (review/checks/backport.py).
    default_branch = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["owner", "repo"], name="unique_project_owner_repo"),
        ]
        ordering = ["owner", "repo"]

    def __str__(self) -> str:
        return self.full_name

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.repo}"

    @staticmethod
    def configured_q(*, lookup: str = "") -> Q:
        """Match rows whose owner/repo has an enabled YAML config."""
        from franktheunicorn.config.loader import configured_owner_repos

        keys = configured_owner_repos()
        owner = f"{lookup}__owner" if lookup else "owner"
        repo = f"{lookup}__repo" if lookup else "repo"
        if not keys:
            return Q(pk__in=())
        clause = Q()
        for owner_name, repo_name in keys:
            clause |= Q(**{f"{owner}__iexact": owner_name, f"{repo}__iexact": repo_name})
        return clause


#: The queue key for closed-but-unmerged PRs with a still-open JIRA. A module
#: constant so the dashboard, the scanner and the templates spell it once.
ZOMBIE_QUEUE = "zombie"

#: The "CI: Real Failures" tab key. Not a ``PullRequest.queue`` value: like the
#: almost-ready tab it cuts across the routing queues, filtering open PRs whose
#: CI is red on the current head and that have a ``CIFailureAssessment`` nobody
#: has answered yet (review/ci_failure.py).
CI_FAILURES_QUEUE = "ci-failures"

#: The "CI: Likely Flakes" tab key: the other half of the same rows. A
#: classified failure where nothing is the author's to change (every finding a
#: flake) is listed here instead of
#: under ``CI_FAILURES_QUEUE``, which keeps what is real, unclear or not read
#: yet. Split on ``CIFailureAssessment.lane``.
CI_FLAKES_QUEUE = "ci-flakes"

#: The "CI: Bad Base" tab key: the third slice of those rows. Nothing is the
#: author's to change, and at least one failure is the base branch's own (red
#: there too when the PR's CI ran), so the answer is a rebase or a merge of the
#: base once it is fixed — which a re-run alone, the flakes' answer, is not.
CI_BAD_BASE_QUEUE = "ci-bad-base"

#: The "Fork Setup" tab key: open PRs whose CI never ran because of how the
#: author's fork is set up, or whose upstream workflow runs wait for a
#: maintainer's approval (review/fork_setup.py). Not a ``PullRequest.queue``
#: value either; filtered on a ``ForkSetupAssessment`` for the current head.
FORK_SETUP_QUEUE = "fork-setup"


class PullRequest(models.Model):
    """A pull request ingested from GitHub."""

    STATE_CHOICES = [
        ("open", "Open"),
        ("closed", "Closed"),
        ("merged", "Merged"),
    ]

    QUEUE_CHOICES = [
        ("review", "Review"),
        ("intending-to-merge", "Intending to Merge"),
        ("backport", "Backport"),
        ("ai-generated", "AI-Generated"),
        ("new-contributor", "New Contributor"),
        ("consider-closing", "Consider Closing"),
        ("needs-triage", "Needs Triage"),
        ("your-prs", "Your PRs"),
        ("mentioned", "Mentioned"),
        ("wip", "WIP"),
        # Closed-but-unmerged PRs whose JIRA is still open, surfaced by the
        # zombie scan (review/zombie.py). The one queue whose members are not
        # open PRs, so the inbox's state="open" filter steps aside for it.
        (ZOMBIE_QUEUE, "Zombie Queue"),
    ]

    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="pull_requests")
    # BigInteger: GitHub's global PR ids passed 2^31 in 2024. SQLite masks the
    # overflow (dynamic 64-bit INTEGER) but Postgres rejects it on insert.
    github_id = models.BigIntegerField()
    number = models.IntegerField()
    title = models.CharField(max_length=1000)
    author = models.CharField(max_length=255)
    state = models.CharField(max_length=50, choices=STATE_CHOICES, default="open")
    url = models.URLField(max_length=1000)
    diff_url = models.URLField(max_length=1000, blank=True, default="")
    body = models.TextField(blank=True, default="")
    labels = models.JSONField(default=list, blank=True)
    requested_reviewers = models.JSONField(default=list, blank=True)
    assignees = models.JSONField(default=list, blank=True)
    changed_files = models.JSONField(default=list, blank=True)
    additions = models.IntegerField(default=0)
    deletions = models.IntegerField(default=0)

    # Scoring
    interest_score = models.FloatField(default=0.0)
    #: The un-clamped sum of score_breakdown, kept only to break ties in the
    #: dashboard ordering: interest_score saturates at 1.0 (raw / MAX_SCORE
    #: clamped), so a PR with every strong signal firing (raw well over 100)
    #: sorted identically to a merely-good one. This preserves the [0, 1]
    #: interest_score contract while letting the hottest PRs actually sort first.
    interest_score_raw = models.FloatField(default=0.0)
    score_breakdown = models.JSONField(default=dict, blank=True)

    # Flags
    is_draft = models.BooleanField(default=False)
    likely_ai_generated = models.BooleanField(default=False)
    is_operator_pr = models.BooleanField(default=False)
    is_new_contributor = models.BooleanField(default=False)
    #: GitHub's ``author_association`` for the PR author (CONTRIBUTOR, MEMBER,
    #: FIRST_TIME_CONTRIBUTOR, ...). Decides ``is_new_contributor`` when present;
    #: blank for forges and scrape rows that do not supply it.
    author_association = models.CharField(max_length=32, blank=True, default="")
    is_mentioned = models.BooleanField(default=False)
    is_low_context = models.BooleanField(default=False)
    is_likely_unowned = models.BooleanField(default=False)
    has_test_coverage = models.BooleanField(null=True, blank=True)

    # Agent session tracking (v1.25 — direct feedback channel)
    ai_agent_source = models.CharField(max_length=100, blank=True, default="")
    agent_session_url = models.URLField(max_length=1000, blank=True, default="")
    agent_task_id = models.CharField(max_length=255, blank=True, default="")

    # Merge status (fetched from single-PR endpoint)
    mergeable = models.BooleanField(null=True, blank=True)

    # Base/head SHAs from GitHub (used by blame and the differential test runner).
    base_sha = models.CharField(max_length=64, blank=True, default="")
    head_sha = models.CharField(max_length=64, blank=True, default="")
    # Head branch ref (e.g. "feature/foo"), used by the merge-queue restack
    # which needs the real branch name — PR number is not the branch name.
    head_branch = models.CharField(max_length=255, blank=True, default="")
    # Base branch ref (e.g. "master", "branch-4.0"). The CLI review tools diff
    # against the PR's base; without this they fell back to origin/main and
    # reviewed every commit on a non-main base branch that wasn't on main —
    # i.e. code that isn't in the PR.
    base_branch = models.CharField(max_length=255, blank=True, default="")

    # Cached context (v1.5)
    jira_ticket_id = models.CharField(max_length=50, blank=True, default="")
    jira_cache = models.JSONField(null=True, blank=True)
    community_context_cache = models.JSONField(null=True, blank=True)
    sentry_context_cache = models.JSONField(null=True, blank=True)

    # Queue routing (§2.2). ``queue`` is the *primary* (highest-priority) queue,
    # kept for everything that reads a single routing decision and for display.
    # ``queues`` is the full set a PR belongs to: a PR can be both "mentioned"
    # (someone @-ed the operator) and "new-contributor" at once, and the
    # dashboard surfaces it under every tab it belongs to. ``queue`` is always
    # ``queues[0]`` when any routing applies. Membership is queried with
    # :meth:`queue_filter` because SQLite has no JSON-array ``contains``.
    queue = models.CharField(max_length=50, choices=QUEUE_CHOICES, default="review")
    queues = models.JSONField(default=list, blank=True)

    # The project's areas of interest this PR touches (scoring/areas.py):
    # ``[{"name", "why", "files", "auto_review"}]`` in config order, ``[]`` for
    # none. Written with the routing on every refresh and by ``relabel_prs``,
    # from the config's matchers and what is already on the row — no model, no
    # forge read. The dashboard's badges and its "Areas of Interest" tab read
    # it. The review gates do not: they match live against the current config,
    # so an edited area gates the next cycle rather than the next refresh.
    areas_of_interest = models.JSONField(default=list, blank=True)

    # Shepherding (v2 — §2.3)
    last_shepherded_at = models.DateTimeField(null=True, blank=True)
    # Who has looked, and who has been asking (scoring/attention.py), read off
    # the comments and reviews the poller already fetches. reviewer_comment_count
    # is comments + submitted reviews by people other than the author, bots left
    # out (it existed before and nothing ever wrote it). The ask fields describe
    # only the author's *unanswered* asks: a reviewer event clears them. The
    # "Small & Old" and "Asking for Review" tabs filter on these against the
    # clock at page load. attention_read_at is NULL until a refresh has read
    # both comments and reviews; the tabs leave such a row out, so "not looked
    # yet" never renders as "never reviewed".
    reviewer_comment_count = models.IntegerField(default=0)
    reviewer_last_activity_at = models.DateTimeField(null=True, blank=True)
    author_ask_count = models.IntegerField(default=0)
    author_first_ask_at = models.DateTimeField(null=True, blank=True)
    author_last_ask_at = models.DateTimeField(null=True, blank=True)
    # {"reviewers": [login, ...] most recent first, "asks_total": int,
    #  "asks": [{"at", "kind": "ping"|"mention", "excerpt", "mentions"}]} —
    # the latest few unanswered asks, for the row to quote.
    attention_detail = models.JSONField(default=dict, blank=True)
    attention_read_at = models.DateTimeField(null=True, blank=True)

    # Merge queue (v2)
    ci_status = models.CharField(max_length=20, blank=True, default="")
    approval_count = models.IntegerField(default=0)
    merge_queue_eligible = models.BooleanField(default=False)
    merged_at = models.DateTimeField(null=True, blank=True)
    merged_by = models.CharField(max_length=255, blank=True, default="")

    # Reviews and CI on the current head, refreshed by the poller, and the
    # "Almost Ready to Merge" verdict built from them (scoring/merge_readiness.py).
    #
    # review_states: the latest non-comment review per reviewer —
    # ``login -> {"state": "APPROVED"|"CHANGES_REQUESTED", "commit_id": sha,
    # "submitted_at": iso, "author_association": "MEMBER"|...}`` (the last is
    # GitHub's word for the reviewer's standing in the repo's org, blank on
    # other forges and on rows written before it was kept). The PR author and ``[bot]`` accounts are left out,
    # and a DISMISSED review removes the entry. approval_count above is derived
    # from this; it existed before and nothing ever wrote it.
    review_states = models.JSONField(default=dict, blank=True)
    # ci_checks: ``[{"name", "status", "conclusion", "url"}]`` for ci_checks_sha —
    # check runs and commit statuses normalised to one shape. The SHA is kept
    # because the head can move between the detail fetch and the checks fetch,
    # and learning "the rebase went green" needs to know which head it reads.
    ci_checks = models.JSONField(default=list, blank=True)
    ci_checks_sha = models.CharField(max_length=64, blank=True, default="")
    # CI-failure analysis (scoring/ci_analysis.py): why each failing check is
    # probably a flake or probably real, from signals the name-prior classifier
    # cannot see — whether the same check is failing on the base branch right
    # now, and (opt-in) an LLM reading the failure output against the diff.
    # Shape: {"sha": <head these apply to>, "base_failing": [name, ...],
    #   "verdicts": {name: {"verdict": "flake"|"real-pr"|"real-pre-existing",
    #   "reason": str, "source": "base"|"llm"}}}. SHA-guarded like ci_checks.
    ci_analysis = models.JSONField(default=dict, blank=True)
    # The readiness verdict: "ready", "flaky-ci" (ready but for a CI failure
    # that is probably a flake), or "" (not ready). The score is 0-1 like
    # interest_score; the detail JSON carries reasons, blockers and the CI
    # assessment so the dashboard can say *why* without recomputing.
    merge_readiness_score = models.FloatField(default=0.0)
    merge_readiness_verdict = models.CharField(max_length=20, blank=True, default="")
    merge_readiness_detail = models.JSONField(default=dict, blank=True)
    # The head the operator said "not ready" on. The PR stays out of the queue
    # until the author pushes again — the dismissal is about this code, not
    # the PR forever. The reason goes to MergeReadinessFeedback for learning.
    merge_readiness_dismissed_sha = models.CharField(max_length=64, blank=True, default="")
    # The cheap "is this close to mergeable?" pass (review/mergeability.py) that
    # gates the full review under auto_review_policy: triage. Verdict is
    # "likely-mergeable" / "needs-work" / "unclear", for mergeability_sha only;
    # detail carries summary, suggestion, touches_area and which backend answered.
    mergeability_verdict = models.CharField(max_length=20, blank=True, default="")
    mergeability_sha = models.CharField(max_length=64, blank=True, default="")
    mergeability_detail = models.JSONField(default=dict, blank=True)
    # The cheap "is this PR worth a full review?" screen (review/worthiness.py)
    # that gates the full review when a project sets minimize_reviews. Verdict
    # is "worth-reviewing" / "not-worth-reviewing" / "unclear" (unclear counts
    # as not — the screen exists to cut volume), for worthiness_sha only;
    # detail carries reason, source, and the CI/review state it was screened
    # against, so a check run finishing or a review landing re-screens without
    # waiting for a push.
    worthiness_verdict = models.CharField(max_length=20, blank=True, default="")
    worthiness_sha = models.CharField(max_length=64, blank=True, default="")
    worthiness_detail = models.JSONField(default=dict, blank=True)
    # When the poller first saw the current head (row created or push seen).
    # The re-review debounce (review_skip_reason) waits out a quiet window
    # from this stamp so a burst of pushes costs one re-review, not one per
    # push. NULL means "before tracking existed" — no window, review now.
    head_seen_at = models.DateTimeField(null=True, blank=True)
    # "A committer approved this but we found something critical" flag
    # (review/approved_critical.py), written after every agent run that
    # leaves drafts. Not a routing queue — like the almost-ready verdict it
    # cuts across the queues and the dashboard tab filters on it. detail
    # carries the committer approvers and the critical draft ids behind it.
    approved_critical = models.BooleanField(default=False)
    approved_critical_detail = models.JSONField(default=dict, blank=True)
    # "Ask the author to rebase" bookkeeping: the head it was asked on, when,
    # and which checks were failing. When the head moves, the poller looks at
    # those checks again — green now is a confirmed flake, still red is a real
    # failure — and writes the answer to CICheckHistory.
    rebase_requested_sha = models.CharField(max_length=64, blank=True, default="")
    rebase_requested_at = models.DateTimeField(null=True, blank=True)
    rebase_requested_checks = models.JSONField(default=list, blank=True)

    # Intending to merge: the operator (or a configured approver) has already
    # said yes to this PR — a formal approval, or "LGTM pending CI" in a
    # comment — so it is waiting on their *merge*, not their review. Detected
    # by worker/merge_intent.py from the reviews and comments the poller
    # fetches; the approver's latest word wins, and CHANGES_REQUESTED clears
    # it. ``merge_intent_commit_sha`` is the head the approval was given
    # against, so a push since then can be shown rather than guessed.
    MERGE_INTENT_CHOICES = [
        ("", "None"),
        ("approved", "Approved"),
        ("conditional", "Conditional (pending CI)"),
    ]
    merge_intent = models.CharField(
        max_length=20, choices=MERGE_INTENT_CHOICES, blank=True, default=""
    )
    merge_intent_at = models.DateTimeField(null=True, blank=True)
    merge_intent_source = models.CharField(max_length=20, blank=True, default="")
    merge_intent_by = models.CharField(max_length=255, blank=True, default="")
    #: GitHub's ``author_association`` on the review/comment that set the
    #: intent (MEMBER, OWNER, COLLABORATOR, ...): whether the approver is in
    #: the repo's org, for the dashboard's bold-for-members marker.
    merge_intent_by_association = models.CharField(max_length=32, blank=True, default="")
    merge_intent_excerpt = models.CharField(max_length=500, blank=True, default="")
    merge_intent_commit_sha = models.CharField(max_length=64, blank=True, default="")

    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    github_created_at = models.DateTimeField(null=True, blank=True)
    github_updated_at = models.DateTimeField(null=True, blank=True)
    # When the poller last did the *full* per-PR refresh (files, detail,
    # comments, re-score) for this row. Distinct from updated_at, which is
    # auto_now and therefore bumped by any save at all — including the mention
    # scan's idempotent re-ingest, which would keep resetting the poller's
    # "it's been a day, re-check the time-dependent signals" escape hatch.
    last_polled_at = models.DateTimeField(null=True, blank=True)

    # Which reviewers have actually had a go at this PR: source key ->
    # ``{"at": iso8601, "status": "ok"|"failed"|"no-checkout", "findings": int,
    # "head_sha": str}``. A push sets ``stale`` so the next poll reviews the
    # new commits instead of treating the old run as current.
    #
    # Recorded rather than inferred, because inferring it from drafts cannot work:
    # a reviewer that ran and found nothing leaves exactly what a reviewer that
    # never ran leaves. That made the backfill unable to do its job — it selected
    # PRs with *no* drafts, so a PR where the LLM produced findings and the agent
    # CLI failed looked fully reviewed and was never retried, while a PR that every
    # reviewer had passed cleanly looked unreviewed forever.
    #
    # A JSONField per CLAUDE.md's "flexible structured data" convention rather than
    # a row per attempt: the read is always "which sources is this PR missing",
    # always for one PR, and the write is once per reviewer per run.
    agent_runs = models.JSONField(default=dict, blank=True)
    #: The highest finding sequence number ever handed out on this PR
    #: (review/rounds.py). Kept here, not derived from the drafts, because
    #: Regenerate deletes drafts and a frozen ref must never be issued twice.
    finding_seq_high = models.IntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["project", "number"], name="unique_pr_project_number"),
        ]
        ordering = ["-interest_score", "-interest_score_raw", "-github_updated_at"]

    def __str__(self) -> str:
        return f"#{self.number} {self.title}"

    @staticmethod
    def queue_filter(queue: str) -> Q:
        """A ``Q`` matching rows that belong to *queue*, SQLite-safe.

        Matches membership in the ``queues`` list (JSON array ``contains`` is
        unsupported on SQLite, so this does a text match on the quoted key),
        OR the legacy single ``queue`` field so rows routed before ``queues``
        was populated still appear under their primary tab until the next poll
        re-routes them. Queue keys come from ``QUEUE_CHOICES`` and never contain
        a double quote, so the quoted-substring match is unambiguous.
        """
        return Q(queues__icontains=f'"{queue}"') | Q(queue=queue)

    @staticmethod
    def areas_of_interest_q() -> Q:
        """A ``Q`` matching rows that touch at least one area of interest.

        A text match on the ``"name"`` key every stored match carries, for the
        reason ``queue_filter`` is one: it reads the same on SQLite and
        Postgres, where JSON comparisons against ``[]`` do not.
        """
        return Q(areas_of_interest__icontains='"name"')

    @property
    def moved_since_approval(self) -> bool:
        """New commits since the approval the merge intent records.

        Only meaningful when both SHAs are known: a row that predates the
        per-PR detail fetch has no head_sha, and "unknown" must not render as
        "pushed since you approved".
        """
        return bool(
            self.merge_intent
            and self.head_sha
            and self.merge_intent_commit_sha
            and self.head_sha != self.merge_intent_commit_sha
        )


class ReviewDraft(models.Model):
    """A draft review finding generated by the LLM (or stub).

    This is the persisted form of a ReviewFinding. The design doc calls
    the core abstraction 'ReviewFinding'; ReviewDraft is the Django model name.
    """

    CATEGORY_CHOICES = [
        ("correctness", "Correctness"),
        ("style", "Style"),
        ("security", "Security"),
        ("security-context", "Security Context"),
        ("test-coverage", "Test Coverage"),
        ("architectural", "Architectural"),
        ("naming", "Naming"),
        ("suggested-change", "Suggested Change"),
        ("moderation", "Moderation"),
        ("issue-link", "Issue Link"),
        ("backport", "Backport"),
        ("other", "Other"),
    ]

    SEVERITY_CHOICES = [
        ("critical", "Critical"),
        ("important", "Important"),
        ("nit", "Nit"),
        ("informational", "Informational"),
    ]

    pull_request = models.ForeignKey(
        PullRequest, on_delete=models.CASCADE, related_name="review_drafts"
    )
    file_path = models.CharField(max_length=1000, blank=True, default="")
    line_number = models.IntegerField(null=True, blank=True)
    line_end = models.IntegerField(null=True, blank=True)
    comment_body = models.TextField()
    suggestion = models.TextField(blank=True, default="")
    confidence = models.FloatField(
        default=0.5, validators=[MinValueValidator(0.0), MaxValueValidator(1.0)]
    )
    sources = models.JSONField(default=list)

    # Finding metadata (§3.2)
    category = models.CharField(max_length=50, choices=CATEGORY_CHOICES, default="other")
    severity = models.CharField(max_length=20, choices=SEVERITY_CHOICES, default="nit")
    reasoning_trace = models.TextField(blank=True, default="")
    tone_guard_applied = models.BooleanField(default=False)
    backend_used = models.CharField(max_length=100, blank=True, default="")

    # Rejection predictor (v1.75 — Tier 2 learning)
    rejection_probability = models.FloatField(null=True, blank=True)
    is_auto_suppressed = models.BooleanField(default=False)
    code_context = models.TextField(blank=True, default="")

    DIFF_SOURCE_CHOICES = [
        ("github_api", "GitHub API"),
        ("github_scrape", "GitHub Scrape"),
        ("local_git_merged", "Local Git (Merged)"),
    ]
    diff_source = models.CharField(
        max_length=25, choices=DIFF_SOURCE_CHOICES, blank=True, default=""
    )

    # Operator disposition
    STATUS_CHOICES = [
        ("pending", "Pending"),
        ("accepted", "Accepted"),
        ("edited", "Edited"),
        ("rejected", "Rejected"),
        ("posted", "Posted"),
        ("recalled", "Recalled"),
    ]
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="pending")
    edited_body = models.TextField(blank=True, default="")
    rejection_reason = models.TextField(blank=True, default="")

    # Re-review rounds (review/rounds.py). The ref is frozen: a tier letter
    # read off the severity when the finding was first filed (B blocker,
    # M major, L low) and a per-PR sequence number, so "M2" means the same
    # finding on every later round whatever happens to its severity or text.
    finding_seq = models.IntegerField(null=True, blank=True)
    finding_ref = models.CharField(max_length=16, blank=True, default="")
    #: The round and head this finding was first filed on. Null for a draft
    #: that predates round tracking.
    found_round = models.IntegerField(null=True, blank=True)
    found_sha = models.CharField(max_length=64, blank=True, default="")
    #: Why the round policy held this back ("round-cap" / "unchanged-code").
    #: Held findings are is_auto_suppressed, so they fold away with the rest;
    #: approving one releases it, and this stays as the record that the
    #: operator disagreed with the hold.
    HELD_REASON_CHOICES = [
        ("", "Not held"),
        ("round-cap", "Past the full-review round cap"),
        ("unchanged-code", "On code unchanged since the last round"),
    ]
    held_reason = models.CharField(
        max_length=20, choices=HELD_REASON_CHOICES, blank=True, default=""
    )
    #: What a later round's follow-up read made of an earlier finding. Blank
    #: is open. "declined" is only ever set on a posted finding — an author
    #: cannot decline what they never saw.
    RESOLUTION_CHOICES = [
        ("", "Open"),
        ("fixed", "Fixed"),
        ("declined", "Declined"),
    ]
    resolution = models.CharField(max_length=16, choices=RESOLUTION_CHOICES, blank=True, default="")
    resolution_note = models.TextField(blank=True, default="")
    resolved_round = models.IntegerField(null=True, blank=True)
    resolved_sha = models.CharField(max_length=64, blank=True, default="")
    #: The operator pressed Reopen: the follow-up read was wrong about this
    #: one, and no later round gets to rule on it again.
    resolution_by_operator = models.BooleanField(default=False)

    # Statuses counted as a "live" line-level finding for surfacing on the
    # dashboard and for the draft_findings scoring signal. Excludes "rejected"
    # (operator dismissed) and "recalled" (pulled from GitHub).
    LINE_FINDING_STATUSES: tuple[str, ...] = ("pending", "accepted", "edited", "posted")

    @classmethod
    def line_finding_q(cls) -> Q:
        """Q matching eligible line-level findings.

        Single source of truth shared by the dashboard count and the
        draft_findings scoring signal so they cannot drift.
        """
        return Q(
            line_number__isnull=False,
            is_auto_suppressed=False,
            status__in=cls.LINE_FINDING_STATUSES,
        ) & ~Q(resolution="fixed")

    @classmethod
    def wipe_for_regenerate(cls, pull_request: PullRequest) -> int:
        """Delete non-rejected drafts on *pull_request*; return how many went.

        Rejected stays for learning. Posted forge comments are not recalled.
        """
        deleted, _ = (
            cls.objects.filter(pull_request=pull_request).exclude(status="rejected").delete()
        )
        return deleted

    # Forge posting state. The ID is whatever the source forge returned —
    # GitHub review-comment ID, Gitea pull-comment ID, GitLab note ID.
    forge_comment_id = models.BigIntegerField(null=True, blank=True)
    posted_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            # Two passes over one PR (the LLM side and an agent thread) hand
            # out refs concurrently; this is what makes a number unique.
            models.UniqueConstraint(
                fields=["pull_request", "finding_seq"],
                condition=Q(finding_seq__isnull=False),
                name="reviewdraft_unique_finding_seq",
            ),
        ]

    def __str__(self) -> str:
        return f"Draft for {self.pull_request} @ {self.file_path}:{self.line_number}"

    @property
    def github_diff_url(self) -> str:
        """GitHub PR diff URL pointing at this finding's file and line."""
        pr_files_url = f"{self.pull_request.url}/files"
        if not self.file_path:
            return pr_files_url
        file_hash = hashlib.sha256(self.file_path.encode()).hexdigest()
        url = f"{pr_files_url}#diff-{file_hash}"
        if self.line_number:
            url += f"R{self.line_number}"
        return url


class FindingAudit(models.Model):
    """A blind verdict on one finding (review/precision.py).

    Given from the audit page, which shows the finding's text and code and
    nothing about where it came from, how severe or confident it claimed to
    be, or what happened to it. Kept apart from ``ReviewDraft.status`` on
    purpose: that is what the operator did with the finding in the queue, this
    is whether the finding was right, and the report is the two side by side.
    """

    VERDICT_CHOICES = [
        ("real", "Real problem"),
        ("not-real", "Not a real problem"),
        ("unsure", "Can't tell"),
    ]

    draft = models.OneToOneField(ReviewDraft, on_delete=models.CASCADE, related_name="audit")
    verdict = models.CharField(max_length=16, choices=VERDICT_CHOICES)
    note = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)

    def __str__(self) -> str:
        return f"Audit of draft #{self.draft_id}: {self.verdict}"


class ReviewRound(models.Model):
    """One review of one head of a PR (review/rounds.py).

    Round 1 is the first review; each later round is a review of a head the
    previous round did not see. Two passes over the same head (the LLM side
    and the agent threads, or a Force Run) share a round.
    """

    MODE_CHOICES = [
        ("full", "Full"),
        ("blockers-only", "Blockers only"),
    ]

    pull_request = models.ForeignKey(
        PullRequest, on_delete=models.CASCADE, related_name="review_rounds"
    )
    number = models.IntegerField()
    head_sha = models.CharField(max_length=64, blank=True, default="")
    mode = models.CharField(max_length=20, choices=MODE_CHOICES, default="full")
    #: Force Run Agents on this head: the operator asked for everything, so
    #: the round policy holds nothing back.
    forced = models.BooleanField(default=False)
    #: The diff this round read, as ``{path: [[new_line, hash], ...]}`` over
    #: its added lines, and every path it touched. What "did this code change
    #: since the last round" is answered from — no git, so a rebase or a
    #: force-push does not make every line look new.
    added_lines = models.JSONField(default=dict)
    files = models.JSONField(default=list)
    #: False when the diff could not be fetched or was too big to keep: no
    #: delta question is answered against this round.
    has_snapshot = models.BooleanField(default=False)
    #: When the follow-up read of earlier findings ran, and what it said.
    followup_at = models.DateTimeField(null=True, blank=True)
    followup_note = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["pull_request", "number"]
        constraints = [
            models.UniqueConstraint(
                fields=["pull_request", "number"], name="reviewround_unique_number"
            ),
        ]

    def __str__(self) -> str:
        return f"Round {self.number} of {self.pull_request}"


class AgentVibe(models.Model):
    """One agent/backend's overall plain-text impression of a PR.

    Sits alongside ReviewDraft rows: each backend produces an `AgentVibe`
    per PR (the overall summary) plus zero or more `ReviewDraft` rows
    (line-specific findings).
    """

    pull_request = models.ForeignKey(
        PullRequest, on_delete=models.CASCADE, related_name="agent_vibes"
    )
    backend = models.CharField(max_length=100)
    vibe_text = models.TextField()
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["backend", "-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["pull_request", "backend"], name="uniq_agentvibe_pr_backend"
            )
        ]

    def __str__(self) -> str:
        return f"Vibe from {self.backend} on {self.pull_request}"


class AntiPattern(models.Model):
    """
    A pattern of review comment the operator doesn't want to make.

    Built from rejected/edited drafts. Used as a lightweight feedback signal
    to reduce pedantic or abrasive suggestions over time.
    """

    pattern_text = models.TextField()
    description = models.TextField(blank=True, default="")
    weight = models.FloatField(default=1.0, validators=[MinValueValidator(0.0)])
    times_triggered = models.IntegerField(default=0)
    is_active = models.BooleanField(default=True)
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="anti_patterns", null=True, blank=True
    )
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    last_matched_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-weight", "-times_triggered"]

    def __str__(self) -> str:
        return f"AntiPattern: {self.pattern_text[:60]}"


class DependencyChange(models.Model):
    """A dependency version change detected in a PR, with optional changelog data.

    Created when a PR modifies dependency files (requirements.txt, pyproject.toml, etc.).
    Changelog data is fetched from PyPI + GitHub and stored for review context.
    """

    pull_request = models.ForeignKey(
        PullRequest, on_delete=models.CASCADE, related_name="dependency_changes"
    )
    package_name = models.CharField(max_length=255)
    ecosystem = models.CharField(max_length=50)  # "python", "java", "rust"
    old_version = models.CharField(max_length=100, blank=True, default="")
    new_version = models.CharField(max_length=100, blank=True, default="")
    source_file = models.CharField(max_length=500)
    changelog_url = models.URLField(max_length=1000, blank=True, default="")
    changelog_text = models.TextField(blank=True, default="")
    repository_url = models.URLField(max_length=1000, blank=True, default="")
    breaking_changes_detected = models.BooleanField(default=False)
    deprecations_detected = models.BooleanField(default=False)
    changelog_fetch_error = models.CharField(max_length=500, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        unique_together = [("pull_request", "package_name", "source_file")]
        ordering = ["package_name"]

    def __str__(self) -> str:
        old = self.old_version or "new"
        new = self.new_version or "removed"
        return f"{self.package_name}: {old} → {new}"


class OperatorAction(models.Model):
    """
    Log of operator actions (accept/reject/edit a draft, dismiss a PR, etc.).

    Primary feedback loop for learning what the operator values.
    """

    ACTION_CHOICES = [
        ("accept_draft", "Accept Draft"),
        ("reject_draft", "Reject Draft"),
        ("edit_draft", "Edit Draft"),
        ("dismiss_pr", "Dismiss PR"),
        ("flag_anti_pattern", "Flag Anti-Pattern"),
        # Shepherding actions (v2 — §2.3)
        ("accept_shepherd", "Accept Shepherd Draft"),
        ("reject_shepherd", "Reject Shepherd Draft"),
        ("edit_shepherd", "Edit Shepherd Draft"),
        # Almost-ready-to-merge queue actions. The reason behind a dismissal
        # lives on MergeReadinessFeedback; this is the audit trail.
        ("lgtm_pr", "LGTM (approved on the forge)"),
        ("merge_pr", "Merged PR"),
        ("dismiss_merge_candidate", "Not Ready to Merge"),
        ("request_rebase", "Asked Author to Rebase"),
        # Zombie Queue dispositions (review/zombie.py)
        ("zombie_dismiss", "Dismiss Zombie"),
        ("zombie_restore", "Restore Zombie"),
        # CI Failures queue (review/ci_failure.py). The reason behind a
        # dismissal lives on CIFailureAssessment; this is the audit trail.
        ("post_ci_failure_comment", "Posted CI-Failure Comment"),
        ("dismiss_ci_failure", "Dismissed CI Failure"),
        ("restore_ci_failure", "Restored CI Failure"),
        ("update_branch_ci_failure", "Merged Base Into PR (CI Failure)"),
        ("post_fork_setup_comment", "Posted Fork-Setup Comment"),
        ("dismiss_fork_setup", "Dismissed Fork Setup"),
        ("restore_fork_setup", "Restored Fork Setup"),
        ("approve_fork_workflows", "Approved Fork Workflow Runs"),
        # Branch CI (review/branch_ci.py): the operator's call on an incident.
        ("branch_ci_verdict", "Branch-CI Verdict"),
        # Re-review rounds: the follow-up read called a finding fixed or
        # declined and the operator said it was not.
        ("reopen_finding", "Reopened Finding"),
    ]
    action_type = models.CharField(max_length=50, choices=ACTION_CHOICES)
    review_draft = models.ForeignKey(
        ReviewDraft, on_delete=models.SET_NULL, null=True, blank=True, related_name="actions"
    )
    pull_request = models.ForeignKey(
        PullRequest, on_delete=models.SET_NULL, null=True, blank=True, related_name="actions"
    )
    notes = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.action_type} at {self.created_at}"


class CostRecord(models.Model):
    """Tracks LLM API token usage and estimated cost per call."""

    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="cost_records")
    pull_request = models.ForeignKey(
        PullRequest, on_delete=models.SET_NULL, null=True, blank=True, related_name="cost_records"
    )
    action_type = models.CharField(max_length=50)  # "review", "tone-guard", "scoring"
    backend = models.CharField(max_length=100, blank=True, default="")
    tokens_in = models.IntegerField(default=0)
    tokens_out = models.IntegerField(default=0)
    # 6 decimal places so small-but-real calls (a short tone-guard rewrite,
    # a cheap local model) don't round down to $0.0000 on /stats.
    estimated_cost_usd = models.DecimalField(
        max_digits=12, decimal_places=6, default=Decimal("0.000000")
    )
    duration_seconds = models.FloatField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.action_type} ({self.backend}): ${self.estimated_cost_usd}"


class TestRun(models.Model):
    """A differential test run for a PR (§9)."""

    RUN_TYPE_CHOICES = [
        ("pr_branch", "PR Branch"),
        ("base_cherry_pick", "Base + Cherry-Picked Tests"),
    ]

    STATUS_CHOICES = [
        ("pending", "Pending"),
        ("running", "Running"),
        ("completed", "Completed"),
        ("failed", "Failed"),
        ("timeout", "Timeout"),
    ]

    VERDICT_CHOICES = [
        ("good", "Good"),
        ("suspect", "Suspect"),
        ("broken", "Broken"),
        ("infra", "Infra"),
    ]

    pull_request = models.ForeignKey(
        PullRequest, on_delete=models.CASCADE, related_name="test_runs"
    )
    run_type = models.CharField(max_length=20, choices=RUN_TYPE_CHOICES)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="pending")
    # PR head commit this run tested — the worker skips PRs whose head
    # already has a run, so unchanged PRs aren't re-tested every poll cycle.
    head_sha = models.CharField(max_length=64, blank=True, default="")
    test_scope = models.JSONField(default=list)
    results = models.JSONField(null=True, blank=True)
    differential_verdict = models.CharField(
        max_length=20, choices=VERDICT_CHOICES, null=True, blank=True
    )
    container_image = models.CharField(max_length=500, blank=True, default="")
    error_log = models.TextField(blank=True, default="")
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        verdict = f" [{self.differential_verdict}]" if self.differential_verdict else ""
        return f"TestRun for {self.pull_request}{verdict}"


class AgentFeedback(models.Model):
    """Feedback sent to an AI agent session that created a PR (v1.25).

    Tracks structured feedback sent directly to Claude Code sessions
    or Codex tasks, as an alternative to posting GitHub comments.
    """

    ASSESSMENT_CHOICES = [
        ("good", "Good"),
        ("needs-work", "Needs Work"),
        ("reject", "Reject"),
    ]

    FEEDBACK_METHOD_CHOICES = [
        ("session-url", "Session URL"),
        ("github-comment", "GitHub Comment"),
    ]

    pull_request = models.ForeignKey(
        PullRequest, on_delete=models.CASCADE, related_name="agent_feedbacks"
    )
    assessment = models.CharField(max_length=20, choices=ASSESSMENT_CHOICES)
    feedback_body = models.TextField()
    feedback_method = models.CharField(
        max_length=20, choices=FEEDBACK_METHOD_CHOICES, default="session-url"
    )
    sent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"Feedback for {self.pull_request}: {self.assessment}"


class LLMBackendFallback(models.Model):
    """Persisted compatibility-probe state for an LLM backend endpoint.

    ``OpenAIBackend`` discovers at runtime whether a given server accepts
    ``response_format=json_object`` and which token-count parameter name it
    requires.  Without persistence those probes repeat on every fresh
    backend instance, wasting API quota with invalid requests.

    One row per ``(provider, model, base_url)`` combination; updated in-place
    each time a fallback is activated.
    """

    provider = models.CharField(max_length=50)
    model = models.CharField(max_length=200)
    base_url = models.CharField(max_length=500, blank=True, default="")
    token_param = models.CharField(max_length=50, default="max_completion_tokens")
    supports_json_object = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "model", "base_url"],
                name="unique_llm_fallback_provider_model_base_url",
            )
        ]
        ordering = ["provider", "model"]

    def __str__(self) -> str:
        base = f" ({self.base_url})" if self.base_url else ""
        return f"LLMBackendFallback: {self.provider}/{self.model}{base}"


class MergeReadinessFeedback(models.Model):
    """What the operator said about an "Almost Ready to Merge" candidate.

    One row per button press: LGTM, merged, not ready (with a reason), or
    "asked the author to rebase". This is the learning input for the queue —
    the same role OperatorAction + AntiPattern play for findings. A dismissal
    carries a reason code and free text, plus a snapshot of the PR's feature
    tokens (author, labels, top-level paths, size bucket) so the scorer can
    later say "you've sent back 3 of 4 PRs like this" without re-deriving
    what the PR looked like at the time.
    """

    VERDICT_CHOICES = [
        ("lgtm", "LGTM"),
        ("merged", "Merged"),
        ("not-ready", "Not Ready"),
        ("rebase-requested", "Rebase Requested"),
    ]

    REASON_CHOICES = [
        ("needs-tests", "Needs tests"),
        ("needs-committer-review", "Needs a committer / domain review"),
        ("not-a-flake", "The CI failure is real"),
        ("wrong-base", "Wrong target branch / backport decision"),
        ("incomplete", "Incomplete or WIP"),
        ("design", "Design concerns"),
        ("risky", "Too risky without more eyes"),
        ("author-unresponsive", "Waiting on the author"),
        ("other", "Other"),
    ]

    pull_request = models.ForeignKey(
        PullRequest, on_delete=models.CASCADE, related_name="merge_feedback"
    )
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="merge_feedback")
    verdict = models.CharField(max_length=20, choices=VERDICT_CHOICES)
    reason_code = models.CharField(max_length=40, choices=REASON_CHOICES, blank=True, default="")
    reason_text = models.TextField(blank=True, default="")
    head_sha = models.CharField(max_length=64, blank=True, default="")
    # {"tokens": [...], "failing_checks": [...], "ci_status": str,
    #  "approvers": [...], "readiness_score": float}
    features = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["project", "verdict"])]

    def __str__(self) -> str:
        reason = f" ({self.reason_code})" if self.reason_code else ""
        return f"{self.verdict}{reason} on {self.pull_request}"


class CICheckHistory(models.Model):
    """What the project has learned about one CI check's honesty.

    ``flaky_count`` is evidence the check flakes: the author rebased after we
    asked and it went green, or the operator marked it flaky. ``real_count``
    is evidence a failure meant something: the operator dismissed a candidate
    with "the CI failure is real", or the re-run still failed. The CI
    classifier blends these (Laplace-smoothed) with its name-based prior, so
    a check the project's config never mentioned can still earn "probably a
    flake" — and a configured-flaky one can lose it.
    """

    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="ci_check_history")
    check_name = models.CharField(max_length=255)
    flaky_count = models.IntegerField(default=0)
    real_count = models.IntegerField(default=0)
    last_failed_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-flaky_count", "check_name"]
        constraints = [
            models.UniqueConstraint(
                fields=["project", "check_name"], name="unique_ci_check_history_per_project"
            )
        ]

    def __str__(self) -> str:
        return f"{self.check_name}: flaky={self.flaky_count} real={self.real_count}"


class CIFailureAssessment(models.Model):
    """Why one PR's CI is red, and the comment drafted for its author.

    One row per PR (review/ci_failure.py), pinned to the head it describes:
    ``head_sha``. A push that fails again re-pins the row and starts over; a
    push (or a re-run) that goes green drops it out of the queue without anyone
    touching it, because the queue filter reads the PR's live ``ci_status`` and
    head. Created ``unclassified`` *before* anything is fetched or asked, the
    way a ZombieAssessment is, so the CI Failures tab lists what was found even
    when the run's budget is spent or no backend is configured.

    ``failures`` is the classification: a list of root causes, not of jobs — a
    compile error that fails nine jobs is one entry naming nine jobs. Each is
    ``{"jobs": [...], "step", "category", "cause", "summary", "remediation",
    "evidence", "source", "url"}`` with ``category`` / ``cause`` from
    ``config.models.CI_FAILURE_CATEGORIES`` / ``CI_FAILURE_CAUSES`` and
    ``source`` saying who decided: ``rule``, ``base``, ``history`` or ``llm``.

    ``disposition`` is the operator's, never the machine's. ``posted`` and
    ``dismissed`` both hide the row *for this head*; the dismissal reason is
    kept because "it's a flake" and "it's real" are evidence about the job
    (``CICheckHistory``), which is how the next classification of that job
    gets better.
    """

    STATUS_CHOICES = [
        ("unclassified", "Not yet classified"),
        ("classified", "Classified"),
        ("resolved", "CI no longer failing"),
    ]

    DISPOSITION_CHOICES = [
        ("pending", "Pending"),
        ("posted", "Posted"),
        ("dismissed", "Dismissed"),
    ]

    DISMISS_REASON_CHOICES = [
        ("flake", "It's a flake — nothing for the author to do"),
        ("real", "It's a real failure, not a flake"),
        ("wrong", "Wrong diagnosis"),
        ("already-told", "The author already knows"),
        ("not-worth", "Not worth a comment"),
        ("other", "Other"),
    ]

    LANE_REAL = "real"
    LANE_FLAKE = "flake"
    LANE_BASE = "base"
    LANE_CHOICES = [
        (LANE_REAL, "Real failure"),
        (LANE_FLAKE, "Likely flake"),
        (LANE_BASE, "Failed on a bad base"),
    ]

    #: Attempts after which the automatic pass stops retrying a failing one.
    MAX_ATTEMPTS = 3

    pull_request = models.OneToOneField(
        PullRequest, on_delete=models.CASCADE, related_name="ci_failure"
    )
    head_sha = models.CharField(max_length=64, blank=True, default="")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="unclassified")
    # The check names that were red when the row was (re)pinned — what the tab
    # shows before a classification exists.
    failing_checks = models.JSONField(default=list, blank=True)
    failures = models.JSONField(default=list, blank=True)
    # Distinct categories across ``failures``, and the overall cause (one of
    # CI_FAILURE_CAUSES, or "mixed"), denormalised for the row's chips.
    categories = models.JSONField(default=list, blank=True)
    cause = models.CharField(max_length=20, blank=True, default="")
    # Which of the three CI tabs lists the row, written with ``failures``
    # (review.ci_failure.lane_for). When no finding is the author's to change:
    # ``base`` if one of them is the base branch's own breakage, else
    # ``flake``. ``real`` for anything else classified, "" until classified —
    # and "" is listed with the real ones, so a row nobody has read yet is not
    # filed under "probably nothing".
    lane = models.CharField(
        max_length=10, choices=LANE_CHOICES, blank=True, default="", db_index=True
    )
    summary = models.TextField(blank=True, default="")
    # The drafted conversation comment, and the operator's rewrite of it when
    # they edited before posting. ``body`` is the one that goes out.
    comment_body = models.TextField(blank=True, default="")
    edited_body = models.TextField(blank=True, default="")
    # Active anti-patterns the draft matched (pattern text), shown as a warning
    # next to the Post button rather than silently dropping the draft.
    anti_pattern_hits = models.JSONField(default=list, blank=True)
    backend_used = models.CharField(max_length=100, blank=True, default="")
    attempts = models.IntegerField(default=0)
    last_error = models.CharField(max_length=500, blank=True, default="")
    classified_at = models.DateTimeField(null=True, blank=True)

    disposition = models.CharField(
        max_length=20, choices=DISPOSITION_CHOICES, default="pending", db_index=True
    )
    dismiss_reason = models.CharField(
        max_length=20, choices=DISMISS_REASON_CHOICES, blank=True, default=""
    )
    dismiss_note = models.TextField(blank=True, default="")

    # The last comment that went out for this PR, on whichever head. Kept across
    # a re-pin so the tab can say "you commented on this PR's CI two days ago"
    # before the operator does it again.
    posted_at = models.DateTimeField(null=True, blank=True)
    posted_sha = models.CharField(max_length=64, blank=True, default="")
    forge_comment_id = models.BigIntegerField(null=True, blank=True)
    # ``issue-comment`` for a conversation comment (what can be deleted again),
    # ``review`` for the body-only review a forge without conversation comments
    # gets instead. "" on rows from before the field; those were all issue
    # comments, and are read as one.
    forge_comment_kind = models.CharField(max_length=20, blank=True, default="")
    # When frank took ``forge_comment_id`` back off the PR and why — the head
    # moved past the commit it was about, CI went green, or the fork's setup
    # started working (review/comment_cleanup.py). Cleared by the next post.
    comment_retracted_at = models.DateTimeField(null=True, blank=True)
    comment_retract_reason = models.CharField(max_length=200, blank=True, default="")
    post_count = models.IntegerField(default=0)

    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    objects: models.Manager[CIFailureAssessment] = models.Manager()

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"CI failure on {self.pull_request} [{self.status}/{self.disposition}]"

    @staticmethod
    def queue_q(lane: str | None = None) -> Q:
        """A ``Q`` over ``PullRequest`` for the CI-failure tabs' rows.

        Open, still red on the head the row describes, not yet answered, and
        not a fork-setup problem (:meth:`ForkSetupAssessment.covers_q`).
        Reading the PR's live ``ci_status`` and ``head_sha`` here (rather than
        trusting the row) is what makes a green re-run or a push drop a PR out
        of the queue with nothing having to notice and clean up.

        ``lane`` picks one tab: ``LANE_FLAKE`` and ``LANE_BASE`` are the rows
        classified as nothing for the author to change (a flake; the base
        branch's own breakage), ``LANE_REAL`` every other row — including the
        unclassified ones, which have no lane yet. ``None`` is all of them,
        for the callers that mean "has a pending CI-failure row".
        """
        # A PR whose red check is fork-setup guidance (nothing ran, so there is
        # no log to explain) lives in the Fork Setup tab instead.
        q = Q(
            state="open",
            ci_status="fail",
            ci_failure__disposition="pending",
            ci_failure__status__in=("unclassified", "classified"),
            ci_failure__head_sha=F("head_sha"),
        )
        if lane in (CIFailureAssessment.LANE_FLAKE, CIFailureAssessment.LANE_BASE):
            q &= Q(ci_failure__lane=lane)
        elif lane == CIFailureAssessment.LANE_REAL:
            q &= Q(ci_failure__lane__in=("", CIFailureAssessment.LANE_REAL))
        return q & ~ForkSetupAssessment.covers_q()

    @property
    def is_classified(self) -> bool:
        return self.status == "classified"

    @property
    def gave_up(self) -> bool:
        """Whether the automatic pass has stopped retrying this one."""
        return self.status == "unclassified" and self.attempts >= self.MAX_ATTEMPTS

    @property
    def body(self) -> str:
        """The comment as it would be posted: the operator's edit if there is one."""
        return self.edited_body or self.comment_body

    @property
    def is_current(self) -> bool:
        """Whether this row still describes the PR's head."""
        return bool(self.head_sha) and self.head_sha == self.pull_request.head_sha


class ForkSetupAssessment(models.Model):
    """Why one PR's CI never ran, and what the author (or a maintainer) has to change.

    One row per PR (review/fork_setup.py), pinned to ``head_sha`` like a
    CIFailureAssessment. Not a CI failure: nothing failed, nothing ran. On
    Apache Spark a PR's tests run in the contributor's fork and the PR carries
    a ``Build`` check mirroring that run; when there is no usable run, the
    check is ``action_required`` guidance instead ("PR build setup requires
    attention"), and the fix is a setting on the fork, not a change to the code.
    The other half is upstream: workflow runs from a first-time contributor's
    fork wait for a maintainer to approve them.

    ``problems`` is the diagnosis: ``[{"kind", "who", "summary", "remediation",
    "evidence", "url"}]`` with ``kind`` from ``review.fork_setup.KINDS`` and
    ``who`` one of ``author`` / ``maintainer`` / ``none`` (``none``: the run
    exists and the mirror check just has not caught up). ``needs_author`` and
    ``needs_maintainer`` are denormalised from it for the queue filter, and
    ``covers_ci_failure`` (a setup problem, and no other red check) is what
    keeps the PR out of the CI Failures tab: a comment telling the author to
    read a log that does not exist helps nobody.

    ``disposition`` is the operator's. Approving the waiting runs is its own
    action and clears ``needs_maintainer`` without touching the disposition.
    """

    STATUS_CHOICES = [
        ("unchecked", "Not yet checked"),
        ("diagnosed", "Diagnosed"),
        ("resolved", "Nothing to do"),
    ]

    DISPOSITION_CHOICES = [
        ("pending", "Pending"),
        ("posted", "Posted"),
        ("dismissed", "Dismissed"),
    ]

    DISMISS_REASON_CHOICES = [
        ("fixed", "The author already fixed it"),
        ("already-told", "The author already knows"),
        ("wrong", "Wrong diagnosis"),
        ("not-worth", "Not worth a comment"),
        ("other", "Other"),
    ]

    #: Attempts after which the automatic pass stops retrying a failing one.
    MAX_ATTEMPTS = 3

    pull_request = models.OneToOneField(
        PullRequest, on_delete=models.CASCADE, related_name="fork_setup"
    )
    head_sha = models.CharField(max_length=64, blank=True, default="")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="unchecked")
    problems = models.JSONField(default=list, blank=True)
    kinds = models.JSONField(default=list, blank=True)
    needs_author = models.BooleanField(default=False)
    needs_maintainer = models.BooleanField(default=False)
    # The author's setup problem is the *only* red on the head: every failing
    # check is setup guidance. Only then does the PR leave the CI Failures
    # tab — a PR with a CLA check to sign and a failing test has a log to read.
    covers_ci_failure = models.BooleanField(default=False)
    # Where the PR comes from: ``owner/repo`` of the fork ("" when it was
    # deleted) — what every link in the draft points at.
    fork_full_name = models.CharField(max_length=255, blank=True, default="")
    # Upstream workflow runs for this head awaiting approval:
    # ``[{"id", "name", "path", "url", "created_at", "on_base"}]``. ``on_base``
    # is False when the workflow file is not on the base branch, i.e. it comes
    # from the PR's own branch — the one to read before approving.
    awaiting_runs = models.JSONField(default=list, blank=True)
    comment_body = models.TextField(blank=True, default="")
    edited_body = models.TextField(blank=True, default="")
    anti_pattern_hits = models.JSONField(default=list, blank=True)
    attempts = models.IntegerField(default=0)
    last_error = models.CharField(max_length=500, blank=True, default="")
    checked_at = models.DateTimeField(null=True, blank=True)

    disposition = models.CharField(
        max_length=20, choices=DISPOSITION_CHOICES, default="pending", db_index=True
    )
    dismiss_reason = models.CharField(
        max_length=20, choices=DISMISS_REASON_CHOICES, blank=True, default=""
    )
    dismiss_note = models.TextField(blank=True, default="")

    # Kept across a re-pin, so the panel can say "you already told them" the
    # next time the same author's fork is the problem.
    posted_at = models.DateTimeField(null=True, blank=True)
    posted_sha = models.CharField(max_length=64, blank=True, default="")
    forge_comment_id = models.BigIntegerField(null=True, blank=True)
    # ``issue-comment`` for a conversation comment (what can be deleted again),
    # ``review`` for the body-only review a forge without conversation comments
    # gets instead. "" on rows from before the field; those were all issue
    # comments, and are read as one.
    forge_comment_kind = models.CharField(max_length=20, blank=True, default="")
    # When frank took ``forge_comment_id`` back off the PR and why — the head
    # moved past the commit it was about, CI went green, or the fork's setup
    # started working (review/comment_cleanup.py). Cleared by the next post.
    comment_retracted_at = models.DateTimeField(null=True, blank=True)
    comment_retract_reason = models.CharField(max_length=200, blank=True, default="")
    post_count = models.IntegerField(default=0)
    approved_at = models.DateTimeField(null=True, blank=True)
    approved_run_ids = models.JSONField(default=list, blank=True)

    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    objects: models.Manager[ForkSetupAssessment] = models.Manager()

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"Fork setup on {self.pull_request} [{self.status}/{self.disposition}]"

    @staticmethod
    def queue_q() -> Q:
        """A ``Q`` over ``PullRequest`` for the Fork Setup tab's rows.

        Open, diagnosed on the PR's current head, and something still to do:
        a comment nobody has posted or dismissed, or runs nobody has approved.
        A push moves ``head_sha`` and drops the row with nothing to clean up.
        """
        current = Q(
            state="open",
            fork_setup__status="diagnosed",
            fork_setup__head_sha=F("head_sha"),
        )
        return current & (
            Q(fork_setup__needs_author=True, fork_setup__disposition="pending")
            | Q(fork_setup__needs_maintainer=True)
        )

    @staticmethod
    def covers_q() -> Q:
        """PRs whose red CI is entirely a fork-setup problem for the author, on this head.

        The CI Failures tab leaves these out: there is no log to explain, and
        the Fork Setup draft says the specific thing to change. A PR with any
        other failing check stays there too (``covers_ci_failure`` is False).
        """
        return Q(
            fork_setup__status="diagnosed",
            fork_setup__needs_author=True,
            fork_setup__covers_ci_failure=True,
            fork_setup__head_sha=F("head_sha"),
        )

    @property
    def is_diagnosed(self) -> bool:
        return self.status == "diagnosed"

    @property
    def gave_up(self) -> bool:
        return self.status == "unchecked" and self.attempts >= self.MAX_ATTEMPTS

    @property
    def body(self) -> str:
        """The comment as it would be posted: the operator's edit if there is one."""
        return self.edited_body or self.comment_body

    @property
    def is_current(self) -> bool:
        return bool(self.head_sha) and self.head_sha == self.pull_request.head_sha


class SecurityReport(models.Model):
    """A security vulnerability report submitted for triage.

    Supports manual paste and email ingestion. LLM-based triage assesses
    POC validity, checks for expected/documented behavior, and searches
    public CVE databases for duplicates.
    """

    STATUS_CHOICES = [
        ("new", "New"),
        ("triaging", "Triaging"),
        ("valid", "Valid"),
        ("invalid", "Invalid"),
        ("duplicate", "Duplicate"),
        ("expected-behavior", "Expected Behavior"),
        # The two verdicts between valid and invalid that a real backlog is
        # mostly made of, from Apache Magpie's triage taxonomy: the code does
        # what the report says, but the attack sits outside the security
        # model. Defense-in-depth still owes an ordinary (non-CVE) fix;
        # info-only owes an explanation and nothing else.
        ("defense-in-depth", "Defense in Depth"),
        ("info-only", "Info Only"),
        # A report the operator (or the close-addressed workflow) has ruled
        # addressed — the fix landed or the recheck said "likely-fixed". Not
        # "invalid" (that was never a real issue): "closed" was real and is
        # done. Separate tab so the active backlog and the archive don't mix.
        ("closed", "Closed"),
    ]

    #: The machine's triage class, staged like ``auto_triage_status`` and never a
    #: verdict. Six classes plus the honest "not sure", adapted from Apache
    #: Magpie's ``security-issue-triage`` skill; see ``security/prompt.py``.
    DISPOSITION_CHOICES = [
        ("VALID", "Valid"),
        ("DEFENSE-IN-DEPTH", "Defense in depth"),
        ("INFO-ONLY", "Info only"),
        ("INVALID", "Invalid"),
        ("PROBABLE-DUP", "Probable duplicate"),
        ("FIX-ALREADY-PUBLIC", "Fix already public"),
        ("UNCERTAIN", "Uncertain"),
    ]

    SOURCE_CHOICES = [
        ("paste", "Pasted"),
        ("email", "Email"),
        ("zip", "Zip import"),
        # Findings filed by the scheduled introduced-CVE scan (a per-project
        # daily/weekly/monthly check-in that walks recent changes for new CVEs).
        # A separate queue for triaging: the scan files these, the operator
        # rules on them the way they rule on pasted reports.
        ("introduced-scan", "Introduced-CVE scan"),
        # Findings filed by the variant-analysis scan: one agent per confirmed
        # past CVE, looking for the same bug pattern elsewhere.
        ("variant-scan", "Variant scan"),
    ]
    RELAY_KIND_CHOICES = [
        ("asf-security", "ASF Security Team"),
        ("ghsa", "GitHub Security Advisory"),
    ]

    SEVERITY_CHOICES = [
        ("critical", "Critical"),
        ("high", "High"),
        ("medium", "Medium"),
        ("low", "Low"),
        ("informational", "Informational"),
        ("unknown", "Unknown"),
    ]

    #: A list/export filter that is not a status: rows carrying a CVE id with no
    #: branch recorded as fixing them. It lives on the model, next to
    #: STATUS_CHOICES, because the dashboard tab and the CSV export both have to
    #: mean the same thing by it — the export honours whichever filter the page is
    #: showing, so a filter the page understands and the export doesn't is a 400 on
    #: the Export button.
    CVE_NO_BRANCH_FILTER = "cve-no-branch"

    #: The other cross-cutting filter: reports ruled valid but with no CVE id yet.
    #: The worklist for "confirmed real, not yet CVE'd" — the queue an operator
    #: works through to push for CVE assignment. Lives on the model for the same
    #: reason ``CVE_NO_BRANCH_FILTER`` does: the tab and the export have to mean
    #: the same thing by it, or the Export button 400s on a tab the page offered.
    VALID_NO_CVE_FILTER = "valid-no-cve"

    #: The cross-cutting filter for findings filed by the scheduled introduced-CVE
    #: scan: a separate queue for triaging, the way "CVE, No Branch" is a separate
    #: worklist. The key is the source value itself, so the tab's ``?status=`` URL
    #: reads as ``?status=introduced-scan`` and the export honours it the same way.
    INTRODUCED_SCAN_FILTER = "introduced-scan"

    #: The cross-cutting filter for findings filed by the variant-analysis scan:
    #: one agent per confirmed past CVE looking for the same bug pattern elsewhere.
    #: Same shape as the introduced-scan filter — the key is the source value.
    VARIANT_SCAN_FILTER = "variant-scan"

    #: The cross-cutting filter for closed reports: the archive tab, separate
    #: from the active backlog. A report is closed when the fix landed or the
    #: recheck said "likely-fixed" — the close-addressed workflow moves it
    #: here. The key is the status value, so the tab's ``?status=`` URL reads
    #: as ``?status=closed``.
    CLOSED_FILTER = "closed"

    #: Statuses that owe no fix, so no branch is the answer rather than a gap.
    #: ``duplicate`` is here because that is what ``matched_cve_id`` was built for —
    #: without it the queue on a real backlog is almost entirely "dup of CVE-X", and
    #: a queue you have to skim past is one nobody opens twice.
    #:
    #: A tuple for a stable order in the emitted parameters and in anything that
    #: prints them; the SQL text is identical either way, since ``IN`` values are
    #: bound parameters rather than inlined.
    NO_FIX_OWED_STATUSES = ("invalid", "expected-behavior", "duplicate", "info-only", "closed")

    @classmethod
    def list_filters(cls) -> set[str]:
        """Every legal value of the list page's ``?status=`` and the export's
        ``--status``, statuses plus the cross-cutting filters.

        One definition because the dashboard, the export view and
        ``export_security_csv`` each validate the same parameter, and the two that
        hand-copied the set are the two that would disagree after the next filter.
        """
        return {key for key, _ in cls.STATUS_CHOICES} | {
            cls.CVE_NO_BRANCH_FILTER,
            cls.VALID_NO_CVE_FILTER,
            cls.INTRODUCED_SCAN_FILTER,
            cls.VARIANT_SCAN_FILTER,
            cls.CLOSED_FILTER,
        }

    @staticmethod
    def confirmed_branch_q() -> Q:
        """Match rows whose ``fixed_in_branch`` somebody actually vouched for.

        ``branch_scan`` writes that column itself when a branch name contains the
        report's CVE id, so "the field is non-empty" stopped meaning "a human
        settled this". Three readers mean the second thing and each spelled the
        first: :meth:`operator_has_ruled_q`, the expensive version-map/verifier
        fan-out in the dashboard and the worker, and
        :meth:`cve_without_branch_q`. Spelled once, because the next reader will
        get it wrong the same way — the two that already had were both "skip the
        expensive work, the operator has an answer" when nobody had answered.
        """
        return ~Q(fixed_in_branch="") & Q(branch_match_applied=False)

    @property
    def has_confirmed_branch(self) -> bool:
        """:meth:`confirmed_branch_q`, for one instance."""
        return bool(self.fixed_in_branch and not self.branch_match_applied)

    @staticmethod
    def operator_has_ruled_q() -> Q:
        """:attr:`operator_has_ruled`, for a queryset.

        A property can't be used in a filter, so the selectors that pick reports for
        bulk work were testing it in Python against a list materialised before the
        loop. That reintroduces the race the close path already re-reads status to
        avoid: a run over a few thousand reports takes real wall-clock time, and a
        verdict typed at minute three is invisible to a snapshot taken at minute zero.
        """
        return ~Q(operator_notes="") | ~Q(matched_cve_id="") | SecurityReport.confirmed_branch_q()

    @property
    def operator_has_ruled(self) -> bool:
        """Whether the operator has put anything of their own on this report.

        The bulk paths — re-run triage, re-run procedural — use this to leave
        already-worked reports alone, and each of them used to spell the test out
        inline. Spelled once because every new operator-owned field has to join it:
        ``fixed_in_branch`` did not, and a report with a branch recorded was re-billed
        for two LLM calls and had a fresh suggestion staged over the operator's work.

        ``branch_match_applied`` is the exception, and it is load-bearing:
        :mod:`franktheunicorn.security.branch_scan` writes ``fixed_in_branch``
        itself when a branch name contains the report's CVE id. That is the
        machine's answer, not the operator's, so counting it here made a git sweep
        silently retire an untriaged report from every bulk path *and* made the
        procedural-close flash report it under "skipped (operator-ruled: notes, a
        CVE, or a fix branch)" — a false statement about a report nobody had
        looked at.
        """
        return bool(self.operator_notes or self.matched_cve_id or self.has_confirmed_branch)

    @staticmethod
    def cve_without_branch_q() -> Q:
        """Match reports with a CVE id and nothing recorded as fixing it.

        ``__gt=""`` rather than ``~Q(matched_cve_id="")``: for a non-null CharField
        the two select the same rows, but ``NOT (col = '')`` is not answerable from
        an index, so the negated form quietly makes the predicate unindexable —
        measured as a full SCAN with an index present where ``> ''`` SEARCHes it.
        Nothing indexes this column today; the point is that whoever adds the index
        to fix a slow queue gets the speedup instead of concluding it didn't help.
        The status clause stays negated because there is no index to lose there and
        no useful one to add — five values over the whole table.

        ``duplicate_of`` as well as the ``duplicate`` status, because
        :mod:`franktheunicorn.security.duplicates` links without judging and
        deliberately never sets that status — so a backlog-detected duplicate is
        still ``new``/``valid``, and six findings of one missing check in a shared
        helper would be six rows in the queue.

        "No branch" means no *confirmed* branch — a machine tie from
        ``branch_scan`` stays in the queue. This is a worklist and a count the
        operator works through, so retiring rows on evidence this same class says
        is not a ruling would silently shrink it on the machine's word. The tie is
        still worth having here: the row renders the branch and the reason that
        found it, so confirming one is a glance rather than git archaeology, which
        was the point of the sweep. ``recheck.untriaged_by_project`` draws the
        line the other way on purpose — that one is deciding whether to spend a
        cloud agent, not what the operator has to look at.

        ``fix_branch_primary`` counts here too: it is the scan's own answer to
        "which branch carries the fix", imported through the review sheet by the
        operator, so a non-empty value is a branch the operator endorsed by
        importing — not a machine tie like ``branch_match_applied``. Without this,
        a report the scan found a branch for stayed in the "no branch" queue on the
        strength of an empty ``fixed_in_branch``, which is the field the operator
        types but not the only one that records a branch. The "(none)" sentinel the
        scan emits for "no branch" is normalised to empty on import, so it doesn't
        read as a branch name.
        """
        return (
            Q(matched_cve_id__gt="")
            & ~SecurityReport.confirmed_branch_q()
            & Q(fix_branch_primary="")
            & Q(duplicate_of__isnull=True)
            & ~Q(status__in=SecurityReport.NO_FIX_OWED_STATUSES)
        )

    @staticmethod
    def valid_without_cve_q() -> Q:
        """Match reports ruled valid but carrying no CVE id.

        The "confirmed real, not yet CVE'd" worklist — the queue an operator works
        through to push for CVE assignment. ``status="valid"`` is the operator's
        ruling that the report is a real hole, and ``matched_cve_id=""`` is the gap
        this tab exists to surface. ``__gt=""`` is not used here because the empty
        case is the one we want, and there is no index on this column to lose by
        negating; the ``status="valid"`` half is the selective one anyway.
        """
        return Q(status="valid") & Q(matched_cve_id="")

    @staticmethod
    def introduced_scan_q() -> Q:
        """Match findings filed by the scheduled introduced-CVE scan.

        A separate queue for triaging: the scan walks recent changes for newly
        introduced CVEs and files each as a report with
        ``source="introduced-scan"``. This tab is the worklist for those, the way
        "CVE, No Branch" is the worklist for confirmed-but-unfixed. The filter is on
        ``source`` (not ``status``) because these start ``new`` and the operator
        rules on them the way they rule on any pasted report.
        """
        return Q(source="introduced-scan")

    @staticmethod
    def variant_scan_q() -> Q:
        """Match findings filed by the variant-analysis scan (source, not status)."""
        return Q(source="variant-scan")

    @staticmethod
    def closed_q() -> Q:
        """Match reports moved to the closed archive.

        A closed report was real and is done — the fix landed or the recheck
        said "likely-fixed" — so it sits in its own tab, away from the active
        backlog. Distinct from "invalid" (never a real issue): "closed" was
        real and has been addressed.
        """
        return Q(status="closed")

    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name="security_reports",
        null=True,
        blank=True,
    )
    title = models.CharField(max_length=500, blank=True, default="")
    raw_text = models.TextField()
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default="paste")
    reporter_name = models.CharField(max_length=255, blank=True, default="")
    reporter_email = models.CharField(max_length=255, blank=True, default="")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="new")

    # The machine's suggested verdict, staged rather than applied. Triage
    # writes this — "valid", "invalid", "expected-behavior", or blank for
    # inconclusive — and leaves ``status`` alone, so ``status`` is the
    # operator's field and theirs alone: a non-auto status is unambiguously a
    # ruling, not a machine claim the operator never saw. The detail page
    # shows the suggestion with an Agree button that copies it into
    # ``status``. Blank means "triage ran but the model didn't commit" or
    # "never triaged"; the two are told apart by whether the assessment
    # fields below are populated.
    auto_triage_status = models.CharField(max_length=20, blank=True, default="")
    #: The class behind that suggestion, kept even where statuses collapse it:
    #: PROBABLE-DUP and FIX-ALREADY-PUBLIC both end in no CVE for this report,
    #: but the operator's next step differs (link the duplicate / confirm the
    #: public fix covers it). Blank when the model did not say.
    auto_triage_disposition = models.CharField(
        max_length=24, blank=True, default="", choices=DISPOSITION_CHOICES
    )
    #: The one line of the security model or project context the model says
    #: its disposition rests on, verbatim. Empty when it cited nothing, which
    #: is itself worth seeing: a confident class with no quoted rule is a guess.
    triage_model_quote = models.TextField(blank=True, default="")
    #: Prompt-injection patterns in the report's text (title, raw text, parsed
    #: POC), by name, written by ``security.intake.record_injection_hits`` the
    #: moment the row exists and again once triage fills the POC. Empty is
    #: clean. The verifier and fix agent keep their own per-launch copies
    #: (``fix_injection_hits``); this one is the callout above the report
    #: text, there before anyone clicks anything, and the thing to read when a
    #: later verdict on this report looks steered.
    injection_hits = models.JSONField(default=list, blank=True)

    # LLM-parsed structured fields (populated by triage pipeline)
    parsed_component = models.CharField(max_length=500, blank=True, default="")
    parsed_poc = models.TextField(blank=True, default="")
    parsed_impact = models.TextField(blank=True, default="")
    #: The severity the *reporter* claims, as the parse step read it off the
    #: report. Attacker-supplied and routinely inflated, so it is context and
    #: never a rating: it goes to the verifier labelled as the reporter's, and
    #: the page shows it as "reporter claims". ``assessed_severity`` below is
    #: frank's analysis or the operator's ruling and nothing else. Apache
    #: Magpie's rule, "treat every reporter-supplied CVSS score as informational
    #: background only" (``AGENTS.md`` at apache/magpie commit
    #: dadb315caa8b881fc1d2195bef03223dac25915a).
    claimed_severity = models.CharField(max_length=20, choices=SEVERITY_CHOICES, default="unknown")
    #: frank's rating: written by the triage analysis step, the verdict form or
    #: the sheet import. Until migration 0062 the parse step wrote the reporter's
    #: claim here too; rows from before that keep whatever they had.
    assessed_severity = models.CharField(max_length=20, choices=SEVERITY_CHOICES, default="unknown")

    # LLM triage analysis
    triage_summary = models.TextField(blank=True, default="")
    is_expected_behavior = models.BooleanField(default=False)
    expected_behavior_explanation = models.TextField(blank=True, default="")
    poc_assessment = models.TextField(blank=True, default="")
    poc_plausible = models.BooleanField(null=True, blank=True)
    #: The model's explicit Y/N/M on whether the reported event is real, written
    #: by the triage analysis step. ``poc_plausible`` (the bool above) is the
    #: older projection of this — yes→True, no→False, maybe→None — kept because
    #: a lot of code reads the bool. This field carries the honest "maybe" the
    #: bool cannot: a deliberate hedge is distinct from "the model didn't
    #: say", so the list can sort real-first and the badge can show M.
    #: Blank when triage hasn't assessed the report.
    POC_PLAUSIBLE_VERDICT_CHOICES = [
        ("", "Not assessed"),
        ("yes", "Yes — real"),
        ("no", "No — not real"),
        ("maybe", "Maybe"),
    ]
    poc_plausible_verdict = models.CharField(
        max_length=10,
        blank=True,
        default="",
        choices=POC_PLAUSIBLE_VERDICT_CHOICES,
        db_index=True,
    )

    # Sandbox execution (optional follow-up)
    sandbox_requested = models.BooleanField(default=False)
    sandbox_result = models.TextField(blank=True, default="")
    sandbox_verdict = models.CharField(max_length=20, blank=True, default="")

    # Exploit verification (optional follow-up). A coding agent attempts to
    # reproduce the exploit — set up the preconditions, run the PoC, observe.
    # Sibling of the sandbox (which runs parsed_poc as a bare script) and the
    # deep verifier (which reads the code without running anything). Driven by
    # the "Attempt to verify exploit" button or --verify-exploit at import.
    exploit_requested = models.BooleanField(default=False)
    exploit_verdict = models.CharField(max_length=20, blank=True, default="")
    exploit_result = models.TextField(blank=True, default="")
    exploit_checked_at = models.DateTimeField(null=True, blank=True)

    # Patch evaluation (optional follow-up). A coding agent reads the proposed
    # patch and judges it on its merits — is this a good change, setting aside
    # whether it fixes the security hole — and drafts a JIRA-style ticket for
    # the non-security version of the change (no CVE/vuln/exploit language, just
    # a normal improvement). For a report ruled "not a security issue" whose
    # patch is still a decent cleanup: the security path (private ticket, no
    # PR) doesn't apply, so the operator needs the patch reviewed and a ticket
    # they can file the normal way. Driven by the "Evaluate the proposed patch"
    # button. Sibling of the exploit verifier (one agent run, default branch,
    # read-only — it reviews, it doesn't run code).
    patch_eval_requested = models.BooleanField(default=False)
    patch_eval_verdict = models.CharField(max_length=20, blank=True, default="")
    patch_eval_result = models.TextField(blank=True, default="")
    patch_eval_checked_at = models.DateTimeField(null=True, blank=True)

    # Hardening-ideas mine: an agent read this CVE report looking for ordinary
    # hardening / improvement ideas that are not (or no longer) security issues,
    # and filed HardeningIdea rows. Stamped whether or not any ideas came out —
    # a re-press must not re-issue the same ideas against a report we already
    # walked. See security/hardening_ideas.py.
    hardening_scanned_at = models.DateTimeField(null=True, blank=True)
    hardening_idea_count = models.IntegerField(default=0)

    # CVE dedup — against the *public* record.
    cve_matches = models.JSONField(default=list, blank=True)
    matched_cve_id = models.CharField(max_length=50, blank=True, default="")

    # State of the CVE record at the ASF CVE process service
    # (cveprocess.apache.org), when matched_cve_id is one of theirs and
    # somebody has pressed the button to look. Written by
    # security.cve_api.fetch_record via the dashboard — never inferred from
    # NVD, whose "status" means something else entirely.
    #: RESERVED / PUBLISHED / REJECT track the record's lifecycle; "unknown"
    #: means the service answered but said nothing recognisable (the API is
    #: young — see the unknown-response logging in security.cve_api).
    CVE_RECORD_STATE_CHOICES = [
        ("", "Never checked"),
        ("RESERVED", "Reserved"),
        ("PUBLISHED", "Published"),
        ("REJECT", "Rejected"),
        ("DRAFT", "Draft (ASF workflow)"),
        ("REVIEW", "In review (ASF workflow)"),
        ("READY", "Ready to publish (ASF workflow)"),
        ("PUBLIC", "Public (sent to cve.org)"),
        ("unknown", "Unrecognised response"),
    ]
    cve_record_state = models.CharField(
        max_length=20, blank=True, default="", choices=CVE_RECORD_STATE_CHOICES
    )
    cve_record_checked_at = models.DateTimeField(null=True, blank=True)

    # Dedup against your own backlog, which is a different question and the one that
    # bites at volume. A scanner archive emits one finding per site, so a missing
    # check in a shared helper arrives as six findings against six callers; two scans
    # of the same repo duplicate everything; a public disclosure gets forwarded by
    # three people. Working through several hundred of those, the expensive mistake
    # isn't mis-triaging one report, it's investigating the same hole four times —
    # or fixing it once and leaving three open rows that read as live vulnerabilities.
    #
    # SET_NULL rather than CASCADE: deleting the report you kept must not delete the
    # duplicates pointing at it. They'd be the only remaining record of the finding.
    duplicate_of = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="duplicates",
    )
    duplicate_confidence = models.FloatField(null=True, blank=True)
    # What pushed it over the threshold, in words. A bare 0.72 is not something an
    # operator can check, and a heuristic link is only worth having if it gets
    # checked. See security.duplicates.score_pair for what goes in here.
    duplicate_reason = models.CharField(max_length=500, blank=True, default="")

    # Operator verdict
    operator_notes = models.TextField(blank=True, default="")

    # What somebody who isn't the operator said about this report. A security
    # backlog gets ruled on by more people than the one maintainer running this
    # install — on an ASF project that's the PMC — and they are not going to be
    # handed a Tailscale address and a login. So the collaboration path is a CSV
    # round-trip through a shared spreadsheet (see security.sheet_sync), and this
    # is the column they write in.
    #
    # Deliberately not operator_notes: merging two people's notes into one field
    # means the next export can't tell whose text it's sending back out, and an
    # import silently overwrites whichever was edited more recently. Two fields
    # cost a migration; one field costs somebody's review comment.
    external_notes = models.TextField(blank=True, default="")
    # When external_notes last actually changed, not when the row was last
    # imported — a re-import of an unedited sheet must not make stale comments
    # look fresh, which is the whole reason this isn't just updated_at.
    external_notes_at = models.DateTimeField(null=True, blank=True)

    # A scanner's own id for this finding (e.g. "f001"), when the report came out
    # of a findings manifest rather than a standalone file. Kept because it's the
    # join key the archive itself uses: PATCHES/bug_N/meta.json names the finding
    # its patch fixes, which is how proposed_patch below gets attached.
    finding_id = models.CharField(max_length=100, blank=True, default="")

    # A proposed fix shipped alongside the finding. Scanner archives carry one
    # patch per finding and they're the most directly actionable thing in the
    # bundle, so they're kept and shown rather than skipped as "not a report".
    proposed_patch = models.TextField(blank=True, default="")
    proposed_patch_path = models.CharField(max_length=500, blank=True, default="")

    # When the vulnerable code was introduced, from git history alone. One answer
    # per report rather than per branch — unlike "is it there", "when did it get
    # there" has a single answer, and the release tags containing that commit are
    # a definitive affected-versions list where file presence is circumstantial.
    introduced_commit = models.CharField(max_length=64, blank=True, default="")
    introduced_at = models.DateTimeField(null=True, blank=True)
    #: ``patch-line`` (pickaxed the removed lines, a real answer) or
    #: ``file-added`` (only when the file appeared, a floor). Kept because the
    #: two are worth very different amounts and collapsing them hides which.
    introduced_method = models.CharField(max_length=20, blank=True, default="")
    #: Release tags containing :attr:`introduced_commit`, oldest first, capped —
    #: a 2014 Spark commit is in 86 releases and the list is not the answer.
    introduced_releases = models.JSONField(default=list, blank=True)
    #: How many releases contain it, before that cap.
    introduced_release_count = models.IntegerField(default=0)
    introduced_summary = models.TextField(blank=True, default="")

    # The operator's canonical affected-versions answer — the sentence that
    # goes in an advisory. Distinct from the machine-gathered evidence
    # (verifier/version-map branch rows, the introduction scan's release list)
    # on purpose: those are inputs, this is the verdict, and a verdict
    # somebody can act on has to be one field the operator owns. The detail
    # page offers a copy button to seed it from the machine's rollup so the
    # operator doesn't retype what the agent already worked out.
    affected_versions = models.TextField(blank=True, default="")

    # The one-click fix agent (security.fix_agent): a button press launches a
    # Cursor cloud agent that applies the scanner's patch, scrubs the wording
    # so nothing about the branch or comments says "security", and pushes an
    # innocuously-named branch to the operator's fork. These track that:
    # which branch the fix is based on (master vs branch-3.5, read off the
    # archive name), the branch the agent pushed, and the Cursor agent/run ids
    # so a refresh can ask the API where the run got to.
    fix_base_branch = models.CharField(max_length=100, blank=True, default="")
    fix_branch = models.CharField(max_length=200, blank=True, default="")
    #: Tip of ``fix_branch`` when it was last seen, which is how a relaunch tells
    #: "the branch we gave up on" from "that name, repushed by this run".
    fix_branch_sha = models.CharField(max_length=64, blank=True, default="")
    #: ``[{"branch": ..., "sha": ...}]`` abandoned by a relaunch. The refresh asks
    #: the fork rather than this row, so an abandoned branch comes straight back
    #: and gets reported as the new run's result unless it is remembered here.
    fix_superseded = models.JSONField(default=list, blank=True)
    fix_agent_id = models.CharField(max_length=100, blank=True, default="")
    fix_run_id = models.CharField(max_length=100, blank=True, default="")
    #: "" (never launched), "launched", "branch-pushed", "finished-no-branch"
    #: (terminal: the run ended with no branch naming the finding), "failed".
    fix_status = models.CharField(max_length=20, blank=True, default="")
    fix_status_detail = models.CharField(max_length=300, blank=True, default="")
    #: Prompt-injection patterns the report tripped at launch. Its own field
    #: because ``refuse_on_injection`` defaults False and "recorded on the row"
    #: is then the whole mitigation — so it has to reach the operator in every
    #: state, not just the failed one, next to the branch they are about to judge.
    fix_injection_hits = models.JSONField(default=list, blank=True)
    #: Security-saying wording found on the fix branch name(s) by
    #: ``security.fix_language.scan_branches`` at the last refresh: a CVE id, a
    #: phrase like "sql injection", or the report's own identifiers. Empty is
    #: clean. Never a block (frank does not open the PR), always a red badge:
    #: the branch list on a public fork is readable before the advisory is.
    fix_language_hits = models.JSONField(default=list, blank=True)
    fix_launched_at = models.DateTimeField(null=True, blank=True)

    # Which branch actually carries the fix — the operator's answer, the way
    # affected_versions is the operator's answer about versions. Deliberately not
    # fix_branch above: that one is the cloud agent's output, a proposal nobody has
    # ruled on yet, and it gets overwritten by the next relaunch. This is the
    # operator saying "the fix for this lives here", which is the thing you need
    # when a CVE id has been assigned and somebody asks what ships it.
    #
    # Free text rather than a FK to anything, because the branch is frequently not
    # in a repo this install tracks (a private staging fork, an embargoed branch)
    # and a fix that lands on three release branches is written as a list.
    # ``cve_without_branch_q`` only ever asks whether it is empty.
    #
    # TextField, like affected_versions above: a realistic answer is
    # "master, branch-4.0, branch-3.5 (backport pending)", which ran past the 200
    # the column started with. That bound bought nothing and cost four copies of
    # the number — model, migration, view check, and a maxlength the widened column
    # would not have followed — plus a rejection htmx never showed the operator.
    fixed_in_branch = models.TextField(blank=True, default="")

    # Where the fix actually lives, from a tool that walked origin's branches and
    # matched the report's CVE id / finding id against branch names and commit
    # messages (see NOTES in the scan-output tree). Three columns that tool emits,
    # imported through the review sheet rather than recomputed here: the walk is a
    # fetch plus two git logs per branch and belongs on a box with the checkout,
    # not in the request that serves the dashboard.
    #
    # Writable through the sheet on purpose — the whole point of carrying them is
    # that a CSV with these columns (the "with fix branches" export a PMC reviews)
    # round-trips: import populates them, export sends them back out, and a column
    # the reviewer deletes on the way back is "no instruction", never "blank it"
    # (see sheet_sync._proposed_changes). Distinct from fixed_in_branch above,
    # which is the operator's own one-line answer; these are the machine's evidence
    # for it, kept separately so the operator's verdict and the scan's finding can
    # disagree and both be visible.
    fix_branch_primary = models.CharField(max_length=300, blank=True, default="")
    # Semicolon-separated, rollups annotated "(rollup)". TextField because a fix
    # that landed on every release line is a long list and a CharField bound
    # would just truncate it silently.
    fix_branch_all = models.TextField(blank=True, default="")
    #: Whether the finding's own fix commit (by git patch-id) has landed upstream.
    #: Survives Spark's squash-merge, where the merged SHA differs from the branch
    #: tip. Empty means "the scan never ran"; ``no-fix-branch`` is the scan's
    #: answer for a report it had no branch to check.
    FIX_MERGED_CHOICES = [
        ("", "Never checked"),
        ("merged:master+branch-4.x", "Merged into master and branch-4.x"),
        ("merged:branch-4.x", "Merged into branch-4.x only"),
        ("not-merged", "Not merged upstream"),
        ("no-fix-branch", "No fix branch found"),
    ]
    fix_merged_upstream = models.CharField(
        max_length=40, blank=True, default="", choices=FIX_MERGED_CHOICES
    )

    # "Has the fix landed upstream?" — the machine's answer, computed by
    # security.fix_landed (git ancestry + tag checks, with a cloud-agent
    # fallback for what git can't prove). Deliberately separate from
    # fix_merged_upstream above: that column round-trips through the review
    # sheet and is the PMC's/operator's ruling, these are the evidence —
    # the same split as fixed_in_branch vs branch_match_*. A machine verdict
    # here never overwrites the sheet's column.
    #: "merged" means an ancestor of the default branch; "released" means a
    #: release tag contains it. "indeterminate" covers everything git could
    #: not prove — including the degenerate case where fixed_in_branch *is* a
    #: mainline branch and there is no topic ref to test.
    FIX_LANDED_STATUS_CHOICES = [
        ("", "Never checked"),
        ("merged", "Merged upstream"),
        ("released", "In a release tag"),
        ("not-merged", "Not merged upstream"),
        ("no-fix-branch", "No fix branch to check"),
        ("indeterminate", "Git could not prove it either way"),
    ]
    fix_landed_status = models.CharField(
        max_length=20, blank=True, default="", choices=FIX_LANDED_STATUS_CHOICES
    )
    #: What the check actually saw: {"checked_ref", "branches", "tags",
    #: "pr_url", "pr_merged_at"}. The reason an unaccountable badge is a badge
    #: nobody trusts — same argument as branch_match_reason.
    fix_landed_detail = models.JSONField(default=dict, blank=True)
    fix_landed_checked_at = models.DateTimeField(null=True, blank=True)
    #: "git" (ancestry/tags — proof) or "agent" (a cloud agent read the log —
    #: a judgement call). Not collapsed into the detail JSON, for the
    #: recheck_method reason: the two answers are worth different amounts.
    FIX_LANDED_METHOD_CHOICES = [
        ("", "Never checked"),
        ("git", "Git ancestry and tag checks"),
        ("agent", "Cloud agent read the commit log"),
    ]
    fix_landed_method = models.CharField(
        max_length=20, blank=True, default="", choices=FIX_LANDED_METHOD_CHOICES
    )

    # The batch "did the last month of commits fix this?" recheck. Two things
    # write it, because it is one question: security.recheck puts a cloud agent
    # on a month of commit log, and security.branch_scan reverse-applies the
    # report's own proposed patch. The second is proof where the first is a
    # judgement call, so which one answered is worth keeping — see
    # recheck_method. "" is "never checked".
    #: Declared rather than left to three modules and two templates to agree
    #: about by hand, which is the house pattern next door (``STATUS_CHOICES``)
    #: and which this column had outgrown: ``branch_scan`` names three values,
    #: ``recheck._VERDICTS`` names two of them, and the templates carried all four
    #: as literals. A fifth added by either writer renders as the detail page's
    #: ``{% else %}`` badge — "still plausibly valid" beside a reason saying
    #: something else, the contradiction the ``unclear`` branch was just added to
    #: stop.
    RECHECK_STATUS_CHOICES = [
        ("", "Never checked"),
        ("still-valid", "Still valid"),
        ("likely-fixed", "Likely fixed already"),
        # git-only: the patch neither applies nor reverse-applies, so the code
        # moved and nothing cheap can say whether it moved because of this.
        ("unclear", "The code moved — unclear"),
    ]

    #: Which subsystem answered. See :attr:`recheck_method`.
    RECHECK_METHOD_CHOICES = [
        ("", "Never checked"),
        ("agent", "Cloud agent read the commit log"),
        ("git", "Reverse-applied the proposed patch"),
    ]

    recheck_status = models.CharField(
        max_length=20, blank=True, default="", choices=RECHECK_STATUS_CHOICES
    )
    recheck_reason = models.TextField(blank=True, default="")
    #: "" (never checked) / "agent" / "git". Not collapsed into recheck_reason,
    #: for the same reason introduced_method isn't collapsed into
    #: introduced_summary: the two answers are worth very different amounts and
    #: a column that hides which is a column nobody can act on.
    recheck_method = models.CharField(
        max_length=20, blank=True, default="", choices=RECHECK_METHOD_CHOICES
    )
    rechecked_at = models.DateTimeField(null=True, blank=True)

    # Which branch on origin looks like it carries the fix, from git alone
    # (security.branch_scan). Distinct from fix_branch above, which is what
    # frank's own cloud agent pushed, and from fixed_in_branch below, which is
    # the operator's answer: this is a *scan* of every branch origin has,
    # matching CVE ids and finding ids in branch names and commit messages.
    #
    # A confident match is copied into fixed_in_branch and branch_match_applied
    # records that we did it — that is the "tie the branches in automatically"
    # the sweep exists for. A softer one stays here alone, where the list page
    # offers it and the operator can ignore it. Either way the reason is stored,
    # because a bare branch name with a 0.85 next to it is not something anybody
    # can check, and an unheld heuristic link is worse than none.
    branch_match_branch = models.CharField(max_length=200, blank=True, default="")
    branch_match_confidence = models.FloatField(null=True, blank=True)
    branch_match_reason = models.CharField(max_length=500, blank=True, default="")
    branch_match_applied = models.BooleanField(default=False)
    branch_matched_at = models.DateTimeField(null=True, blank=True)

    # Build dependencies between findings of the same archive, parsed from the
    # scanner's own composition notes ("bug_86 depends on bug_83's conf —
    # cherry-picking one without the other does not compile"). Not duplication:
    # both are real findings, one just doesn't apply without the other, which
    # the fix agent needs to know before it bases a branch on thin air.
    depends_on = models.ManyToManyField(
        "self",
        symmetrical=False,
        blank=True,
        related_name="required_by",
    )

    # How far up the queue this report belongs, higher first. Read off a scanner
    # archive's own ranking at import (severity tier, triage-panel verdict, panel
    # confidence, CVSS overlay) — see security.scan_archive._priority. Zero for
    # everything that arrived without a ranking, which is every pasted and emailed
    # report, so it sorts below anything a scanner actually rated. The reason is
    # stored alongside because an unaccountable number is a number nobody trusts.
    priority = models.FloatField(default=0.0, db_index=True)
    priority_reason = models.CharField(max_length=200, blank=True, default="")

    # Which archive a source="zip" report came from. Two scans of the same repo
    # contain the same entry paths with different contents, so the path alone
    # doesn't identify a report: importing three real scanner archives produced
    # 23 pairs of identically-titled rows with no way to tell which scan each came
    # from. Provenance, not decoration — a finding is only actionable if you know
    # what was scanned.
    source_archive = models.CharField(max_length=255, blank=True, default="")

    # Which automated agent produced this report, or "" for one a person sent.
    # Orthogonal to ``source``, which is the *door* (paste, email, zip): another
    # agent's findings arrive through all three, and a human's backlog arrives as
    # a zip too. Named by the operator at import — no archive we've seen says who
    # wrote it, and guessing from a manifest's shape is wrong exactly when it
    # matters. Normalised by ``security.agent_source.clean_agent_name`` so
    # "Claude Code" and "claude-code" are one filter, not two. Indexed because
    # every bulk button and the list's source row filter on it.
    source_agent = models.CharField(max_length=100, blank=True, default="", db_index=True)

    # Email metadata (populated when source=email)
    email_message_id = models.CharField(max_length=500, blank=True, default="")
    email_received_at = models.DateTimeField(null=True, blank=True)
    #: How the report reached the inbox when a relay forwarded it: the ASF
    #: Security Team's "Dear PMC" template, or a GitHub Security Advisory
    #: notification. Blank when the reporter wrote directly or the parser could
    #: not tell. The sender of a relayed mail is the broker, never the reporter,
    #: which is what the next two fields are for.
    relay_kind = models.CharField(max_length=20, blank=True, default="", choices=RELAY_KIND_CHOICES)
    #: The name the relay's credit line gives, verbatim ("This vulnerability was
    #: discovered and reported by ..."). What the CVE record's credits should
    #: say; ``reporter_name`` is who the mail came from.
    reporter_credit = models.CharField(max_length=255, blank=True, default="")
    #: "human", "tool" or "service" for a credited name, from Magpie's kind
    #: hints. A tool is credited in CVE 5 as type "tool", not as a finder.
    credit_kind = models.CharField(max_length=10, blank=True, default="")
    #: ``[{"filename", "content_type", "size_bytes", "sha256"}]`` for every MIME
    #: attachment on an emailed report. Data about the attachment, never its
    #: bytes: nothing is extracted or executed. The click-gated sandbox runs
    #: text the operator pasted into it, and only that.
    attachments = models.JSONField(default=list, blank=True)

    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"SecurityReport: {self.title or self.raw_text[:60]}"


class SecuritySheetSnapshot(models.Model):
    """One report's writable state, frozen just before a sheet import overwrote it.

    The undo for the review-sheet round trip. An import is one transaction that
    can touch hundreds of rows, and a PMC's edits landing on top of an operator's
    later ruling is exactly the clobber the staleness guard exists to refuse —
    but ``--force`` / "let the sheet win" is a real, used path, and a misclick
    there used to be unrecoverable short of a backup restore. So: before every
    applied import, snapshot the writable fields of every report it changed, tag
    them with the import's id, and keep only the latest import's set. One undo
    restores that set; there is no redo and no second level back, which is enough
    for "I imported the wrong sheet" and honest about being a safety net rather
    than version control.

    Only the fields :mod:`franktheunicorn.security.sheet_sync` can write, so the
    snapshot is exactly what an undo can put back. A worker triage run or a
    dashboard verdict typed between the export and the import is not reverted —
    those touch fields the sheet never owns, and the snapshot does not store them.
    """

    #: Groups the rows from one import. A fresh uuid per import; the older set is
    #: deleted when a new import lands, so the table holds at most one import's
    #: worth of rows.
    import_id = models.CharField(max_length=36, db_index=True)
    report = models.ForeignKey(
        SecurityReport,
        on_delete=models.CASCADE,
        related_name="sheet_snapshots",
    )
    # The writable set, copied verbatim before the import's writes. Kept as real
    # columns rather than a JSON blob so a future "what did the last import change?"
    # view can query them without unpacking, and so a column added to
    # WRITABLE_COLUMNS is a column that has to be added here too — the migration
    # makes the omission loud, where a JSON blob would drop it silently.
    status = models.CharField(max_length=20, blank=True, default="")
    assessed_severity = models.CharField(max_length=20, blank=True, default="")
    matched_cve_id = models.CharField(max_length=50, blank=True, default="")
    external_notes = models.TextField(blank=True, default="")
    operator_notes = models.TextField(blank=True, default="")
    external_notes_at = models.DateTimeField(null=True, blank=True)
    fix_branch_primary = models.CharField(max_length=300, blank=True, default="")
    fix_branch_all = models.TextField(blank=True, default="")
    fix_merged_upstream = models.CharField(max_length=40, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            # One snapshot per report per import. The importer writes a snapshot
            # before each apply, and a sheet with two rows for one report (caught
            # later as "duplicate-row") would otherwise leave two snapshots and
            # an undo would restore the older one first for no reason.
            models.UniqueConstraint(
                fields=["import_id", "report"],
                name="unique_sheet_snapshot_per_import_report",
            ),
        ]

    def __str__(self) -> str:
        return f"SecuritySheetSnapshot(import={self.import_id[:8]}, report={self.report_id})"


class SecurityRecheckRun(models.Model):
    """One batch "did recent commits fix these?" agent run, scoped to a project.

    The launch is one POST; the run itself takes minutes on Cursor's infra, so
    the ids live here and a worker command (``poll_security_rechecks``) does the
    waiting and writes the per-report verdicts (``SecurityReport.recheck_*``)
    when the run finishes. One row per project per batch — the agent clones one
    repo, so a backlog spanning two projects is two runs.
    """

    STATUS_CHOICES = [
        ("launched", "Launched"),
        ("finished", "Finished"),
        ("error", "Error"),
    ]

    #: What the run was launched to answer. "recheck" is the original batch
    #: question (did the last month of commits fix these? writes
    #: ``SecurityReport.recheck_*``); "fix-landed" is the fallback for reports
    #: git could not prove landed or not (writes ``SecurityReport.fix_landed_*``
    #: with ``fix_landed_method="agent"``); "valid-check" is the per-report
    #: fan-out over the triaged-real backlog (one run per report, asking "is
    #: this issue fixed yet?", writing ``SecurityReport.recheck_*``). One model
    #: for all three because the lifecycle — one POST, poll, write per-report
    #: verdicts — is identical; the kind is in the uniqueness constraint so the
    #: three never block each other. For "valid-check" the chunk_index carries
    #: the report pk: the constraint then dedups a double-press per report.
    KIND_RECHECK = "recheck"
    KIND_FIX_LANDED = "fix-landed"
    KIND_VALID_CHECK = "valid-check"
    KIND_CHOICES = [
        (KIND_RECHECK, "Did recent commits fix these?"),
        (KIND_FIX_LANDED, "Did the known fix land upstream?"),
        (KIND_VALID_CHECK, "Is this valid report fixed yet?"),
    ]
    kind = models.CharField(max_length=20, choices=KIND_CHOICES, default=KIND_RECHECK)

    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name="security_recheck_runs",
    )
    agent_id = models.CharField(max_length=100, blank=True, default="")
    run_id = models.CharField(max_length=100, blank=True, default="")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="launched")
    #: How many reports the run was asked about.
    report_count = models.IntegerField(default=0)
    #: Which slice of the project's backlog this run covers. A backlog past
    #: ``recheck._MAX_REPORTS_PER_RUN`` is several runs, so it is this — not the
    #: project alone — that identifies a run within a batch, and it is what makes
    #: the uniqueness constraint below expressible.
    chunk_index = models.IntegerField(default=0)
    #: The security list's source scope the run was launched under ("all", "none",
    #: "any" or an agent name — see ``security.agent_source``). Recorded because a
    #: scoped press covers only part of a project: without it, a run over one
    #: agent's reports made every later press for that project read as "already
    #: running", and the reports outside that agent were in no agent's prompt.
    agent_scope = models.CharField(max_length=100, default="all")
    #: Where it landed: verdict counts on success, the failure reason otherwise.
    detail = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            # One live run per project, enforced rather than checked. The view
            # read in-flight state and then created rows, so two overlapping
            # presses of "did recent commits fix these?" both saw an empty
            # backlog of runs and both launched a full paid agent per project.
            # Same argument WorkerCommand's partial unique constraints make:
            # the constraint is the check, because a check-then-create is a race.
            # Keyed on the chunk too, because one press of a 120-report backlog
            # is legitimately three launched runs for the one project. Keyed on
            # kind as well: a live "did recent commits fix these" run must not
            # block a "did the known fix land" run for the same project — they
            # answer different questions about the same rows.
            models.UniqueConstraint(
                fields=["project", "kind", "chunk_index"],
                condition=models.Q(status="launched"),
                name="unique_launched_recheck_per_project_chunk",
            ),
        ]

    def __str__(self) -> str:
        return f"SecurityRecheckRun: {self.project} ({self.status})"


class CVEAPIToken(models.Model):
    """A pasted Bearer token for the ASF CVE process service, scoped to a PMC.

    The service (cveprocess.apache.org, PR apache/security-vulnogram#252)
    issues short-lived tokens — hours — from ``/users/token`` after a browser
    login: one ``allocate`` and one ``write`` token per PMC the operator
    belongs to. Hours-lived secrets are why this is a table and not a config
    key: a token you paste every few hours cannot live in a YAML file that
    needs an editor and a restart, and ``.env`` is no better.

    Hygiene rules the rest of the codebase keeps: the value is write-only
    (never rendered after submit, never logged), it is excluded from CSV
    export and sheet sync, and a 401 from the service deletes the row — the
    service gives no expiry metadata, so an auth failure is the only
    trustworthy "this token is dead" signal there is.
    """

    OP_CHOICES = [
        ("allocate", "Allocate CVE ids"),
        ("write", "Read and update CVE records"),
    ]

    #: Lower-case PMC name the token is scoped to ("spark"). Matches
    #: ``ProjectConfig.cve_process_pmc``.
    pmc = models.CharField(max_length=100)
    op = models.CharField(max_length=20, choices=OP_CHOICES)
    token = models.CharField(max_length=200)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["pmc", "op"], name="unique_cve_api_token_per_pmc_op"),
        ]
        ordering = ["pmc", "op"]

    def __str__(self) -> str:
        # Deliberately not the token: __str__ lands in admin lists and logs.
        return f"CVEAPIToken: {self.pmc} ({self.op})"


class SecurityVerification(models.Model):
    """One branch's answer to "is this reported vulnerability actually there?".

    Triage rules on the *report* — is it plausible, is it a known CVE, is it
    documented behaviour — from the text. This is the other question, and only
    the code can answer it: a coding agent is put in a checkout of the project
    with the report in hand and told to go and look.

    One row per branch, not one per report, because that is the shape of the
    answer. A deserialization hole in the RPC path may be real on ``master``,
    gone from ``branch-4.0`` where the code was rewritten, and still present in
    ``branch-3.5`` which the project is also shipping. "Is it real?" has no
    single answer for a repo with live release branches, and a verdict with no
    branch attached is not something a maintainer can act on.
    """

    VERDICT_CHOICES = [
        ("affected", "Affected"),
        ("not-affected", "Not affected"),
        ("unclear", "Unclear"),
        ("error", "Could not check"),
    ]

    report = models.ForeignKey(
        SecurityReport,
        on_delete=models.CASCADE,
        related_name="verifications",
    )
    #: Short branch name as git reports it: "master", "branch-3.5".
    branch = models.CharField(max_length=255)
    #: The commit actually examined. Without it a verdict has no shelf life —
    #: "not affected on master" means nothing a month later.
    commit = models.CharField(max_length=64, blank=True, default="")
    verdict = models.CharField(max_length=20, choices=VERDICT_CHOICES, default="unclear")
    #: The agent's own confidence, when it gave one. Kept separate from the
    #: verdict because "affected, 0.4" is a different thing to act on than
    #: "affected, 0.95" and collapsing them loses the distinction.
    confidence = models.FloatField(null=True, blank=True)
    #: The reasoning, as prose. This is what the operator actually reads.
    summary = models.TextField(blank=True, default="")
    #: File/line references the agent based its answer on, one per line. The
    #: difference between a verdict and a verdict somebody can check.
    evidence = models.TextField(blank=True, default="")
    #: Which release *line* this branch ships, and whether it's affected:
    #: ``[{"name": "3.5.x", "status": "affected", "reason": "..."}, ...]``.
    #: ``status`` is one of the :attr:`VERDICT_CHOICES` values minus ``error``.
    #: Normally one entry — a branch ships one line.
    #:
    #: Separate from ``verdict`` because a branch name is not something you can
    #: write in an advisory, and the translation is not mechanical: whether
    #: ``branch-3.5`` means 3.5.x or something else is in the build files, and only
    #: something standing in the checkout can read them. Line granularity on
    #: purpose — everything released on an affected line is assumed affected, which
    #: is not exactly true and is close enough to act on, and it costs the agent a
    #: glance at pom.xml rather than an archaeology dig through tags.
    #:
    #: A list of small dicts rather than its own table: this is the agent's report
    #: of what it found, not a normalised fact about releases, and it is only ever
    #: read back whole. Attacker-influenced (it derives from an agent reading a
    #: report a stranger wrote), so :func:`security.verifier.parse_version_impact`
    #: normalises and caps it before it lands here — nothing downstream should
    #: assume more than "a short list of dicts of short strings".
    version_impact = models.JSONField(default=list, blank=True)
    #: Which agent and model produced this, because the answer is only as good as
    #: its source and that changes between runs.
    agent = models.CharField(max_length=100, blank=True, default="")
    #: Position in the run's branch order, default branch first. Persisted because
    #: the *verifier* already resolves the real default from
    #: ``git symbolic-ref refs/remotes/origin/HEAD`` — "not a guess between master
    #: and main", per its own docstring — and a view that re-guesses
    #: ("main","master","trunk") sorts the default row last for any project on
    #: `develop`, `2.x` or `release`, which is precisely the complaint that
    #: replaced the old bare order_by("branch").
    branch_order = models.IntegerField(default=0)
    #: Raw output, kept when parsing found no structured verdict. The fallback
    #: that stops an unparseable run looking like a clean "unclear".
    raw_output = models.TextField(blank=True, default="")
    duration_seconds = models.FloatField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-created_at", "branch"]
        constraints = [
            # One verdict per report per branch: a re-run replaces rather than
            # accumulates, so the detail page shows the current answer instead of
            # a pile of them in unclear order.
            models.UniqueConstraint(
                fields=["report", "branch"],
                name="unique_verification_per_report_branch",
            ),
        ]

    def __str__(self) -> str:
        return f"SecurityVerification(report={self.report_id}, {self.branch}): {self.verdict}"


class SecurityTriageFeedback(models.Model):
    """Operator agree/disagree feedback on a single triage verdict.

    Mirrors the anti-pattern learning loop (see :class:`AntiPattern`), but
    for security triage: each feedback row is a snapshot of what the LLM
    said and whether the operator agreed, plus an optional comment. These
    rows are the raw material :func:`distill_triage_guidance` summarizes
    into a :class:`SecurityTriageGuidance` addendum.
    """

    report = models.ForeignKey(
        SecurityReport,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="feedback",
    )
    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name="triage_feedback",
        null=True,
        blank=True,
    )
    agreed = models.BooleanField()
    operator_comment = models.TextField(blank=True, default="")
    triage_summary_snapshot = models.TextField(blank=True, default="")
    assessed_severity_snapshot = models.CharField(max_length=32, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        verdict = "agreed" if self.agreed else "disagreed"
        return f"SecurityTriageFeedback: {verdict} on report {self.report_id}"


class SecurityTriageGuidance(models.Model):
    """Learned triage guidance distilled from operator feedback.

    One active row per project (plus an optional global row with
    ``project=None``), analogous to :class:`AntiPattern`. The
    ``guidance_text`` is injected into future triage system prompts via
    ``security.learning.resolve_triage_guidance``.
    """

    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name="triage_guidance",
        null=True,
        blank=True,
    )
    guidance_text = models.TextField(blank=True, default="")
    source_feedback_count = models.IntegerField(default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at"]

    def __str__(self) -> str:
        return f"SecurityTriageGuidance(project={self.project_id}): {self.guidance_text[:60]}"


class SecurityReviewGuidance(models.Model):
    """Review guidance distilled from the commits that introduced past CVEs.

    One active row per project (plus an optional global row with
    ``project=None``), the review-guidance sibling of
    :class:`SecurityTriageGuidance`. Where triage guidance is distilled from
    operator agree/disagree feedback, review guidance is distilled from the
    diffs of commits that introduced real CVEs — "what should a code reviewer
    have looked for to catch this class of issue at review time?" The
    ``guidance_text`` is injected into the introduced-CVE scan prompt via
    ``security.review_guidance.resolve_review_guidance`` so the scan that
    looks for new CVEs is guided by what past CVE-introducing commits looked
    like.
    """

    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name="review_guidance",
        null=True,
        blank=True,
    )
    guidance_text = models.TextField(blank=True, default="")
    source_report_count = models.IntegerField(default=0)
    source_commit_count = models.IntegerField(default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at"]

    def __str__(self) -> str:
        return f"SecurityReviewGuidance(project={self.project_id}): {self.guidance_text[:60]}"


class EmailScanRecord(models.Model):
    """Audit record of a single email the security inbox poller examined.

    Exists purely for transparency: it lets the operator see *exactly* which
    of their emails the system read and why it did or didn't turn one into a
    SecurityReport. The inbox poller is read-only (it never marks messages
    seen and never sends anything), and one of these rows is written for
    every message it opens.
    """

    ACTION_CHOICES = [
        ("ingested", "Ingested as security report"),
        ("skipped_not_security", "Skipped — did not match security filter"),
        ("skipped_duplicate", "Skipped — already ingested"),
    ]

    scanned_at = models.DateTimeField(default=timezone.now)
    folder = models.CharField(max_length=255, blank=True, default="")
    # IMAP Message-ID header — used to dedup across polls without mutating
    # the mailbox (we never set the \Seen flag).
    message_id = models.CharField(max_length=500, blank=True, default="")
    subject = models.CharField(max_length=500, blank=True, default="")
    from_name = models.CharField(max_length=255, blank=True, default="")
    from_email = models.CharField(max_length=255, blank=True, default="")
    is_forwarded = models.BooleanField(default=False)
    # Which security keywords matched, so the filter decision is inspectable.
    matched_keywords = models.JSONField(default=list, blank=True)
    classified_security = models.BooleanField(default=False)
    action = models.CharField(max_length=32, choices=ACTION_CHOICES, default="skipped_not_security")
    security_report = models.ForeignKey(
        SecurityReport,
        on_delete=models.SET_NULL,
        related_name="scan_records",
        null=True,
        blank=True,
    )

    class Meta:
        ordering = ["-scanned_at"]
        indexes = [models.Index(fields=["-scanned_at"])]

    def __str__(self) -> str:
        return f"EmailScanRecord({self.action}): {self.subject[:60]}"


class BranchCISeries(models.Model):
    """One CI series on one of a project's own branches (review/branch_ci.py).

    A series is one workflow, on one branch, for one event: Spark's push
    ``Build`` on master is one, its nightly "Build (branch-3.5, ...)" on master
    another. Runs of a series are comparable — the same jobs against the next
    commit — which is what makes "it was green, now it is red" mean something.
    ``target_branch`` is the branch the runs actually test: the run's own
    branch for a push, but a scheduled build on master that names a release
    line in its workflow name tests that release line, and its suspects are
    that branch's commits.
    """

    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="branch_ci_series")
    branch = models.CharField(max_length=255)
    target_branch = models.CharField(max_length=255, blank=True, default="")
    workflow_id = models.BigIntegerField()
    workflow_name = models.CharField(max_length=255, blank=True, default="")
    workflow_path = models.CharField(max_length=255, blank=True, default="")
    event = models.CharField(max_length=40)

    # The newest completed run that gave a verdict (green or red).
    last_run_id = models.BigIntegerField(null=True, blank=True)
    last_run_url = models.CharField(max_length=500, blank=True, default="")
    last_head_sha = models.CharField(max_length=64, blank=True, default="")
    last_conclusion = models.CharField(max_length=30, blank=True, default="")
    last_run_at = models.DateTimeField(null=True, blank=True)
    # The newest green run, which is where a breakage's suspect range starts.
    last_green_run_id = models.BigIntegerField(null=True, blank=True)
    last_green_sha = models.CharField(max_length=64, blank=True, default="")
    last_green_at = models.DateTimeField(null=True, blank=True)

    checked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    objects: models.Manager[BranchCISeries] = models.Manager()

    class Meta:
        ordering = ["project", "branch", "workflow_name"]
        constraints = [
            models.UniqueConstraint(
                fields=["project", "branch", "workflow_id", "event"],
                name="unique_branch_ci_series",
            )
        ]

    def __str__(self) -> str:
        return f"{self.workflow_name or self.workflow_path} on {self.branch} ({self.event})"

    @property
    def tested_branch(self) -> str:
        return self.target_branch or self.branch

    @property
    def is_red(self) -> bool:
        return bool(self.last_conclusion) and self.last_conclusion != "success"


class BranchCIIncident(models.Model):
    """One breakage of a :class:`BranchCISeries`: from its first red run to green again.

    Opened when a series' newest verdict is red and none is open; closed by the
    series' next green run. ``suspects`` are the commits that landed on the
    tested branch between the last green run and the first red one, each
    ``{"sha", "title", "author", "url", "committed_at", "files", "score",
    "why"}`` — ``score``/``why`` are the file-overlap layer's reading of the
    logs. ``root_causes`` is the dig: ``{"jobs", "category", "cause",
    "culprit", "confidence", "summary", "next_step", "evidence", "source",
    "url"}`` with ``category`` from ``CI_FAILURE_CATEGORIES`` and ``cause``
    from ``BRANCH_CI_CAUSES``.

    ``operator_verdict`` is the operator's, never the machine's: "it's a
    flake" / "it's real" count for or against the jobs in ``CICheckHistory``,
    the same ledger the CI Failures queue learns from.
    """

    STATUS_CHOICES = [("open", "Open"), ("resolved", "Back to green")]
    DIG_STATUS_CHOICES = [
        ("pending", "Not dug into yet"),
        ("dug", "Dug into"),
        ("failed", "Dig failed"),
    ]
    VERDICT_CHOICES = [
        ("", "No verdict"),
        ("flake", "It's a flake"),
        ("real", "It's a real breakage"),
        ("wrong-culprit", "Wrong culprit"),
    ]

    #: Dig attempts after which the sweep stops retrying a failing one.
    MAX_DIG_ATTEMPTS = 3

    series = models.ForeignKey(BranchCISeries, on_delete=models.CASCADE, related_name="incidents")
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="branch_ci_incidents"
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="open", db_index=True)

    first_bad_run_id = models.BigIntegerField()
    first_bad_run_url = models.CharField(max_length=500, blank=True, default="")
    first_bad_sha = models.CharField(max_length=64, blank=True, default="")
    first_bad_at = models.DateTimeField(null=True, blank=True)
    latest_bad_run_id = models.BigIntegerField(null=True, blank=True)
    latest_bad_run_url = models.CharField(max_length=500, blank=True, default="")
    latest_bad_sha = models.CharField(max_length=64, blank=True, default="")
    latest_bad_at = models.DateTimeField(null=True, blank=True)
    # Red runs of the series seen since it opened (min_failed_runs counts these).
    red_runs = models.IntegerField(default=1)
    last_good_run_id = models.BigIntegerField(null=True, blank=True)
    last_good_sha = models.CharField(max_length=64, blank=True, default="")
    last_good_at = models.DateTimeField(null=True, blank=True)

    failing_jobs = models.JSONField(default=list, blank=True)
    # Suites / test cases the failed jobs' logs name. The CI Failures queue
    # matches a PR's red run against these as well as the job names, because a
    # nightly's jobs are not named like a PR build's.
    failed_tests = models.JSONField(default=list, blank=True)
    suspects = models.JSONField(default=list, blank=True)
    # Why the suspect list is what it is: none landed, the range was cut, no
    # green run to start from.
    suspects_note = models.CharField(max_length=300, blank=True, default="")
    root_causes = models.JSONField(default=list, blank=True)
    # One of BRANCH_CI_CAUSES, or "mixed", for the row's chip.
    cause = models.CharField(max_length=20, blank=True, default="")
    culprit_sha = models.CharField(max_length=64, blank=True, default="")
    summary = models.TextField(blank=True, default="")
    dig_status = models.CharField(max_length=20, choices=DIG_STATUS_CHOICES, default="pending")
    dig_error = models.CharField(max_length=500, blank=True, default="")
    dig_attempts = models.IntegerField(default=0)
    backend_used = models.CharField(max_length=100, blank=True, default="")
    dug_at = models.DateTimeField(null=True, blank=True)

    # Whether the breakage alert was raised (an Alert row exists for it).
    alerted = models.BooleanField(default=False)

    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_run_id = models.BigIntegerField(null=True, blank=True)
    resolved_run_url = models.CharField(max_length=500, blank=True, default="")
    resolved_sha = models.CharField(max_length=64, blank=True, default="")

    operator_verdict = models.CharField(
        max_length=20, choices=VERDICT_CHOICES, blank=True, default=""
    )
    operator_note = models.TextField(blank=True, default="")

    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    objects: models.Manager[BranchCIIncident] = models.Manager()

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["project", "status"])]

    def __str__(self) -> str:
        return f"Branch CI incident: {self.series} [{self.status}]"

    @property
    def gave_up(self) -> bool:
        return self.dig_status != "dug" and self.dig_attempts >= self.MAX_DIG_ATTEMPTS


class BranchCIBisect(models.Model):
    """One bisect of a :class:`BranchCIIncident`: which commit in its range broke it.

    ``review/branch_bisect.py``. The commits between the last green run and
    the first red one are checked out one at a time and only the part that
    failed is re-run on them, in the test runner's container. ``targets`` is
    one entry per narrowed command: ``{"key", "label", "kind", "command",
    "jobs", "needs_build", "fail_pattern", "why", "verdict", "culprit",
    "parent", "candidates", "steps", "note"}``, with each step ``{"sha",
    "outcome", "why", "exit_code", "seconds", "tail"}`` and ``outcome`` one
    of pass / fail / skip. It is rewritten after every step, so a running
    bisect shows how far it got.

    ``verdict`` is the best answer any target reached. "confirmed" means
    this container saw the culprit fail and its parent pass. It is the one
    verdict that changes the incident: it replaces the dig's guess at the
    culprit.
    """

    STATUS_CHOICES = [
        ("running", "Running"),
        ("done", "Done"),
        ("skipped", "Not run"),
        ("failed", "Failed"),
    ]
    VERDICT_CHOICES = [
        ("", "No answer"),
        ("confirmed", "Culprit confirmed"),
        ("narrowed", "Narrowed down"),
        ("not-reproduced", "Did not reproduce"),
        ("predates-range", "Fails before the range too"),
        ("inconclusive", "Inconclusive"),
    ]
    TRIGGER_CHOICES = [("auto", "After the dig"), ("operator", "Operator")]

    incident = models.ForeignKey(BranchCIIncident, on_delete=models.CASCADE, related_name="bisects")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="running")
    verdict = models.CharField(max_length=20, choices=VERDICT_CHOICES, blank=True, default="")
    trigger = models.CharField(max_length=20, choices=TRIGGER_CHOICES, default="auto")

    good_sha = models.CharField(max_length=64, blank=True, default="")
    bad_sha = models.CharField(max_length=64, blank=True, default="")
    range_size = models.IntegerField(default=0)

    culprit_sha = models.CharField(max_length=64, blank=True, default="")
    culprit_title = models.CharField(max_length=300, blank=True, default="")
    culprit_author = models.CharField(max_length=200, blank=True, default="")

    targets = models.JSONField(default=list, blank=True)
    runs_used = models.IntegerField(default=0)
    max_runs = models.IntegerField(default=0)
    note = models.CharField(max_length=1000, blank=True, default="")

    started_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    objects: models.Manager[BranchCIBisect] = models.Manager()

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"Bisect of incident #{self.incident_id} [{self.status} {self.verdict}]".strip()


class Alert(models.Model):
    """An alert-mode notification raised by the worker.

    Five kinds today: someone else's PR overlaps work the operator has in
    flight ("working-overlap"), a security report is sitting in the queue
    or in triage ("security-report"), CI broke ("branch-ci-failure") or
    recovered ("branch-ci-recovered") on one of a project's own branches,
    and a bisect of that breakage found an answer ("branch-ci-bisected").
    Rows double as the dedup ledger — ``dedup_key`` is unique, so each
    PR/report/incident alerts at most once per kind — and as the audit log
    of what frank emailed (or would have emailed, when no recipient is
    configured).
    """

    ALERT_TYPE_CHOICES = [
        ("working-overlap", "Working Overlap"),
        ("security-report", "Security Report"),
        ("branch-ci-failure", "Branch CI Broken"),
        ("branch-ci-recovered", "Branch CI Green Again"),
        ("branch-ci-bisected", "Branch CI Bisected"),
    ]

    alert_type = models.CharField(max_length=30, choices=ALERT_TYPE_CHOICES)
    # One row per alerted entity, e.g. "working-overlap:pr:42" or
    # "security-report:report:7". A plain unique column (rather than
    # partial unique constraints over the nullable FKs) keeps SQLite happy.
    dedup_key = models.CharField(max_length=100, unique=True)

    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="alerts", null=True, blank=True
    )
    pull_request = models.ForeignKey(
        PullRequest, on_delete=models.CASCADE, related_name="alerts", null=True, blank=True
    )
    security_report = models.ForeignKey(
        SecurityReport, on_delete=models.CASCADE, related_name="alerts", null=True, blank=True
    )
    branch_ci_incident = models.ForeignKey(
        BranchCIIncident, on_delete=models.CASCADE, related_name="alerts", null=True, blank=True
    )
    # Where to look, when it is not a PR's page (a workflow run, for branch CI).
    url = models.CharField(max_length=500, blank=True, default="")

    title = models.CharField(max_length=500)
    # Human-readable reason strings, e.g. which files overlap which of the
    # operator's open PRs, or which working_paths pattern matched.
    reasons = models.JSONField(default=list, blank=True)

    email_sent = models.BooleanField(default=False)
    emailed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    # Explicit manager declaration so django-stubs can resolve
    # ``Alert.objects`` (same workaround as WorkerCommand below).
    objects: models.Manager[Alert] = models.Manager()

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["email_sent", "created_at"]),
        ]

    def __str__(self) -> str:
        return f"Alert[{self.alert_type}]: {self.title}"


class WorkerCommand(models.Model):
    """A queued action requested from the dashboard for the worker to run.

    Lets the web container hand off Docker / long-running operations
    (differential test runs, security sandbox, force-run agents) to the
    worker container instead of spawning subprocesses or threads from
    inside the request path. The web view inserts a row with
    ``status="pending"``; the worker picks it up on its next cycle.
    """

    COMMAND_CHOICES = [
        ("run_dual_tests", "Run differential tests"),
        ("run_security_sandbox", "Run security report sandbox"),
        ("poll_security_rechecks", "Wait on batch security rechecks"),
        ("run_security_triage", "Run LLM triage on security report"),
        ("run_agents", "Force-run review agents"),
        ("check_fix_landed", "Check whether one report's fix landed upstream"),
        ("check_fixes_landed", "Sweep: check whether known fixes landed upstream"),
        ("scan_zombie_prs", "Sweep: closed-unmerged PRs whose JIRA is still open"),
        ("assess_zombie_pr", "Re-run the zombie assessment on one PR"),
        ("match_cves_to_reports", "Tentatively match pasted CVE ids to security reports"),
        ("classify_pr_ci", "Classify a PR's CI failure and draft the fix for its author"),
        ("diagnose_fork_setup", "Read a PR's fork and say why its CI never ran"),
        ("scan_fork_setup", "Sweep: find PRs whose CI never ran because of fork setup"),
        ("scan_branch_ci", "Sweep: CI on the projects' own branches; dig into breakages"),
        ("dig_branch_ci", "Dig into one branch-CI breakage again"),
        ("bisect_branch_ci", "Bisect one branch-CI breakage on the failed part"),
        (
            "retract_stale_comments",
            "Sweep: delete posted CI-failure / fork-setup comments that no longer apply",
        ),
    ]

    STATUS_CHOICES = [
        ("pending", "Pending"),
        ("running", "Running"),
        ("completed", "Completed"),
        ("failed", "Failed"),
    ]

    command = models.CharField(max_length=50, choices=COMMAND_CHOICES)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="pending")

    # Either a PR or a SecurityReport target. At least one must be set.
    pull_request = models.ForeignKey(
        PullRequest,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="worker_commands",
    )
    security_report = models.ForeignKey(
        SecurityReport,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="worker_commands",
    )

    # Higher runs first, then oldest-first within a priority. Zero is bulk work
    # nobody is watching; the dashboard's buttons queue above it.
    #
    # This exists because the queue was strictly FIFO, and one bulk import with
    # --triage puts a thousand run_security_triage rows in front of the operator.
    # Each is an NVD lookup plus two LLM calls, so "Force Run Agents" — a click,
    # with someone sitting there waiting for it — landed hours later while the
    # dashboard cheerfully said "in a few minutes".
    priority = models.SmallIntegerField(default=0)

    # Optional command-specific arguments (e.g. force flags).
    kwargs = models.JSONField(default=dict)
    log = models.TextField(blank=True, default="")
    error = models.TextField(blank=True, default="")

    created_at = models.DateTimeField(default=timezone.now)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    # Explicit manager declaration so django-stubs can resolve
    # ``WorkerCommand.objects`` in type-checking. Without this declaration
    # the plugin sometimes fails to attach the default manager to newly
    # introduced models.
    objects: models.Manager[WorkerCommand] = models.Manager()

    class Meta:
        ordering = ["-priority", "created_at"]
        indexes = [
            models.Index(fields=["status", "created_at"]),
            # The claim query's exact shape: pending rows, best first.
            models.Index(fields=["status", "-priority", "created_at"]),
        ]
        constraints = [
            # At most one queued/running command of a kind per security report.
            # Two doors queue triage (auto on ingest, the operator's button),
            # and each run costs an NVD lookup plus two LLM calls, so a
            # check-then-create race is worth a real constraint rather than
            # hoping the two requests don't interleave. NULL security_report
            # (the PR-targeted commands) never conflicts.
            models.UniqueConstraint(
                fields=["command", "security_report"],
                condition=models.Q(status__in=["pending", "running"]),
                name="unique_inflight_command_per_report",
            ),
            # The same rule for the PR-targeted commands, which had none: SQL
            # treats NULLs as distinct, so the constraint above covered exactly
            # the rows whose security_report is set. "Force Run Agents" is a
            # 30-120s pipeline behind an htmx button that says "reload in a few
            # minutes", so an operator who reloads and clicks again queued a
            # second full run — five impatient clicks, five sequential runs, and
            # the button looking broken the whole time.
            models.UniqueConstraint(
                fields=["command", "pull_request"],
                condition=models.Q(status__in=["pending", "running"]),
                name="unique_inflight_command_per_pr",
            ),
        ]

    def __str__(self) -> str:
        if self.pull_request is not None:
            target = f"PR#{self.pull_request.pk}"
        elif self.security_report is not None:
            target = f"Report#{self.security_report.pk}"
        else:
            target = "<no target>"
        return f"{self.command} on {target} [{self.status}]"


class ZombieAssessment(models.Model):
    """What the agent made of one zombie: a closed-unmerged PR for an open JIRA.

    One row per PR, created by the zombie scan the moment a PR qualifies —
    closed without merging, names a JIRA ticket, and that ticket is not
    closed. Created *before* the model is asked anything, so the Zombie Queue
    lists what was found even when no LLM backend is configured or the budget
    for this run is spent; ``verdict="unassessed"`` is that state, and the next
    run picks those up newest-first.

    Two questions, answered separately on purpose: a JIRA can still be worth
    doing while the PR that tried was the wrong approach, and a sound fix can
    be for a ticket the project has since decided against. ``needed_changes``
    is the "little TLC" list — what would have to change to land this today.

    ``disposition`` is the operator's, never the machine's: dismissing hides a
    row from the queue without deleting the evidence, so a re-scan does not
    resurrect it (the scan skips any PR that already has a row).
    """

    VERDICT_CHOICES = [
        ("unassessed", "Not yet assessed"),
        ("revive", "Revive as-is"),
        ("revive-with-changes", "Revive with changes"),
        ("rethink", "JIRA valid, fix needs a new approach"),
        ("drop", "Not worth reviving"),
        ("unclear", "Unclear"),
    ]

    DISPOSITION_CHOICES = [
        ("pending", "Pending"),
        ("dismissed", "Dismissed"),
    ]

    #: Attempts after which the backlog pass stops retrying an unparseable one.
    MAX_ATTEMPTS = 3

    pull_request = models.OneToOneField(
        PullRequest, on_delete=models.CASCADE, related_name="zombie_assessment"
    )
    jira_ticket_id = models.CharField(max_length=50)
    jira_status = models.CharField(max_length=100, blank=True, default="")
    jira_summary = models.CharField(max_length=1000, blank=True, default="")
    # Stored rather than re-derived from the project config, so the list page
    # can link a ticket without loading YAML per row.
    jira_url = models.URLField(max_length=1000, blank=True, default="")
    pr_closed_at = models.DateTimeField(null=True, blank=True)
    # The last few conversation comments, formatted — usually the reason the PR
    # was closed (a stale bot, "superseded by #N", a reviewer's objection).
    closing_context = models.TextField(blank=True, default="")

    verdict = models.CharField(max_length=30, choices=VERDICT_CHOICES, default="unassessed")
    jira_makes_sense = models.BooleanField(null=True, blank=True)
    jira_reasoning = models.TextField(blank=True, default="")
    fix_makes_sense = models.BooleanField(null=True, blank=True)
    fix_reasoning = models.TextField(blank=True, default="")
    needed_changes = models.JSONField(default=list, blank=True)
    summary = models.TextField(blank=True, default="")
    confidence = models.FloatField(null=True, blank=True)
    backend_used = models.CharField(max_length=100, blank=True, default="")
    attempts = models.IntegerField(default=0)
    last_error = models.CharField(max_length=500, blank=True, default="")
    assessed_at = models.DateTimeField(null=True, blank=True)

    disposition = models.CharField(
        max_length=20, choices=DISPOSITION_CHOICES, default="pending", db_index=True
    )

    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    objects: models.Manager[ZombieAssessment] = models.Manager()

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"Zombie {self.jira_ticket_id} / {self.pull_request} [{self.verdict}]"

    @property
    def is_assessed(self) -> bool:
        return self.verdict != "unassessed"

    @property
    def gave_up(self) -> bool:
        """Whether the backlog pass has stopped retrying this one."""
        return not self.is_assessed and self.attempts >= self.MAX_ATTEMPTS


class ZombieScanState(models.Model):
    """Where the zombie scan got to in one project's closed-PR history.

    The scan works backwards — newest closed PR first — through a list that on
    Spark is tens of thousands long, so one run cannot do it and the next run
    has to pick up where this one stopped. GitHub lists closed PRs by creation
    date descending, and PR numbers increase with creation, so the lowest
    number examined so far is a strict frontier: everything above it has been
    looked at. ``next_page`` is a hint for where that frontier now sits; the
    list shifts as PRs close, so a page may carry a few already-examined numbers
    at its top, and the frontier is what makes skipping them safe.
    """

    project = models.OneToOneField(Project, on_delete=models.CASCADE, related_name="zombie_scan")
    lowest_number_seen = models.IntegerField(null=True, blank=True)
    next_page = models.IntegerField(default=1)
    # Reached the end of the closed-PR list. A later run starts over from page 1
    # with the frontier intact, so it only examines PRs closed since.
    exhausted = models.BooleanField(default=False)
    # PR numbers whose JIRA fetch failed, to re-examine next run. The frontier
    # has already moved past them, so without this a JIRA outage mid-walk
    # dropped every zombie in that stretch for good.
    jira_retry = models.JSONField(default=list, blank=True)
    prs_examined = models.IntegerField(default=0)
    candidates_found = models.IntegerField(default=0)
    last_run_at = models.DateTimeField(null=True, blank=True)
    last_summary = models.TextField(blank=True, default="")

    objects: models.Manager[ZombieScanState] = models.Manager()

    def __str__(self) -> str:
        return f"ZombieScanState[{self.project}] frontier=#{self.lowest_number_seen}"


class IntroducedScanRun(models.Model):
    """One run of the scheduled introduced-CVE scan for one project.

    The scan walks a project's recent changes (last ``lookback_days`` on daily,
    diff from the last final release tag on weekly/monthly) and asks a coding
    agent whether any introduce a new CVE, given the project's previously
    accepted and rejected CVE reports as context. Findings land as
    :class:`SecurityReport` rows with ``source="introduced-scan"``.

    One row per run, for scheduling and audit: the scheduler decides a project
    is due by comparing ``now`` to the most recent row's ``started_at`` against
    the configured cadence. A row is created at the *start* of a run (with
    ``finished_at`` null) so a crash leaves a visible "started, never finished"
    row rather than looking like the run never happened — the same honesty rule
    as the zombie queue's ``ZombieAssessment``.
    """

    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name="introduced_scan_runs"
    )
    started_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(null=True, blank=True)
    #: daily / weekly / monthly — the cadence this run was fired under, so a
    #: later config change doesn't make the history unreadable.
    cadence = models.CharField(max_length=10, default="daily")
    #: The commit range examined: "last 2 days" or "v3.5.0..master".
    commit_range = models.CharField(max_length=200, blank=True, default="")
    #: How many findings the run filed (each a SecurityReport). 0 is a clean run,
    #: not a non-run — the run started and finished and found nothing.
    finding_count = models.IntegerField(default=0)
    #: How many non-security bugs the run filed (each an IntroducedBug).
    bug_count = models.IntegerField(default=0)
    #: How many of those were queued for exploit verification.
    verified_count = models.IntegerField(default=0)
    log = models.TextField(blank=True, default="")
    #: Why the run did not happen, if it didn't. Empty is the good case.
    error = models.TextField(blank=True, default="")

    objects: models.Manager[IntroducedScanRun] = models.Manager()

    def __str__(self) -> str:
        return (
            f"IntroducedScanRun[{self.project}] {self.cadence} "
            f"{self.started_at:%Y-%m-%d %H:%M} findings={self.finding_count}"
        )


class VariantScanRun(models.Model):
    """One run of the variant-analysis scan for one project (scheduling + audit).

    Same shape as :class:`IntroducedScanRun`: the scheduler decides a project is
    due by comparing ``now`` to the most recent row's ``started_at`` against the
    configured cadence. A row is created at the *start* so a crash leaves a
    visible "started, never finished" row, and on declines that depend on data
    (no candidates, no reviewer) so the cadence clock starts even then.
    """

    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="variant_scan_runs")
    started_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(null=True, blank=True)
    #: daily / weekly / monthly — the cadence this run was fired under.
    cadence = models.CharField(max_length=10, default="weekly")
    #: How many past CVEs the run examined.
    cves_examined = models.IntegerField(default=0)
    #: How many variant findings the run filed (each a SecurityReport).
    finding_count = models.IntegerField(default=0)
    #: How many of those were queued for verification (the second-pass gauntlet).
    verified_count = models.IntegerField(default=0)
    log = models.TextField(blank=True, default="")
    #: Why the run did not happen, if it didn't. Empty is the good case.
    error = models.TextField(blank=True, default="")

    objects: models.Manager[VariantScanRun] = models.Manager()

    def __str__(self) -> str:
        return (
            f"VariantScanRun[{self.project}] {self.cadence} "
            f"{self.started_at:%Y-%m-%d %H:%M} cves={self.cves_examined} "
            f"findings={self.finding_count}"
        )


class IntroducedBug(models.Model):
    """A non-security bug found by the introduced-CVE scan, with a proposed patch.

    The scan's agent reviews the diff for newly introduced vulnerabilities AND
    non-security bugs — correctness, logic, performance, API misuse, resource
    leaks. Security findings land as :class:`SecurityReport` rows (the existing
    path); non-security bugs land here, in a separate "Bug Review" queue, so
    the operator can triage them without them drowning the security backlog.

    Each bug carries a ``proposed_patch`` the agent drafted alongside the
    finding — the operator reviews the patch and decides whether to apply it,
    the way they decide whether a security report is a real CVE. The status
    cycle mirrors ``SecurityReport``: ``new`` → ``fixed`` / ``dismissed``, with
    ``reviewed`` for "looked at, not acting on it right now".
    """

    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="introduced_bugs")
    #: The scan run that filed this bug. Nullable for rows created outside a
    #: scan (a manual import, a future CLI path).
    scan_run = models.ForeignKey(
        IntroducedScanRun,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="bugs",
    )
    #: The commit that introduced the bug (the scan range's HEAD or the
    #: specific hunk the agent cited).
    commit = models.CharField(max_length=40, blank=True, default="")
    file_path = models.CharField(max_length=500, blank=True, default="")
    line_start = models.IntegerField(null=True, blank=True)
    line_end = models.IntegerField(null=True, blank=True)
    #: correctness / performance / api-misuse / logic / resource-leak / other
    category = models.CharField(max_length=30, default="other")
    #: major / important / minor
    severity = models.CharField(max_length=20, default="minor")
    title = models.CharField(max_length=500)
    description = models.TextField(blank=True, default="")
    #: The draft fix the agent proposed — a code block or unified diff.
    proposed_patch = models.TextField(blank=True, default="")
    #: new / reviewed / fixed / dismissed
    status = models.CharField(max_length=20, default="new")
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    objects: models.Manager[IntroducedBug] = models.Manager()

    # Status values the operator can set.
    STATUS_NEW = "new"
    STATUS_REVIEWED = "reviewed"
    STATUS_FIXED = "fixed"
    STATUS_DISMISSED = "dismissed"
    STATUS_CHOICES = (
        (STATUS_NEW, "New"),
        (STATUS_REVIEWED, "Reviewed"),
        (STATUS_FIXED, "Fixed"),
        (STATUS_DISMISSED, "Dismissed"),
    )

    #: The cross-cutting filter for the "Bug Review" queue tab: bugs the
    #: operator hasn't triaged yet. The key is the status value, so the tab's
    #: ``?status=`` URL reads as ``?status=bug-review``.
    BUG_REVIEW_FILTER = "bug-review"

    @classmethod
    def list_filters(cls) -> set[str]:
        """Every legal value of the bug list page's ``?status=`` parameter."""
        return {key for key, _ in cls.STATUS_CHOICES} | {cls.BUG_REVIEW_FILTER}

    @staticmethod
    def bug_review_q() -> Q:
        """The worklist: bugs still awaiting the operator's first look."""
        return Q(status="new")

    def __str__(self) -> str:
        return f"IntroducedBug[{self.project}] {self.title[:60]} ({self.status})"


class HardeningIdea(models.Model):
    """An ordinary hardening / improvement idea mined from a CVE report.

    The security backlog is full of reports that are wrong-as-CVE but right-as-
    cleanup: a missing validation, a tighter check, a clearer error path. The
    "Mine hardening ideas" button walks CVE-carrying reports, asks an agent for
    those non-security ideas (and whether each still exists in the tree), and
    files them here so the operator can churn through filing and fixing without
    them drowning the security queue.

    Status cycle mirrors :class:`IntroducedBug`: ``new`` → ``confirmed`` /
    ``dismissed`` / ``filed`` / ``fixed``. ``still_exists`` is the agent's answer
    at mine (or re-confirm) time — ``new`` ideas with ``still_exists=no`` are
    skipped at create time so the worklist stays actionable.
    """

    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="hardening_ideas")
    source_report = models.ForeignKey(
        SecurityReport,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="hardening_ideas",
    )
    #: Dedup key so a re-mine of the same report (or a twin report) does not
    #: re-issue. Hash of project + normalised title + file_path.
    fingerprint = models.CharField(max_length=64, db_index=True)
    title = models.CharField(max_length=500)
    description = models.TextField(blank=True, default="")
    #: hardening / validation / correctness / api / docs / other
    category = models.CharField(max_length=30, default="hardening")
    #: major / important / minor
    severity = models.CharField(max_length=20, default="minor")
    file_path = models.CharField(max_length=500, blank=True, default="")
    #: Innocuous ticket draft (no CVE / vuln / exploit language) for filing
    #: through the normal contributor path.
    draft_ticket_title = models.CharField(max_length=200, blank=True, default="")
    draft_ticket_body = models.TextField(blank=True, default="")
    #: yes / no / unclear — agent's confirmation that the problem still exists.
    STILL_EXISTS_CHOICES = [
        ("", "Not checked"),
        ("yes", "Still present"),
        ("no", "Gone"),
        ("unclear", "Unclear"),
    ]
    still_exists = models.CharField(
        max_length=10, blank=True, default="", choices=STILL_EXISTS_CHOICES
    )
    still_exists_evidence = models.TextField(blank=True, default="")
    still_exists_checked_at = models.DateTimeField(null=True, blank=True)
    #: new / confirmed / dismissed / filed / fixed
    STATUS_NEW = "new"
    STATUS_CONFIRMED = "confirmed"
    STATUS_DISMISSED = "dismissed"
    STATUS_FILED = "filed"
    STATUS_FIXED = "fixed"
    STATUS_CHOICES = (
        (STATUS_NEW, "New"),
        (STATUS_CONFIRMED, "Confirmed"),
        (STATUS_DISMISSED, "Dismissed"),
        (STATUS_FILED, "Filed"),
        (STATUS_FIXED, "Fixed"),
    )
    status = models.CharField(max_length=20, default=STATUS_NEW, choices=STATUS_CHOICES)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    objects: models.Manager[HardeningIdea] = models.Manager()

    #: Cross-cutting worklist filter: ideas still awaiting a first look.
    WORKLIST_FILTER = "worklist"

    class Meta:
        indexes = [
            models.Index(fields=["project", "fingerprint"]),
            models.Index(fields=["status", "-created_at"]),
        ]

    @classmethod
    def list_filters(cls) -> set[str]:
        """Every legal value of the ideas list page's ``?status=`` parameter."""
        return {key for key, _ in cls.STATUS_CHOICES} | {cls.WORKLIST_FILTER}

    @staticmethod
    def worklist_q() -> Q:
        """Ideas still awaiting the operator: new or confirmed, still present."""
        return Q(status__in=("new", "confirmed")) & ~Q(still_exists="no")

    def __str__(self) -> str:
        return f"HardeningIdea[{self.project}] {self.title[:60]} ({self.status})"


class TentativeCveMatch(models.Model):
    """A CVE id pasted by the operator that an agent tentatively matched to a report.

    The operator pastes their currently-assigned-but-not-public CVEs (the id is
    known, the public record is not) and an agent tries to tie each to a
    :class:`SecurityReport` already in the backlog. The link is *tentative* —
    the operator confirms or rejects it on the report page; a confirm writes
    the CVE id onto ``SecurityReport.matched_cve_id`` (the field the rest of the
    dashboard reads as "this report's CVE"), a reject leaves the report alone.

    Upserted by ``(project, cve_id)``: re-pasting tomorrow's updated list does
    not duplicate a row whose match is still tentative, and only re-queues the
    ones still pending or unmatched. There is no batch model — the paste is
    input, the CVE is the unit of work.
    """

    STATUS_CHOICES = [
        # Queued; the agent has not run yet.
        ("pending", "Pending"),
        # The agent picked a report (``report`` set, ``confidence`` in high/medium/low).
        ("tentative", "Tentative"),
        # The agent ran and found no report (``report`` null, ``confidence``="none").
        ("no_match", "No match"),
        # The operator confirmed the tentative match; ``report.matched_cve_id`` is set.
        ("confirmed", "Confirmed"),
        # The operator rejected the tentative match.
        ("rejected", "Rejected"),
    ]

    CONFIDENCE_CHOICES = [
        ("", "Not attempted"),
        ("high", "High"),
        ("medium", "Medium"),
        ("low", "Low"),
        ("none", "No match"),
    ]

    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="cve_matches")
    cve_id = models.CharField(max_length=50)
    # The description as pasted (the line after the CVE id). Re-paste updates it;
    # the agent reads it as the claim to match against the report bodies.
    cve_description = models.TextField(blank=True, default="")

    # The agent's pick. null until it runs; null with status="no_match" after.
    report = models.ForeignKey(
        SecurityReport,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tentative_cve_matches",
    )
    confidence = models.CharField(max_length=10, choices=CONFIDENCE_CHOICES, blank=True, default="")
    reasoning = models.TextField(blank=True, default="")
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="pending")
    matched_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    objects: models.Manager[TentativeCveMatch] = models.Manager()

    class Meta:
        # The upsert key: one row per (project, cve_id), so re-pasting is an
        # update, not a duplicate. Indexed for the per-project worklist.
        constraints = [
            models.UniqueConstraint(
                fields=["project", "cve_id"], name="unique_tentative_cve_match_per_project"
            ),
        ]
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"{self.cve_id} → {self.report_id or 'none'} ({self.status})"
