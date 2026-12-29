"""Recompute every open PR's dashboard queues (tabs) and routing flags.

The routing — Backports, Mentioned, New Contributor, Consider Closing, Needs
Triage, Your PRs, WIP, Intending to Merge — is written when a PR is refreshed,
so a change to the rules (a Backports tab that no longer takes PRs into the
primary branch, say) only reaches a row the next time that PR moves. This runs
the same routing over every open row now.

The areas of interest a PR touches are written by the same routing, so this is
also how an edit to the project's ``review_areas_of_interest`` reaches every
open PR at once: the badges and the Areas of Interest tab follow immediately.
The interest score is not recomputed here — an area's points reach a row at its
next refresh — and the review gates never waited: they match live.

No review is queued and nothing is posted. The inputs are what the rows already
hold, with one exception: the Backports tab needs each PR's base branch and the
repository's default branch, and rows ingested before those were stored may lack
them. Unless ``--offline`` is given, each open row with no base branch gets one
PR read from the forge to fill it in (and the project's default branch with it);
a project whose default branch is still unknown after that gets one more read.
Without them the well-known names (master / main / trunk) stand in.

Closed rows are left alone: the Zombie Queue's members are closed PRs whose
queue is set by the zombie scan, not by this routing.

``--dry-run`` says what would move without writing.
"""

from __future__ import annotations

import logging
from collections import Counter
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

#: Moved PRs listed per queue in the per-project report before "...".
_LIST_LIMIT = 30


def _memberships(pr: PullRequest) -> set[str]:
    """The queues a PR is in, plus ``area: <name>`` for each area of interest it touches.

    One set so the report reads the same for both: "joined area: UDF
    transpilation (3): #1, #2, #3" next to "joined backport (1): #4".
    """
    areas = {
        f"area: {area['name']}"
        for area in (pr.areas_of_interest or [])
        if isinstance(area, dict) and area.get("name")
    }
    return set(pr.queues or []) | areas


class Command(BaseCommand):
    help = (
        "Recompute the dashboard queues (Backports, Mentioned, New Contributor, ...) "
        "and the areas of interest of every open PR under the current routing rules"
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--project",
            help="Limit to one project, as owner/repo. Default is every enabled project.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Say which PRs would join or leave which queue; write nothing.",
        )
        parser.add_argument(
            "--offline",
            action="store_true",
            help=(
                "Make no forge reads: rows with no stored base branch are routed on "
                "their text alone, and an unknown default branch falls back to "
                "master/main/trunk."
            ),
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
        offline = bool(options.get("offline"))

        total_seen = total_moved = 0
        for pc in configs:
            seen, moved = self._relabel(pc, operator_config, dry_run=dry_run, offline=offline)
            total_seen += seen
            total_moved += moved

        verb = "would move" if dry_run else "moved"
        self.stdout.write(f"Done: {total_moved} of {total_seen} open PR(s) {verb}.")

    def _relabel(
        self,
        pc: ProjectConfig,
        operator_config: OperatorConfig,
        *,
        dry_run: bool,
        offline: bool,
    ) -> tuple[int, int]:
        from franktheunicorn.backends.poller import reroute_pull_request

        project = Project.objects.filter(owner=pc.owner, repo=pc.repo).first()
        if project is None or not project.enabled:
            self.stdout.write(
                f"{pc.full_name}: no enabled project row yet; the worker's poll "
                "creates it. Skipped."
            )
            return 0, 0

        prs = list(
            PullRequest.objects.filter(project=project, state="open")
            .select_related("project")
            .order_by("-number")
        )
        if not offline:
            self._fill_branches(project, pc, operator_config, prs, dry_run=dry_run)
        # One Project instance for every row, so a default branch filled in
        # above is what the routing reads.
        for pr in prs:
            pr.project = project

        operator_username = operator_config.github_username or ""
        joined: dict[str, list[int]] = {}
        left: dict[str, list[int]] = {}
        moved = 0
        for pr in prs:
            before = _memberships(pr)
            if not reroute_pull_request(pr, operator_username, pc, save=not dry_run):
                continue
            moved += 1
            after = _memberships(pr)
            for queue in sorted(after - before):
                joined.setdefault(queue, []).append(pr.number)
            for queue in sorted(before - after):
                left.setdefault(queue, []).append(pr.number)

        would = "would " if dry_run else ""
        default = project.default_branch or "unknown (master/main/trunk assumed)"
        self.stdout.write(
            f"{pc.full_name}: {len(prs)} open PR(s), {moved} {would}move; default branch {default}"
        )
        verbs = ("would join", "would leave") if dry_run else ("joined", "left")
        for verb, moves in zip(verbs, (joined, left), strict=True):
            for queue, numbers in sorted(moves.items()):
                shown = ", ".join(f"#{n}" for n in numbers[:_LIST_LIMIT])
                more = " ..." if len(numbers) > _LIST_LIMIT else ""
                self.stdout.write(f"  {verb} {queue} ({len(numbers)}): {shown}{more}")
        unknown = Counter(pr.base_branch or "" for pr in prs)[""]
        if unknown:
            self.stdout.write(
                f"  {unknown} PR(s) have no stored base branch and were routed on text alone"
                + ("" if offline else " (the forge read failed or did not say)")
            )
        return len(prs), moved

    def _fill_branches(
        self,
        project: Project,
        pc: ProjectConfig,
        operator_config: OperatorConfig,
        prs: list[PullRequest],
        *,
        dry_run: bool,
    ) -> None:
        """Read base branches the rows lack, and the project's default branch."""
        missing = [pr for pr in prs if not pr.base_branch]
        if not missing and (project.default_branch or not prs):
            return
        from franktheunicorn.worker.commands import _forge_client_for

        client = _forge_client_for(pc, operator_config)
        if client is None:
            self.stderr.write(
                f"{pc.full_name}: no forge client could be built; base branches not read."
            )
            return
        try:
            for pr in missing:
                self._read_branches(client, project, pr, dry_run=dry_run)
            if not project.default_branch and prs:
                self._read_branches(client, project, prs[0], dry_run=dry_run)
        finally:
            close = getattr(client, "close", None)
            if callable(close):
                close()

    def _read_branches(
        self, client: ForgeClient, project: Project, pr: PullRequest, *, dry_run: bool
    ) -> None:
        from franktheunicorn.backends.poller import note_default_branch

        try:
            detail = client.get_pull_request(project.owner, project.repo, pr.number)
        except Exception as exc:
            self.stderr.write(f"  #{pr.number}: could not read the PR ({exc}).")
            return
        base = detail.get("base")
        ref = str(base.get("ref") or "") if isinstance(base, dict) else ""
        if ref and not pr.base_branch:
            pr.base_branch = ref
            if not dry_run:
                PullRequest.objects.filter(pk=pr.pk).update(base_branch=ref)
        if dry_run:
            repo = base.get("repo") if isinstance(base, dict) else None
            default = repo.get("default_branch") if isinstance(repo, dict) else None
            if isinstance(default, str) and default:
                project.default_branch = default
        else:
            note_default_branch(project, detail)
