"""Finding precision — which reviewers and checks are worth their noise.

Two measures, side by side, per source (each LLM backend, each ``check:<name>``,
each agent CLI), category, severity tier and review round:

- **Ruled precision**: of the findings the operator ruled on in the queue,
  the share kept (approved, edited or posted) rather than rejected or recalled.
  Free, but not blind: the operator saw the source and the confidence, and a
  finding nobody got to is not in it.
- **Blind precision**: of a random sample audited on the audit page — the
  finding's text and code only, no source, severity, confidence or status —
  the share called a real problem. Slower, and the one to trust. It also
  reaches the findings the queue never shows: ones the round policy held back
  (is the hold throwing away real catches?) and ones a later round called
  fixed.

Read-only apart from recording an audit verdict. Nothing here changes what is
filed; a source the report marks as a candidate to cut is cut by editing
``llm_checks`` or the backend list, which is the operator's call.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from franktheunicorn.core.models import Project, ReviewDraft

#: A row needs this many verdicts before its precision is called low.
MIN_VERDICTS = 10
#: Below this, with enough verdicts, a row is flagged as a candidate to cut.
LOW_PRECISION = 0.4

_KEPT = frozenset({"accepted", "edited", "posted"})
_REJECTED = frozenset({"rejected", "recalled"})
_TIER_NAMES = {"B": "B — blocker (critical)", "M": "M — major (important)", "L": "L — low"}


@dataclass
class PrecisionRow:
    key: str
    filed: int = 0
    kept: int = 0
    rejected: int = 0
    pending: int = 0
    held: int = 0
    fixed: int = 0
    blind_real: int = 0
    blind_not_real: int = 0
    blind_unsure: int = 0

    @property
    def ruled(self) -> int:
        return self.kept + self.rejected

    @property
    def precision(self) -> float | None:
        return self.kept / self.ruled if self.ruled else None

    @property
    def blind(self) -> int:
        return self.blind_real + self.blind_not_real

    @property
    def blind_precision(self) -> float | None:
        return self.blind_real / self.blind if self.blind else None

    @property
    def precision_pct(self) -> str:
        return "—" if self.precision is None else f"{self.precision:.0%}"

    @property
    def blind_pct(self) -> str:
        return "—" if self.blind_precision is None else f"{self.blind_precision:.0%}"

    @property
    def low(self) -> bool:
        """Enough verdicts, and most of them say no. Blind wins when there is enough of it."""
        if self.blind >= MIN_VERDICTS:
            return (self.blind_precision or 0.0) < LOW_PRECISION
        return self.ruled >= MIN_VERDICTS and (self.precision or 0.0) < LOW_PRECISION


@dataclass
class Disagreement:
    """A finding where the queue ruling and the blind verdict point opposite ways."""

    draft: ReviewDraft
    ruling: str
    verdict: str


@dataclass
class PrecisionReport:
    total: PrecisionRow
    by_source: list[PrecisionRow]
    by_category: list[PrecisionRow]
    by_tier: list[PrecisionRow]
    by_round: list[PrecisionRow]
    #: Held back by the round policy / of those, later approved by the operator.
    held: PrecisionRow = field(default_factory=lambda: PrecisionRow("held"))
    held_released: int = 0
    #: The follow-up read: how many it resolved, and how many the operator reopened.
    followup_fixed: int = 0
    followup_declined: int = 0
    followup_reopened: int = 0
    disagreements: list[Disagreement] = field(default_factory=list)
    audited: int = 0
    unaudited: int = 0


def _is_finding(draft: ReviewDraft) -> bool:
    return draft.backend_used != "auto-conflict" and "shepherding" not in (draft.sources or [])


def _base_queryset(project: Project | None, days: int | None):  # type: ignore[no-untyped-def]
    from django.utils import timezone

    from franktheunicorn.core.models import ReviewDraft

    qs = ReviewDraft.objects.exclude(backend_used="auto-conflict")
    if project is not None:
        qs = qs.filter(pull_request__project=project)
    if days:
        qs = qs.filter(created_at__gte=timezone.now() - timedelta(days=days))
    return qs


def _count(row: PrecisionRow, draft: ReviewDraft, verdict: str) -> None:
    row.filed += 1
    held = bool(draft.held_reason) and draft.is_auto_suppressed
    if draft.status in _KEPT:
        row.kept += 1
    elif draft.status in _REJECTED:
        row.rejected += 1
    elif held:
        row.held += 1
    else:
        row.pending += 1
    if draft.resolution == "fixed":
        row.fixed += 1
    if verdict == "real":
        row.blind_real += 1
    elif verdict == "not-real":
        row.blind_not_real += 1
    elif verdict == "unsure":
        row.blind_unsure += 1


def _round_key(draft: ReviewDraft) -> str:
    if draft.found_round is None:
        return "before rounds"
    return f"round {draft.found_round}" if draft.found_round < 4 else "round 4+"


def build_report(project: Project | None = None, days: int | None = 90) -> PrecisionReport:
    """Everything the precision page shows, in one pass over the findings."""
    sources: dict[str, PrecisionRow] = {}
    categories: dict[str, PrecisionRow] = {}
    tiers: dict[str, PrecisionRow] = {}
    rounds: dict[str, PrecisionRow] = {}
    report = PrecisionReport(PrecisionRow("all findings"), [], [], [], [])

    def bump(table: dict[str, PrecisionRow], key: str, draft: ReviewDraft, verdict: str) -> None:
        _count(table.setdefault(key, PrecisionRow(key)), draft, verdict)

    for draft in _base_queryset(project, days).select_related("audit", "pull_request").iterator():
        if not _is_finding(draft):
            continue
        audit = getattr(draft, "audit", None)
        verdict = audit.verdict if audit is not None else ""
        _count(report.total, draft, verdict)
        # A finding two backends both raised counts for both.
        for source in dict.fromkeys(draft.sources or [draft.backend_used or "unknown"]):
            bump(sources, str(source) or "unknown", draft, verdict)
        bump(categories, draft.category or "other", draft, verdict)
        tier = draft.finding_ref[:1] if draft.finding_ref[:1] in _TIER_NAMES else ""
        if not tier:
            from franktheunicorn.review.rounds import tier_letter

            tier = tier_letter(draft.severity)
        bump(tiers, _TIER_NAMES[tier], draft, verdict)
        bump(rounds, _round_key(draft), draft, verdict)

        if draft.held_reason:
            _count(report.held, draft, verdict)
            if draft.status in _KEPT:
                report.held_released += 1
        if draft.resolution == "fixed":
            report.followup_fixed += 1
        elif draft.resolution == "declined":
            report.followup_declined += 1
        if draft.resolution_by_operator:
            report.followup_reopened += 1
        if audit is not None:
            report.audited += 1
            if (draft.status in _KEPT and verdict == "not-real") or (
                draft.status in _REJECTED and verdict == "real"
            ):
                report.disagreements.append(Disagreement(draft, draft.status, verdict))
        else:
            report.unaudited += 1

    def ordered(table: dict[str, PrecisionRow]) -> list[PrecisionRow]:
        return sorted(table.values(), key=lambda r: (-r.filed, r.key))

    report.by_source = ordered(sources)
    report.by_category = ordered(categories)
    report.by_tier = sorted(tiers.values(), key=lambda r: "BML".index(r.key[0]))
    report.by_round = sorted(rounds.values(), key=lambda r: (r.key == "before rounds", r.key))
    report.disagreements = report.disagreements[:50]
    return report


def next_to_audit(project: Project | None = None, days: int | None = 90) -> ReviewDraft | None:
    """A random finding nobody has audited — any status, held and fixed ones included.

    Random on purpose: a sample chosen by source or by status measures the
    choosing. Shepherd replies and the rebase marker are not findings.
    """
    qs = _base_queryset(project, days).filter(audit__isnull=True).select_related("pull_request")
    for draft in qs.order_by("?")[:20]:
        if _is_finding(draft):
            return draft  # type: ignore[no-any-return]
    return None


def record_audit(draft: ReviewDraft, verdict: str, note: str = "") -> bool:
    """Store the blind verdict. False for a verdict that is not one."""
    from franktheunicorn.core.models import FindingAudit

    if verdict not in {v for v, _ in FindingAudit.VERDICT_CHOICES}:
        return False
    FindingAudit.objects.update_or_create(
        draft=draft, defaults={"verdict": verdict, "note": note[:2000]}
    )
    return True
