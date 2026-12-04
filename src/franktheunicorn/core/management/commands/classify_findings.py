"""Classify existing review findings on live PRs as issue or praise.

New findings are classified as they are drafted (review/finding_kind.py). This
is for the drafts filed before that existed, which all defaulted to ``issue`` —
so a confirmation like "this confirms the test pins the fix" still sits among
the findings at ``important``.

Only open PRs by default: a closed PR's drafts are history nobody reads. Writes
unless ``--dry-run``; everything it changes is one button press to undo on the
PR page ("Actually needs a change" restores the old severity, which is kept in
``severity_before_praise``). It never touches a draft the operator classified,
and it leaves alone drafts that are not review findings at all (shepherding
replies, the auto-conflict rebase notice).
"""

from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from franktheunicorn.core.models import Project, ReviewDraft
from franktheunicorn.review.finding_kind import (
    SOURCE_HEURISTIC,
    SOURCE_OPERATOR,
    check_name_from_sources,
    classify,
)

if TYPE_CHECKING:
    from django.core.management.base import CommandParser

#: Drafts that are not review findings: replies to reviewers and notices.
_NOT_FINDINGS = frozenset({"shepherding", "auto-conflict"})

_PREVIEW_CHARS = 110


class Command(BaseCommand):
    help = "Classify existing review findings on open PRs as needs-change (issue) or praise"

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report what would change and write nothing.",
        )
        parser.add_argument(
            "--project",
            help="Limit to one project, as owner/repo. Default is every project.",
        )
        parser.add_argument(
            "--include-closed",
            action="store_true",
            help="Also classify drafts on closed and merged PRs.",
        )
        parser.add_argument(
            "--show",
            type=int,
            default=10,
            help="How many reclassified findings to print as examples (default 10; 0 for none).",
        )

    def handle(self, *args: object, **options: object) -> None:
        dry_run = bool(options["dry_run"])
        show = int(options["show"])  # type: ignore[call-overload]

        drafts = ReviewDraft.objects.select_related("pull_request__project").exclude(
            kind_source=SOURCE_OPERATOR
        )
        if not options["include_closed"]:
            drafts = drafts.filter(pull_request__state="open")
        project_name = options.get("project")
        if project_name:
            owner, _, repo = str(project_name).partition("/")
            if not Project.objects.filter(owner=owner, repo=repo).exists():
                raise CommandError(f"No project {project_name!r}.")
            drafts = drafts.filter(pull_request__project__owner=owner)
            drafts = drafts.filter(pull_request__project__repo=repo)

        counts: Counter[str] = Counter()
        examples: list[str] = []
        with transaction.atomic():
            # A list, not .iterator(): SQLite and writes mid-cursor do not mix.
            for draft in list(drafts.order_by("pk")):
                sources = draft.sources if isinstance(draft.sources, list) else []
                if _NOT_FINDINGS.intersection(sources) or draft.backend_used in _NOT_FINDINGS:
                    counts["skipped (not a review finding)"] += 1
                    continue
                if draft.kind_source and draft.kind_source != SOURCE_HEURISTIC:
                    # A model said praise when it was drafted; that stands.
                    counts[f"kept ({draft.kind_source}: {draft.kind})"] += 1
                    continue
                body = draft.edited_body or draft.comment_body
                kind, source = classify(body, check_name=check_name_from_sources(sources))
                before = (draft.kind, draft.severity)
                changed = draft.set_kind(kind, source)
                if draft.kind == before[0]:
                    counts[f"unchanged ({kind})"] += 1
                else:
                    counts[f"{before[0]} -> {kind}"] += 1
                    if len(examples) < show:
                        examples.append(_describe(draft, before))
                if changed and not dry_run:
                    draft.save(update_fields=[*changed, "updated_at"])
            if dry_run:
                transaction.set_rollback(True)

        verb = "Would change" if dry_run else "Changed"
        total = sum(counts.values())
        self.stdout.write(f"Looked at {total} draft(s){' (dry run)' if dry_run else ''}.")
        for label, n in sorted(counts.items()):
            self.stdout.write(f"  {label}: {n}")
        if examples:
            self.stdout.write(f"{verb}, for example:")
            for line in examples:
                self.stdout.write(f"  {line}")


def _describe(draft: ReviewDraft, before: tuple[str, str]) -> str:
    pr = draft.pull_request
    where = draft.file_path or "(no file)"
    if draft.line_number:
        where += f":{draft.line_number}"
    body = " ".join((draft.edited_body or draft.comment_body).split())
    if len(body) > _PREVIEW_CHARS:
        body = body[: _PREVIEW_CHARS - 1] + "…"
    return (
        f"#{draft.pk} {pr.project.full_name}#{pr.number} {where} "
        f"[{before[0]}/{before[1]} -> {draft.kind}/{draft.severity}] {body}"
    )
