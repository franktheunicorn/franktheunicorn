"""Re-list every project's open PRs, close the ones that are gone, and re-review the rest.

What a fresh start after a change to the review pipeline wants: the drafts on
disk were written by the old prompts and checks, and the per-check input
fingerprints would otherwise keep a PR whose diff did not move from being asked
again. Three steps per project:

1. **Close what closed.** One open-PR listing. Open rows absent from it are
   closed by the poller's reap, which refuses a listing it cannot trust (the
   scrape fallback, the pagination cap). When it refuses, each missing row's
   state is read from the forge one by one, so a closed PR is still closed on
   positive evidence and an open one is never closed for being off a page.
2. **Ingest what is new.** PRs in the listing with no row are refreshed the
   way the poll refreshes them (score, blame, routing) — all of them, not the
   mid-cycle sync's twenty.
3. **Queue a review of every open PR.** One ``run_agents`` WorkerCommand per
   PR — the dashboard's Force Run Agents — at bulk priority, so a click on a
   PR still goes ahead of the backlog. The operator's own PRs are queued first,
   then newest first. In-flight dedup means running this twice queues nothing
   twice.

Nothing is posted: a review writes drafts, as always. ``--dry-run`` lists what
would happen without writing; ``--no-review`` does steps 1 and 2 only.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from franktheunicorn.config.loader import get_operator_config, load_project_configs
from franktheunicorn.core.models import Project, PullRequest

if TYPE_CHECKING:
    from django.core.management.base import CommandParser

    from franktheunicorn.backends.base import ForgeClient
    from franktheunicorn.config.models import OperatorConfig, ProjectConfig

logger = logging.getLogger(__name__)

#: Open/closed as the forge spells them on a PR detail payload.
_CLOSED_STATES = {"closed", "merged"}


class Command(BaseCommand):
    help = (
        "Re-list every project's open PRs: close rows that closed upstream, ingest new "
        "ones, and queue a fresh review (Force Run Agents) of every open PR"
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--project",
            help="Limit to one project, as owner/repo. Default is every enabled project.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Say what would be closed, ingested and queued; change nothing.",
        )
        parser.add_argument(
            "--no-review",
            action="store_true",
            help="Close and ingest only; queue no reviews.",
        )
        parser.add_argument(
            "--limit",
            type=int,
            help="Queue at most this many reviews per project (operator's own, then newest).",
        )

    def handle(self, *args: object, **options: Any) -> None:
        wanted = str(options.get("project") or "").strip().lower()
        configs = [
            pc
            for pc in load_project_configs(getattr(settings, "FRANK_PROJECTS_DIR", ""))
            if pc.enabled and (not wanted or pc.full_name.lower() == wanted)
        ]
        if not configs:
            msg = (
                f"{wanted} is not an enabled, configured project"
                if wanted
                else "no enabled project is configured"
            )
            raise CommandError(msg)

        operator_config = get_operator_config()
        dry_run = bool(options.get("dry_run"))
        review = not options.get("no_review")
        limit = options.get("limit")

        totals = {"closed": 0, "ingested": 0, "queued": 0, "already": 0}
        for pc in configs:
            result = self._rescan(
                pc,
                operator_config,
                dry_run=dry_run,
                review=review,
                limit=limit if isinstance(limit, int) else None,
            )
            for key, value in result.items():
                totals[key] += value

        verb = "would be" if dry_run else "were"
        self.stdout.write(
            f"Done: {totals['closed']} closed PR(s) {verb} closed, {totals['ingested']} new "
            f"PR(s) {verb} ingested, {totals['queued']} review(s) {verb} queued"
            + (f" ({totals['already']} already queued)" if totals["already"] else "")
            + "."
        )
        if totals["queued"] and not dry_run:
            self.stdout.write(
                "The worker runs them at bulk priority; `manage.py worker_status` shows the "
                "queue. Every review spends the LLM token budget, so a large backlog takes "
                "hours to drain."
            )

    def _rescan(
        self,
        pc: ProjectConfig,
        operator_config: OperatorConfig,
        *,
        dry_run: bool,
        review: bool,
        limit: int | None,
    ) -> dict[str, int]:
        from franktheunicorn.worker.commands import _forge_client_for

        counts = {"closed": 0, "ingested": 0, "queued": 0, "already": 0}
        project = Project.objects.filter(owner=pc.owner, repo=pc.repo).first()
        if project is None or not project.enabled:
            self.stdout.write(
                f"{pc.full_name}: no enabled project row yet; the worker's poll "
                "creates it. Skipped."
            )
            return counts
        client = _forge_client_for(pc, operator_config)
        if client is None:
            self.stderr.write(f"{pc.full_name}: no forge client could be built; skipped.")
            return counts
        try:
            try:
                raw_prs = client.list_pull_requests(pc.owner, pc.repo)
            except Exception as exc:
                self.stderr.write(f"{pc.full_name}: could not list open PRs ({exc}); skipped.")
                return counts
            listed = {
                int(pr_data["number"]): pr_data for pr_data in raw_prs if pr_data.get("number")
            }
            counts["closed"] = self._close_gone(project, client, raw_prs, listed, dry_run)
            counts["ingested"] = self._ingest_new(
                project, pc, client, listed, operator_config, dry_run
            )
            if review:
                queued, already = self._queue_reviews(project, operator_config, limit, dry_run)
                counts["queued"], counts["already"] = queued, already
        finally:
            close = getattr(client, "close", None)
            if callable(close):
                close()
        would = "would be " if dry_run else ""
        self.stdout.write(
            f"{pc.full_name}: {len(listed)} open upstream; {counts['closed']} {would}closed, "
            f"{counts['ingested']} {would}ingested, {counts['queued']} review(s) {would}queued"
            + (f", {counts['already']} already queued" if counts["already"] else "")
        )
        return counts

    def _close_gone(
        self,
        project: Project,
        client: ForgeClient,
        raw_prs: list[dict[str, Any]],
        listed: dict[int, dict[str, Any]],
        dry_run: bool,
    ) -> int:
        from franktheunicorn.backends.poller import _close_missing_pull_requests

        missing = list(
            PullRequest.objects.filter(project=project, state="open")
            .exclude(number__in=list(listed))
            .order_by("-number")
        )
        if not missing:
            return 0
        if dry_run:
            # The reap's own trust checks are not re-run here; say what it would
            # be asked to close.
            self.stdout.write(
                "  would close (absent from the open listing): "
                + ", ".join(f"#{pr.number}" for pr in missing[:50])
                + (" ..." if len(missing) > 50 else "")
            )
            return len(missing)
        closed = _close_missing_pull_requests(project, raw_prs, client)
        if closed:
            return closed
        # The reap refused the listing (scrape fallback, pagination cap, a client
        # that does not list every open PR). Absence proves nothing then, so ask
        # about each missing PR and close only what the forge says is closed.
        from django.utils import timezone

        for pr in missing:
            try:
                detail = client.get_pull_request(project.owner, project.repo, pr.number)
            except Exception as exc:
                self.stderr.write(f"  #{pr.number}: state unreadable ({exc}); left open.")
                continue
            state = str(detail.get("state") or "").lower()
            if state in _CLOSED_STATES or detail.get("merged_at"):
                PullRequest.objects.filter(pk=pr.pk).update(
                    state="closed", updated_at=timezone.now()
                )
                closed += 1
        return closed

    def _ingest_new(
        self,
        project: Project,
        pc: ProjectConfig,
        client: ForgeClient,
        listed: dict[int, dict[str, Any]],
        operator_config: OperatorConfig,
        dry_run: bool,
    ) -> int:
        from franktheunicorn.backends.poller import _refresh_pull_request

        known = set(
            PullRequest.objects.filter(project=project, number__in=list(listed)).values_list(
                "number", flat=True
            )
        )
        unseen = sorted((n for n in listed if n not in known), reverse=True)
        if dry_run:
            if unseen:
                self.stdout.write(
                    "  would ingest: "
                    + ", ".join(f"#{n}" for n in unseen[:50])
                    + (" ..." if len(unseen) > 50 else "")
                )
            return len(unseen)
        repo_path = self._repo_path(pc)
        ingested = 0
        for number in unseen:
            try:
                _refresh_pull_request(
                    client,
                    project,
                    pc,
                    listed[number],
                    operator_config.github_username or "",
                    repo_path,
                    merge_intent=operator_config.merge_intent,
                )
            except Exception as exc:
                self.stderr.write(f"  #{number}: could not ingest ({exc}).")
                continue
            ingested += 1
        return ingested

    def _queue_reviews(
        self,
        project: Project,
        operator_config: OperatorConfig,
        limit: int | None,
        dry_run: bool,
    ) -> tuple[int, int]:
        from franktheunicorn.security.queue import PRIORITY_BULK, queue_command

        prs = list(
            PullRequest.objects.filter(project=project, state="open").order_by(
                "-is_operator_pr", "-number"
            )
        )
        if limit is not None:
            prs = prs[: max(limit, 0)]
        if dry_run:
            return len(prs), 0
        queued = already = 0
        for pr in prs:
            if queue_command("run_agents", pull_request=pr, priority=PRIORITY_BULK):
                queued += 1
            else:
                already += 1
        return queued, already

    @staticmethod
    def _repo_path(pc: ProjectConfig) -> Any:
        from franktheunicorn.worker.commands import _ensure_fresh_repo

        return _ensure_fresh_repo(pc.owner, pc.repo)
