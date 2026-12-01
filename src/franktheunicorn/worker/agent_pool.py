"""The agent-CLI reviewers' own threads (``worker_pool.agent_concurrency``).

A coding agent in a checkout (pi, claude, codex, cursor-agent) takes minutes per
PR where the LLM review takes seconds. Run inside each PR's review, it held one of
the review runners — and so the cycle waiting on them — for the length of the
agent run. With ``agent_concurrency`` set, the review runners do the LLM side only
(``default_review_scope`` is ``"llm"``) and these threads do the rest: each takes
the next open PR that still owes an agent review and runs only those reviewers on
it (``process_pr(scope="agents")``), in its own checkout lane ``agent-<n>``.

Nothing is queued: what is owed is read off ``PullRequest.agent_runs``, the same
record every reviewer writes, so a push (which leaves a run behind the new head),
a newly configured reviewer, or Force Run Agents (which drops the agents' records)
makes a PR owed again with no hand-off to get lost. Order: the operator's own PRs,
then the most recently updated. A PR the gates turn away (settling, conflicted,
wip, policy) is not looked at again for ``agent_retry_minutes`` unless its head
moves, so an idle pass costs a scan, not a review attempt per PR.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from franktheunicorn.config.models import OperatorConfig, ProjectConfig
    from franktheunicorn.core.models import PullRequest

logger = logging.getLogger(__name__)

#: How long an agent thread waits before scanning again when nothing is owed.
IDLE_SECONDS = 60.0


@dataclass
class _Cooldown:
    head_sha: str
    until: float
    reason: str


class AgentPool:
    """N threads that run the agent-CLI reviewers on PRs that still owe them."""

    def __init__(
        self,
        operator_config: OperatorConfig,
        *,
        size: int | None = None,
        retry_minutes: int | None = None,
        idle_seconds: float = IDLE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        pool = operator_config.worker_pool
        self.operator_config = operator_config
        self.size = max(0, pool.agent_concurrency if size is None else size)
        minutes = pool.agent_retry_minutes if retry_minutes is None else retry_minutes
        self.retry_seconds = max(0, minutes) * 60.0
        self.idle_seconds = idle_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._in_flight: set[int] = set()
        self._cooling: dict[int, _Cooldown] = {}
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        from franktheunicorn.worker.runner import agent_review_sources

        if self.size <= 0:
            return
        reviewers = sorted(agent_review_sources(self.operator_config))
        if not reviewers:
            logger.warning(
                "worker_pool.agent_concurrency is %d but no agent-CLI reviewer is enabled "
                "(agent_cli_reviewers in operator.yaml); the agent threads have nothing to "
                "run and were not started.",
                self.size,
            )
            return
        for index in range(self.size):
            t = threading.Thread(
                target=self._run, args=(index,), name=f"agent-review-{index}", daemon=True
            )
            t.start()
            self._threads.append(t)
        logger.info(
            "Agent review threads started: %d (lanes agent-0..agent-%d) for %s. The review "
            "runners do the LLM side; these take each open PR that still owes an agent "
            "review, your own first, then the most recently updated.",
            self.size,
            self.size - 1,
            ", ".join(reviewers),
        )

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(timeout=timeout)

    # -- scheduling --------------------------------------------------------

    def claim_next(self) -> tuple[PullRequest, ProjectConfig] | None:
        """The next PR owing an agent review, marked in flight; None when none is.

        The whole scan holds the lock, so two threads never claim one PR. It is a
        read of the open PRs plus, for the ones that owe something, the same gate
        the review runners use — cheap next to the agent run it schedules.
        """
        from django.db.models import F

        from franktheunicorn.config.loader import get_project_config
        from franktheunicorn.core.models import PullRequest
        from franktheunicorn.worker.runner import missing_review_sources, review_skip_reason

        oc = self.operator_config
        now = self._clock()
        declined: Counter[str] = Counter()
        with self._lock:
            open_prs = (
                PullRequest.objects.filter(state="open", merged_at__isnull=True)
                .filter(project__enabled=True)
                .exclude(queue="wip")
                .select_related("project")
                .order_by(
                    "-is_operator_pr", F("github_updated_at").desc(nulls_last=True), "-number"
                )
            )
            for pr in open_prs.iterator(chunk_size=200):
                if pr.pk in self._in_flight:
                    continue
                cool = self._cooling.get(pr.pk)
                if cool is not None:
                    if cool.head_sha == (pr.head_sha or "") and now < cool.until:
                        continue
                    del self._cooling[pr.pk]
                pc = get_project_config(pr.project.full_name)
                if pc is None or not pc.enabled:
                    continue
                if not missing_review_sources(
                    pr, oc, review_activity_days=pc.review_activity_days, scope="agents"
                ):
                    continue
                skip = review_skip_reason(pr, pc, oc, force=False, scope="agents")
                if skip is not None:
                    declined[skip.reason] += 1
                    self._cool(pr, skip.reason, now)
                    continue
                self._in_flight.add(pr.pk)
                return pr, pc
        if declined:
            logger.info(
                "Agent threads: nothing to run; %d PR(s) owe an agent review but a gate "
                "declined them (%s). Each is looked at again in %d minute(s) or when its "
                "head moves.",
                sum(declined.values()),
                ", ".join(f"{reason} {n}" for reason, n in declined.most_common()),
                int(self.retry_seconds // 60),
            )
        return None

    def _cool(self, pr: PullRequest, reason: str, now: float) -> None:
        self._cooling[pr.pk] = _Cooldown(pr.head_sha or "", now + self.retry_seconds, reason)

    def release(self, pr: PullRequest, *, still_owed: bool) -> None:
        """Done with *pr*; one that still owes a review waits out the retry window."""
        with self._lock:
            self._in_flight.discard(pr.pk)
            if still_owed:
                self._cool(pr, "still-owed", self._clock())

    # -- work --------------------------------------------------------------

    def review(self, pr: PullRequest, pc: ProjectConfig) -> None:
        """Run the agent-CLI reviewers *pr* owes, then release it."""
        from franktheunicorn.core.models import ReviewDraft
        from franktheunicorn.review.backends.preflight import disabled_at_boot
        from franktheunicorn.worker.commands import _resolve_repo_path
        from franktheunicorn.worker.runner import missing_review_sources, process_pr

        oc = self.operator_config
        still_owed = True
        try:
            decisions: Counter[str] = Counter()
            started = time.monotonic()
            # Counted off the table: process_pr returns the LLM review's drafts,
            # and an agents-only pass files its drafts inside the agent turns.
            drafts_before = ReviewDraft.objects.filter(pull_request=pr).count()
            process_pr(
                pr,
                pc,
                oc,
                repo_path=_resolve_repo_path(pc.owner, pc.repo),
                disabled_backends=disabled_at_boot(),
                decisions=decisions,
                scope="agents",
            )
            pr.refresh_from_db(fields=["agent_runs", "head_sha", "state"])
            owed = missing_review_sources(
                pr, oc, review_activity_days=pc.review_activity_days, scope="agents"
            )
            still_owed = bool(owed) and pr.state == "open"
            outcome = ", ".join(f"{k} {v}" for k, v in decisions.items()) or "nothing ran"
            logger.info(
                "Agent review of %s#%d done in %.0fs: %d draft(s); %s%s",
                pc.full_name,
                pr.number,
                time.monotonic() - started,
                ReviewDraft.objects.filter(pull_request=pr).count() - drafts_before,
                outcome,
                f"; still owed: {', '.join(sorted(owed))}" if still_owed else "",
            )
        finally:
            self.release(pr, still_owed=still_owed)

    def _run(self, index: int) -> None:
        from django.db import connection

        from franktheunicorn.review.tool_executor import workspace_lane

        try:
            with workspace_lane(f"agent-{index}"):
                while not self._stop.is_set():
                    try:
                        claimed = self.claim_next()
                    except Exception:
                        logger.exception("Agent thread %d: picking the next PR failed", index)
                        claimed = None
                    if claimed is None:
                        self._stop.wait(self.idle_seconds)
                        continue
                    pr, pc = claimed
                    try:
                        self.review(pr, pc)
                    except Exception:
                        logger.exception(
                            "Agent thread %d: error reviewing %s#%d", index, pc.full_name, pr.number
                        )
        except BaseException:
            logger.critical("Agent review thread %d died", index, exc_info=True)
            raise
        finally:
            connection.close()
