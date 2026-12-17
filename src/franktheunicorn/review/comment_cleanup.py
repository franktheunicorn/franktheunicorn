"""Take a posted CI-failure or fork-setup comment back once it no longer applies.

Both queues (review/ci_failure.py, review/fork_setup.py) post one conversation
comment on the operator's press, about one commit: "CI failed on ``abc1234``
because …", "CI has not run on ``abc1234`` because your fork …". Left on the
PR after the author fixed it, that comment is noise at best and, to the next
reviewer reading the thread, a wrong statement about the PR. So it is deleted
again when:

- the PR's head moved past the commit it was about (a new push — whatever the
  new commit's CI does, the comment describes a commit that is no longer the
  PR; if the new one fails too, the queue drafts a fresh comment for it);
- CI passed on that commit (a CI-failure comment: every check finished, none
  failed — a re-run went green);
- no check on that commit needs setup any more (a fork-setup comment: the
  fork's build is running or has run).

This is the one forge write either queue makes without a press, and it is
narrow on purpose: only the comment frank itself posted (the id stored at post
time, never a search of the thread), only on an open PR, only when a live read
of the PR says so — a read that fails leaves the comment where it is. A forge
that cannot delete conversation comments, or a comment that went out as a
body-only review (``forge_comment_kind == "review"``), is left alone. Each
project can turn it off (``ci_failure.retract_stale_comment`` /
``fork_setup.retract_stale_comment``).

The sweep is the targetless ``retract_stale_comments`` worker command, queued
from the main thread every few minutes when there is a posted comment to look
at (worker/runner.py). It costs one PR read and, when the head has not moved,
one checks read per posted comment, and only operator-posted comments are
candidates, so it is a handful of calls.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

import httpx
from django.db.models import Q, QuerySet
from django.utils import timezone

from franktheunicorn.core.models import CIFailureAssessment, ForkSetupAssessment

if TYPE_CHECKING:
    from franktheunicorn.backends.base import ForgeClient
    from franktheunicorn.config.models import OperatorConfig, ProjectConfig
    from franktheunicorn.core.models import PullRequest

logger = logging.getLogger(__name__)

COMMAND = "retract_stale_comments"

#: Posted comments looked at per sweep, oldest post first. Each is one or two
#: forge reads; the cap keeps a sweep bounded after a long outage.
MAX_PER_SWEEP = 100

Kind = Literal["ci-failure", "fork-setup"]
Row = CIFailureAssessment | ForkSetupAssessment


def kind_of(row: Row) -> Kind:
    return "ci-failure" if isinstance(row, CIFailureAssessment) else "fork-setup"


# --------------------------------------------------------------------------
# The decision (pure)
# --------------------------------------------------------------------------


def head_moved_reason(posted_sha: str, live_sha: str) -> str:
    """Why a comment about *posted_sha* is stale once the PR's head is *live_sha*."""
    if posted_sha and live_sha and posted_sha != live_sha:
        return f"new commits pushed ({posted_sha[:7]} -> {live_sha[:7]})"
    return ""


def checks_reason(kind: Kind, raw_checks: Sequence[Mapping[str, Any]]) -> str:
    """Why the comment no longer applies on its own commit, or ``""``.

    No checks at all is "don't know", never "passed": a forge that reports
    nothing, or a read that came back empty, must not take a comment down.
    """
    from franktheunicorn.review.fork_setup import _setup_checks
    from franktheunicorn.scoring.merge_readiness import parse_checks

    if not raw_checks:
        return ""
    checks = parse_checks(raw_checks)
    if kind == "fork-setup":
        if not _setup_checks(raw_checks):
            return "the fork's CI is set up (no check needs setup any more)"
        return ""
    if checks and not any(c.failed or c.running for c in checks):
        return "CI passed"
    return ""


# --------------------------------------------------------------------------
# Deleting, and remembering it
# --------------------------------------------------------------------------


