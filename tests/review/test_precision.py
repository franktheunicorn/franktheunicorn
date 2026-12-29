"""Tests for the finding-precision report and the blind audit sample."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from django.utils import timezone

from franktheunicorn.core.models import FindingAudit, ReviewDraft
from franktheunicorn.review.precision import (
    MIN_VERDICTS,
    PrecisionRow,
    build_report,
    next_to_audit,
    record_audit,
)
from tests.factories import ProjectFactory, PullRequestFactory, ReviewDraftFactory


def _draft(status: str = "pending", source: str = "check:design", **kw: Any) -> ReviewDraft:
    draft: ReviewDraft = ReviewDraftFactory(
        status=status, sources=[source], backend_used=source, **kw
    )
    return draft


class TestRow:
    def test_precision_needs_rulings(self) -> None:
        row = PrecisionRow("x", filed=5, pending=5)
        assert row.precision is None
        assert row.precision_pct == "—"
        assert row.low is False

    def test_low_needs_enough_verdicts(self) -> None:
        assert PrecisionRow("x", kept=1, rejected=MIN_VERDICTS - 2).low is False
        assert PrecisionRow("x", kept=1, rejected=MIN_VERDICTS - 1).low is True
        assert PrecisionRow("x", kept=MIN_VERDICTS, rejected=1).low is False

    def test_enough_blind_verdicts_overrule_the_queue(self) -> None:
        # Mostly rejected in the queue, but the blind read says the findings were right.
        row = PrecisionRow("x", kept=1, rejected=20, blind_real=9, blind_not_real=1)
        assert row.blind_pct == "90%"
        assert row.low is False


@pytest.mark.django_db
class TestReport:
    def test_ruled_precision_per_source_and_category(self) -> None:
        for status in ("accepted", "edited", "posted"):
            _draft(status, category="correctness")
        _draft("rejected", category="correctness")
        _draft("recalled", category="style")
        _draft("pending", source="check:coverage", category="test")
        report = build_report()
        by_source = {r.key: r for r in report.by_source}
        design = by_source["check:design"]
        assert (design.filed, design.kept, design.rejected) == (5, 3, 2)
        assert design.precision_pct == "60%"
        assert by_source["check:coverage"].pending == 1
        by_category = {r.key: r for r in report.by_category}
        assert by_category["correctness"].precision == 0.75
        assert by_category["style"].rejected == 1
        assert report.total.filed == 6

    def test_a_finding_two_sources_raised_counts_for_both(self) -> None:
        ReviewDraftFactory(status="accepted", sources=["llm:a", "check:design"])
        report = build_report()
        assert {r.key: r.kept for r in report.by_source} == {"llm:a": 1, "check:design": 1}
        assert report.total.kept == 1

    def test_the_rebase_marker_and_shepherd_replies_are_not_findings(self) -> None:
        ReviewDraftFactory(backend_used="auto-conflict", sources=["auto-conflict"])
        ReviewDraftFactory(sources=["shepherding"])
        assert build_report().total.filed == 0

    def test_rounds_tiers_held_and_followup(self) -> None:
        _draft("accepted", found_round=1, finding_ref="B1", severity="critical")
        _draft("rejected", found_round=2, finding_ref="L2")
        _draft("rejected", found_round=6, finding_ref="L3")
        _draft(found_round=2, held_reason="round-cap", is_auto_suppressed=True)
        _draft("accepted", found_round=2, held_reason="unchanged-code")
        _draft("posted", resolution="declined")
        _draft(resolution="fixed")
        _draft(resolution_by_operator=True)
        report = build_report()
        rounds = {r.key: r for r in report.by_round}
        assert rounds["round 1"].kept == 1
        assert rounds["round 2"].held == 1
        assert rounds["round 4+"].rejected == 1
        assert report.by_round[-1].key == "before rounds"
        tiers = {r.key[0]: r for r in report.by_tier}
        assert tiers["B"].kept == 1
        assert report.held.filed == 2
        assert report.held_released == 1
        assert (report.followup_fixed, report.followup_declined) == (1, 1)
        assert report.followup_reopened == 1

    def test_blind_verdicts_and_disagreements(self) -> None:
        kept_wrong = _draft("posted")
        rejected_right = _draft("rejected")
        agreed = _draft("accepted")
        held = _draft(held_reason="round-cap", is_auto_suppressed=True)
        record_audit(kept_wrong, "not-real", "the caller already checks")
        record_audit(rejected_right, "real")
        record_audit(agreed, "real")
        record_audit(held, "real")
        _draft()
        report = build_report()
        assert (report.audited, report.unaudited) == (4, 1)
        assert (report.total.blind_real, report.total.blind_not_real) == (3, 1)
        assert report.total.blind_pct == "75%"
        assert {(d.draft.pk, d.verdict) for d in report.disagreements} == {
            (kept_wrong.pk, "not-real"),
            (rejected_right.pk, "real"),
        }
        # A held finding the blind read calls real is what the hold is costing.
        assert report.held.blind_real == 1

    def test_project_and_window_filters(self) -> None:
        mine = ProjectFactory()
        _draft("accepted", pull_request=PullRequestFactory(project=mine))
        _draft("accepted")
        _draft(
            "accepted",
            pull_request=PullRequestFactory(project=mine),
            created_at=timezone.now() - timedelta(days=200),
        )
        assert build_report(mine, 90).total.filed == 1
        assert build_report(mine, None).total.filed == 2
        assert build_report(None, 90).total.filed == 2


@pytest.mark.django_db
class TestAudit:
    def test_next_skips_audited_and_non_findings(self) -> None:
        done = _draft("accepted")
        record_audit(done, "real")
        ReviewDraftFactory(backend_used="auto-conflict", sources=["auto-conflict"])
        todo = _draft("rejected")
        picked = next_to_audit()
        assert picked is not None and picked.pk == todo.pk
        record_audit(todo, "unsure")
        assert next_to_audit() is None

    def test_held_and_rejected_findings_are_in_the_sample(self) -> None:
        held = _draft(held_reason="round-cap", is_auto_suppressed=True)
        picked = next_to_audit()
        assert picked is not None and picked.pk == held.pk

    def test_an_unknown_verdict_is_refused(self) -> None:
        draft = _draft()
        assert record_audit(draft, "banana") is False
        assert not FindingAudit.objects.exists()

    def test_a_second_verdict_replaces_the_first(self) -> None:
        draft = _draft()
        record_audit(draft, "real")
        record_audit(draft, "not-real", "on reflection")
        audit = FindingAudit.objects.get(draft=draft)
        assert (audit.verdict, audit.note) == ("not-real", "on reflection")
