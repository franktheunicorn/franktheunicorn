"""Interest scoring orchestrator (§2.1). Pure core + thin Django wrapper."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from franktheunicorn.scoring.areas import match_areas
from franktheunicorn.scoring.blame import score_touches_operator_code
from franktheunicorn.scoring.collaborators import compute_collaborator_score
from franktheunicorn.scoring.sandbox import evaluate_custom_score
from franktheunicorn.scoring.signals import (
    MAX_SCORE,
    WEIGHTS,
    score_ai_generated,
    score_area_of_interest,
    score_author_awaiting_maintainer,
    score_committer_is_on_it,
    score_cve_file_history,
    score_draft_findings,
    score_has_review_request,
    score_jira_linked,
    score_jira_priority_author_commented,
    score_jira_priority_author_created,
    score_keyword_match,
    score_llm_interest,
    score_mentioned_or_assigned,
    score_merge_conflict,
    score_new_human_contributor,
    score_path_overlap,
    score_pending_response,
    score_prior_review_history,
    score_recently_updated,
    score_updated_since_operator_review,
)

if TYPE_CHECKING:
    from franktheunicorn.config.models import ProjectConfig
    from franktheunicorn.core.models import PullRequest


def _get_list(d: dict[str, object], key: str) -> list[str]:
    val = d.get(key)
    if not val:
        return []
    if isinstance(val, str):
        return [val]
    if isinstance(val, (list, tuple)):
        return [str(x) for x in val]
    return []


def score_pull_request(
    pr_dict: dict[str, object],
    project_config_dict: dict[str, object],
    operator_username: str,
    *,
    known_authors: list[str] | None = None,
    blame_data: list[dict[str, object]] | None = None,
    review_history: list[dict[str, str]] | None = None,
    custom_expressions: list[str] | None = None,
    collaborator_scores: dict[str, float | None] | None = None,
    recent_reviews: list[dict[str, str]] | None = None,
    operator_review_posted_at: str | None = None,
    author_replies_after_review: list[str] | None = None,
    downstream_apis: dict[str, list[str]] | None = None,
    sentry_error_count: int | None = None,
    cve_affected_files: list[str] | None = None,
    draft_findings_count: int | None = None,
    comment_bodies: list[str] | None = None,
    comment_events: list[dict[str, str]] | None = None,
) -> tuple[float, dict[str, float]]:
    """Score a PR for operator interest. Pure function — no Django imports.

    Returns (score, breakdown) where score is normalized to [0.0, 1.0].
    Breakdown values are raw integer points.
    """
    breakdown: dict[str, float] = {}
    author = str(pr_dict.get("author", ""))
    title = str(pr_dict.get("title", "") or "")
    body = str(pr_dict.get("body", "") or "")
    changed_files = _get_list(pr_dict, "changed_files")
    reviewers = _get_list(pr_dict, "requested_reviewers")
    assignees = _get_list(pr_dict, "assignees")
    ai_agents = _get_list(project_config_dict, "ai_agents")
    watched = _get_list(project_config_dict, "watched_paths")
    contributors = _get_list(project_config_dict, "frequent_contributors")
    keywords = _get_list(project_config_dict, "watch_keywords")
    jira_enabled = bool(project_config_dict.get("jira_enabled", False))
    jira_priority_authors = _get_list(project_config_dict, "jira_priority_authors")
    if not jira_priority_authors and operator_username:
        jira_priority_authors = [operator_username]
    jira_cache_raw = pr_dict.get("jira_cache")
    jira_cache = jira_cache_raw if isinstance(jira_cache_raw, dict) else None

    # Per-project weight overrides
    weights = dict(WEIGHTS)
    overrides = project_config_dict.get("scoring_weights")
    if overrides and isinstance(overrides, dict):
        weights.update({k: round(float(v)) for k, v in overrides.items()})

    def _add(name: str, value: int | float | None) -> None:
        if value is None:
            return
        # If this signal has a weight override and returned the default weight,
        # substitute the overridden weight (preserving fractional scaling).
        if name in weights and name in WEIGHTS and WEIGHTS[name] != 0:
            default_w = WEIGHTS[name]
            override_w = weights[name]
            if default_w != override_w:
                value = value * (override_w / default_w)
        breakdown[name] = float(value)

    _add("path_overlap", score_path_overlap(changed_files, watched))
    _add(
        "mentioned_or_assigned",
        score_mentioned_or_assigned(body, assignees, operator_username, comment_bodies),
    )
    _add("has_review_request", score_has_review_request(reviewers, operator_username))
    _add(
        "new_human_contributor",
        score_new_human_contributor(
            author,
            operator_username,
            known_authors or [],
            ai_agents or None,
            str(pr_dict.get("author_association", "") or ""),
        ),
    )
    _add("keyword_match", score_keyword_match(title, body, keywords))
    # The operator's areas of interest that carry matchers (scoring/areas.py).
    # The same match the poller stores on the row and the review gates read.
    areas = project_config_dict.get("areas_of_interest")
    if isinstance(areas, (list, tuple)) and areas:
        area_matches = match_areas(
            areas,
            changed_files=changed_files,
            title=title,
            body=body,
            labels=_get_list(pr_dict, "labels"),
        )
        _add("area_of_interest", score_area_of_interest(area_matches))
    _add("ai_generated", score_ai_generated(author, ai_agents or None))
    _add("llm_interest", score_llm_interest(pr_dict.get("llm_interest")))  # type: ignore[arg-type]

    # Recency and merge conflict signals
    hours_val = pr_dict.get("hours_since_update")
    hours_since_update = float(hours_val) if isinstance(hours_val, (int, float)) else None
    _add("recently_updated", score_recently_updated(hours_since_update))

    mergeable = pr_dict.get("mergeable")
    _add(
        "merge_conflict",
        score_merge_conflict(mergeable if isinstance(mergeable, bool) else None),
    )

    # Collaborator + review history signals
    _add(
        "collaborator",
        compute_collaborator_score(
            author, operator_username, review_history or [], contributors, collaborator_scores
        ),
    )
    if review_history is not None:
        _add(
            "prior_review_history",
            score_prior_review_history(author, operator_username, review_history),
        )

    if blame_data is not None:
        _add(
            "touches_operator_code",
            score_touches_operator_code(
                blame_data,
                operator_username,
            ),
        )

    # CVE file history: boost PRs touching files involved in past CVE fixes.
    if cve_affected_files is not None:
        _add("cve_file_history", score_cve_file_history(changed_files, cve_affected_files))

    # Committer-is-on-it down-ranking (§2.7)
    if recent_reviews is not None:
        committers = _get_list(project_config_dict, "committers")
        mentioned = breakdown.get("mentioned_or_assigned") is not None
        _add(
            "committer_is_on_it",
            score_committer_is_on_it(
                recent_reviews,
                operator_username,
                committers,
                watched,
                changed_files,
                mentioned_or_assigned=mentioned,
            ),
        )

    # Re-engagement signals: boost PRs updated since operator review
    pr_updated_at = pr_dict.get("github_updated_at")
    _add(
        "updated_since_operator_review",
        score_updated_since_operator_review(
            operator_review_posted_at,
            str(pr_updated_at) if pr_updated_at else None,
        ),
    )
    if author_replies_after_review is not None:
        _add(
            "pending_response",
            score_pending_response(operator_review_posted_at, author_replies_after_review),
        )
    # Ball in the maintainers' court: the author's last comment asks one of us.
    if comment_events is not None:
        _add(
            "author_awaiting_maintainer",
            score_author_awaiting_maintainer(
                comment_events,
                author,
                operator_username,
                _get_list(project_config_dict, "committers"),
                org=str(project_config_dict.get("owner", "") or ""),
            ),
        )

    # Cross-project downstream impact (v1.5 §2.5)
    if downstream_apis:
        from franktheunicorn.scoring.downstream import score_downstream_impact

        diff_text = str(pr_dict.get("diff_text", ""))
        _add(
            "downstream_impact", score_downstream_impact(changed_files, diff_text, downstream_apis)
        )

    # Sentry error context scoring signal (v1.5). Pass the *default* weight —
    # _add applies any scoring_weights override itself; passing the overridden
    # value here would scale it twice.
    if sentry_error_count is not None and sentry_error_count > 0:
        _add("sentry_errors", WEIGHTS.get("sentry_errors", 15))

    _add("draft_findings", score_draft_findings(draft_findings_count))
    if jira_enabled:
        _add("jira_linked", score_jira_linked(jira_cache))
        _add(
            "jira_priority_author_created",
            score_jira_priority_author_created(jira_cache, jira_priority_authors),
        )
        _add(
            "jira_priority_author_commented",
            score_jira_priority_author_commented(jira_cache, jira_priority_authors),
        )

    if custom_expressions:
        for i, expr in enumerate(custom_expressions):
            result = evaluate_custom_score(expr, pr_dict, project_config_dict)
            if result is not None:
                raw_boost = project_config_dict.get("custom_scoring_max_boost", 30)
                max_boost = int(raw_boost) if isinstance(raw_boost, (int, float)) else 30
                _add(f"custom_{i}", round(result * max_boost))

    raw = sum(breakdown.values())
    score = round(max(0.0, min(1.0, raw / MAX_SCORE)), 4)
    return score, breakdown


def score_pull_request_from_model(
    pr: PullRequest,
    project_config: ProjectConfig,
    operator_username: str,
    *,
    known_authors: list[str] | None = None,
    blame_data: list[dict[str, object]] | None = None,
    review_history: list[dict[str, str]] | None = None,
    custom_expressions: list[str] | None = None,
    collaborator_scores: dict[str, float | None] | None = None,
    recent_reviews: list[dict[str, str]] | None = None,
    operator_review_posted_at: str | None = None,
    author_replies_after_review: list[str] | None = None,
    downstream_apis: dict[str, list[str]] | None = None,
    sentry_error_count: int | None = None,
    cve_affected_files: list[str] | None = None,
    draft_findings_count: int | None = None,
    comment_bodies: list[str] | None = None,
    comment_events: list[dict[str, str]] | None = None,
) -> tuple[float, dict[str, float]]:
    """Django-aware wrapper: converts models to dicts, resolves known_authors."""
    pr_dict: dict[str, object] = {
        "author": pr.author,
        "requested_reviewers": pr.requested_reviewers,
        "changed_files": pr.changed_files,
        "additions": pr.additions,
        "deletions": pr.deletions,
        "labels": pr.labels,
        "is_draft": pr.is_draft,
        "title": pr.title,
        "body": pr.body,
        "assignees": pr.assignees,
        "jira_cache": pr.jira_cache,
        "author_association": pr.author_association,
    }
    if pr.github_created_at:
        age = (datetime.now(tz=UTC) - pr.github_created_at).days
        pr_dict["pr_age_days"] = age

    if pr.github_updated_at:
        delta = datetime.now(tz=UTC) - pr.github_updated_at
        pr_dict["hours_since_update"] = delta.total_seconds() / 3600
        pr_dict["github_updated_at"] = pr.github_updated_at.isoformat()

    if hasattr(pr, "mergeable"):
        pr_dict["mergeable"] = pr.mergeable

    from franktheunicorn.core.committers import committers_for_pr

    committers = committers_for_pr(project_config, pr)

    config_dict: dict[str, object] = {
        # Scopes the awaiting-maintainer signal's team mentions to this org.
        "owner": project_config.owner,
        "watched_paths": project_config.watched_paths,
        "frequent_contributors": project_config.frequent_contributors,
        "watch_keywords": project_config.watch_keywords,
        # Plain dicts: custom scoring expressions read this mapping too.
        "areas_of_interest": [
            area.model_dump() for area in project_config.review_areas_of_interest
        ],
        "ai_agents": project_config.ai_agents,
        "scoring_weights": project_config.scoring_weights,
        "custom_scoring_max_boost": project_config.custom_scoring_max_boost,
        "committers": committers,
        "jira_enabled": project_config.jira.enabled,
        "jira_priority_authors": project_config.jira.priority_authors,
    }

    if known_authors is None:
        from franktheunicorn.core.models import PullRequest as PRModel

        known_authors = list(
            PRModel.objects.filter(project=pr.project)
            .exclude(pk=pr.pk)
            .values_list("author", flat=True)
            .distinct()
        )

    if collaborator_scores is None:
        collaborator_scores = project_config.collaborator_scores or None

    # Auto-compute operator review timestamp from posted ReviewDrafts.
    if operator_review_posted_at is None:
        from franktheunicorn.core.models import ReviewDraft

        latest_posted_at = (
            ReviewDraft.objects.filter(pull_request=pr, status="posted", posted_at__isnull=False)
            .order_by("-posted_at")
            .values_list("posted_at", flat=True)
            .first()
        )
        if latest_posted_at is not None:
            operator_review_posted_at = latest_posted_at.isoformat()

    if draft_findings_count is None:
        # Reuse a precomputed count if the caller (e.g., the dashboard or a
        # batch poller pass) attached one — avoids a per-PR DB roundtrip in
        # hot paths. Falls back to a single query keyed off the shared
        # line_finding_q so the criteria can't drift from the dashboard.
        precomputed = getattr(pr, "findings_count", None)
        if isinstance(precomputed, int):
            draft_findings_count = precomputed
        else:
            from franktheunicorn.core.models import ReviewDraft

            draft_findings_count = ReviewDraft.objects.filter(
                ReviewDraft.line_finding_q(), pull_request=pr
            ).count()

    # Optional RLM interest judge (v1.5) — produces the otherwise-dormant
    # ``llm_interest`` signal. Gated; degrades silently to no signal.
    if getattr(project_config, "rlm_scoring", None) and project_config.rlm_scoring.interest_enabled:
        from franktheunicorn.scoring.rlm_interest import judge_interest

        label = judge_interest(pr, project_config)
        if label is not None:
            pr_dict["llm_interest"] = label

    return score_pull_request(
        pr_dict,
        config_dict,
        operator_username,
        known_authors=known_authors,
        blame_data=blame_data,
        review_history=review_history,
        custom_expressions=custom_expressions or project_config.custom_scoring_expressions,
        collaborator_scores=collaborator_scores,
        recent_reviews=recent_reviews,
        operator_review_posted_at=operator_review_posted_at,
        author_replies_after_review=author_replies_after_review,
        downstream_apis=downstream_apis,
        sentry_error_count=sentry_error_count,
        cve_affected_files=cve_affected_files,
        draft_findings_count=draft_findings_count,
        comment_bodies=comment_bodies,
        comment_events=comment_events,
    )