def is_retractable(row: Row) -> bool:
    """A comment frank posted, still up, that the forge can delete."""
    return (
        row.forge_comment_id is not None
        and row.comment_retracted_at is None
        and row.forge_comment_kind != "review"
    )


def retract(client: ForgeClient, row: Row, reason: str) -> bool:
    """Delete *row*'s posted comment and record why. True when it is off the PR.

    A 404 counts as done: somebody (the operator, the author) deleted it
    already. Any other failure leaves the row as it was, to be tried again by
    the next sweep, and is logged at WARNING — a comment that should be gone
    and isn't is something the operator would want to know.
    """
    if not is_retractable(row):
        return False
    pr = row.pull_request
    comment_id = row.forge_comment_id
    assert comment_id is not None  # is_retractable
    try:
        client.delete_issue_comment(pr.project.owner, pr.project.repo, pr.number, comment_id)
    except NotImplementedError:
        logger.info(
            "Cannot remove the %s comment on %s #%d: the forge client cannot delete "
            "conversation comments",
            kind_of(row),
            pr.project.full_name,
            pr.number,
        )
        return False
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 404:
            logger.warning(
                "Could not remove the stale %s comment %d on %s #%d (HTTP %d); will retry",
                kind_of(row),
                comment_id,
                pr.project.full_name,
                pr.number,
                exc.response.status_code,
            )
            return False
        reason = f"{reason}; it had already been deleted"
    except Exception as exc:
        logger.warning(
            "Could not remove the stale %s comment %d on %s #%d (%s); will retry",
            kind_of(row),
            comment_id,
            pr.project.full_name,
            pr.number,
            type(exc).__name__,
        )
        return False
    row.comment_retracted_at = timezone.now()
    row.comment_retract_reason = reason[:200]
    row.save(update_fields=["comment_retracted_at", "comment_retract_reason", "updated_at"])
    logger.info(
        "Removed the %s comment on %s #%d: %s",
        kind_of(row),
        pr.project.full_name,
        pr.number,
        reason,
    )
    return True


def retract_superseded(client: ForgeClient, row: Row) -> bool:
    """Before a new comment goes out on *row*'s PR, take the previous one down.

    The post buttons only offer a new comment once the row has been re-pinned
    to a newer head, so the previous comment is about an older commit — stale
    by the same rule the sweep applies, and the stored id is about to be
    overwritten by the new one.
    """
    if not is_retractable(row) or not _enabled_for(row):
        return False
    return retract(client, row, "superseded by a comment on a newer commit")


# --------------------------------------------------------------------------
# The sweep
# --------------------------------------------------------------------------


def _retractable_q() -> Q:
    return Q(
        forge_comment_id__isnull=False,
        comment_retracted_at__isnull=True,
        pull_request__state="open",
    ) & ~Q(forge_comment_kind="review")


def candidates() -> list[Row]:
    """Posted comments still up on open PRs, oldest post first, capped."""
    rows: list[Row] = []
    querysets: tuple[QuerySet[CIFailureAssessment] | QuerySet[ForkSetupAssessment], ...] = (
        CIFailureAssessment.objects.filter(_retractable_q()),
        ForkSetupAssessment.objects.filter(_retractable_q()),
    )
    for qs in querysets:
        rows.extend(qs.select_related("pull_request__project").order_by("posted_at"))
    rows.sort(key=lambda r: (r.posted_at is None, r.posted_at))
    return rows[:MAX_PER_SWEEP]


def has_candidates() -> bool:
    """Cheap: is there any posted comment the sweep could look at?"""
    return (
        CIFailureAssessment.objects.filter(_retractable_q()).exists()
        or ForkSetupAssessment.objects.filter(_retractable_q()).exists()
    )


def _project_config(pr: PullRequest) -> ProjectConfig:
    from franktheunicorn.review.ci_failure import _project_config_for

    return _project_config_for(pr)


def _enabled_for(row: Row, project_config: ProjectConfig | None = None) -> bool:
    pc = project_config or _project_config(row.pull_request)
    cfg = pc.ci_failure if isinstance(row, CIFailureAssessment) else pc.fork_setup
    return cfg.retract_stale_comment


def stale_reason(client: ForgeClient, row: Row) -> str:
    """Read the PR live and say why its posted comment is stale, or ``""``.

    ``""`` also when anything can't be read, or the PR is no longer open: the
    comment stays unless the forge says, now, that it no longer applies.
    """
    pr = row.pull_request
    owner, repo = pr.project.owner, pr.project.repo
    try:
        detail = client.get_pull_request(owner, repo, pr.number)
    except Exception as exc:
        logger.debug("Comment cleanup: could not read %s #%d: %s", pr.project, pr.number, exc)
        return ""
    if detail.get("state") not in (None, "open"):
        return ""
    head = detail.get("head")
    live_sha = str(head.get("sha") or "") if isinstance(head, dict) else ""
    posted_sha = row.posted_sha or row.head_sha
    moved = head_moved_reason(posted_sha, live_sha)
    if moved:
        return moved
    if not posted_sha:
        return ""
    try:
        raw = client.get_commit_checks(owner, repo, posted_sha)
    except Exception as exc:
        logger.debug(
            "Comment cleanup: could not read checks for %s #%d: %s", pr.project, pr.number, exc
        )
        return ""
    return checks_reason(kind_of(row), raw)


@dataclass
class SweepResult:
    looked_at: int = 0
    removed: list[str] = field(default_factory=list)
    kept: int = 0
    failed: int = 0
    skipped_disabled: int = 0
    no_client: list[str] = field(default_factory=list)

    def summary(self) -> str:
        parts = [
            f"comment cleanup: {self.looked_at} posted comment(s) checked, "
            f"{len(self.removed)} removed, {self.kept} still apply"
        ]
        if self.failed:
            parts.append(f"{self.failed} stale but could not be removed (see the log)")
        if self.skipped_disabled:
            parts.append(f"{self.skipped_disabled} left by retract_stale_comment: false")
        if self.no_client:
            parts.append(f"no forge client for {', '.join(sorted(set(self.no_client)))}")
        if self.removed:
            parts.append("removed: " + "; ".join(self.removed))
        return " — ".join(parts)


def _client_for(pc: ProjectConfig, operator_config: OperatorConfig) -> ForgeClient | None:
    """The posting client: deleting a comment needs the credential that wrote it."""
    try:
        from franktheunicorn.backends import make_client
        from franktheunicorn.config.resolver import get_forge_entry

        return make_client(get_forge_entry(operator_config, pc.forge), for_posting=True)
    except Exception:
        logger.warning(
            "Comment cleanup for %s has no forge client; posted comments stay",
            pc.full_name,
            exc_info=True,
        )
        return None


def sweep(operator_config: OperatorConfig, rows: Iterable[Row] | None = None) -> SweepResult:
    """Look at every posted comment still up and take down the stale ones."""
    result = SweepResult()
    by_project: dict[int, list[Row]] = {}
    configs: dict[int, ProjectConfig] = {}
    for row in candidates() if rows is None else rows:
        pr = row.pull_request
        pc = configs.get(pr.project_id) or _project_config(pr)
        configs[pr.project_id] = pc
        if not _enabled_for(row, pc):
            result.skipped_disabled += 1
            continue
        by_project.setdefault(pr.project_id, []).append(row)
    for project_id, project_rows in by_project.items():
        pc = configs[project_id]
        client = _client_for(pc, operator_config)
        if client is None:
            result.no_client.append(pc.full_name)
            continue
        try:
            for row in project_rows:
                result.looked_at += 1
                reason = stale_reason(client, row)
                if not reason:
                    result.kept += 1
                elif retract(client, row, reason):
                    pr = row.pull_request
                    result.removed.append(f"{pr.project.full_name}#{pr.number} ({reason})")
                else:
                    result.failed += 1
        finally:
            client.close()
    return result
