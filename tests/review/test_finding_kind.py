"""Issue vs. praise: is a finding asking for a change, or saying the code is good?"""

from __future__ import annotations

import json
from io import StringIO

import pytest
from django.core.management import call_command
from django.test import Client

from franktheunicorn.core.models import OperatorAction, PullRequest, ReviewDraft
from franktheunicorn.review.backends.base import ReviewFinding, parse_llm_response
from franktheunicorn.review.checks.consolidate import (
    MAX_CHECK_FINDINGS,
    MAX_PRAISE_FINDINGS,
    consolidate,
)
from franktheunicorn.review.drafter import create_drafts_from_findings
from franktheunicorn.review.finding_kind import (
    ISSUE,
    PRAISE,
    check_name_from_sources,
    classify,
    is_bare_affirmation,
    is_praise_body,
    kind_fields,
    normalize_kind,
)
from franktheunicorn.review.judge import JudgeVerdict, _parse_batch_verdicts, apply_verdicts
from tests.factories import PullRequestFactory, ReviewDraftFactory

#: The finding that started this: filed `important` at confidence 1.0 by a check
#: asked whether the test pins the fix — and it does.
PINS_THE_FIX = (
    "If the change is reverted, test_equal_special_values_and_finite_tolerance would fail "
    "because nan != nan is true, causing the old code to return False (not equal) instead "
    "of True (equal). This confirms the test pins the fix for equality."
)


class TestClassify:
    @pytest.mark.parametrize(
        "body",
        [
            PINS_THE_FIX,
            "The guard is correct and the new test pins the regression: reverting the "
            "change makes test_foo fail.",
            "Good test: it exercises both the ANSI and non-ANSI paths with the same input.",
            "The finally block correctly releases the connection on every exit path here.",
        ],
    )
    def test_praise(self, body: str) -> None:
        assert classify(body) == (PRAISE, "heuristic")

    @pytest.mark.parametrize(
        "body",
        [
            "Why do we need this?",
            "Looks good but could leak on the failure path.",
            "This correctly handles the null case, but misses the empty one.",
            "nit: inline this.",
            "Should we target 4.3 instead?",
            "This would fail on Windows because of the path separator.",
            "The new test does not correctly exercise the ANSI-off path.",
            "Reverting the guard keeps every test green, so the test does not pin the change.",
            "This change is not well tested on the connect path.",
            "The assertion only verifies that Catalyst is preferred; it would not catch it.",
        ],
    )
    def test_issue(self, body: str) -> None:
        assert classify(body)[0] == ISSUE
        assert classify(body, check_name="test-pinning")[0] == ISSUE

    def test_code_is_not_doubt(self) -> None:
        # A test *named* "... does not leak" is not the reviewer doubting anything.
        body = "The `test_does_not_leak_when_cancelled` test pins the fix for the cancel path."
        assert is_praise_body(body)

    def test_would_fail_needs_a_counterfactual_and_a_test_check(self) -> None:
        body = "Reverting the change makes the suite red: test_x would fail on the old code."
        assert is_praise_body(body, check_name="test-pinning")
        assert not is_praise_body("test_x would fail on JDK 21.", check_name="test-pinning")

    def test_model_praise_is_trusted_model_issue_is_not(self) -> None:
        assert classify("Anything at all.", model_kind="praise") == (PRAISE, "model")
        assert classify(PINS_THE_FIX, model_kind="issue") == (PRAISE, "heuristic")

    def test_normalize_kind(self) -> None:
        assert normalize_kind("Praise") == PRAISE
        assert normalize_kind("needs_change") == ISSUE
        assert normalize_kind("") == ""
        assert normalize_kind(3) == ""

    def test_bare_affirmation(self) -> None:
        assert is_bare_affirmation("This looks solid.")
        assert not is_bare_affirmation(PINS_THE_FIX)

    def test_kind_fields_lower_praise_and_remember(self) -> None:
        assert kind_fields(PINS_THE_FIX, "important") == {
            "kind": PRAISE,
            "kind_source": "heuristic",
            "severity": "informational",
            "severity_before_praise": "important",
        }
        assert kind_fields("This may overflow.", "important")["severity"] == "important"

    def test_check_name_from_sources(self) -> None:
        assert check_name_from_sources(["openai/x", "check:test-pinning"]) == "test-pinning"
        assert check_name_from_sources(["agent"]) == ""
        assert check_name_from_sources(None) == ""


class TestParse:
    def test_reasoned_praise_is_kept_bare_praise_is_dropped(self) -> None:
        data = [
            {"file_path": "a.py", "title": "LGTM", "body": "This looks solid.", "severity": "nit"},
            {"file_path": "b.py", "title": "Pins", "body": PINS_THE_FIX, "severity": "important"},
        ]
        findings = parse_llm_response(json.dumps(data))
        assert [f.file_path for f in findings] == ["b.py"]

    def test_kind_round_trips(self) -> None:
        data = [{"file_path": "a.py", "body": "Nice careful edge case work.", "kind": "praise"}]
        assert parse_llm_response(json.dumps(data))[0].kind == "praise"


def _f(body: str, line: int = 10, path: str = "A.scala", kind: str = "issue") -> ReviewFinding:
    return ReviewFinding(
        file_path=path,
        line_number=line,
        title="x",
        body=body,
        severity="important",
        confidence=0.9,
        kind=kind,
    )


class TestConsolidate:
    def test_praise_is_kept_apart_and_lowered(self) -> None:
        out = consolidate(
            [
                ("test-pinning", [_f(PINS_THE_FIX)]),
                ("correctness", [_f("`estimatedBytes` overflows past Long.MaxValue.", line=90)]),
            ]
        )
        assert out[0][0].kind == PRAISE
        assert out[0][0].severity == "informational"
        assert out[1][0].kind == ISSUE

    def test_praise_never_takes_an_issue_slot(self) -> None:
        bodies = [
            "`estimatedBytes` overflows past Long.MaxValue and bypasses the guard.",
            "The executor lock is released before `pending.clear()` runs.",
            "A null `partitionSpec` reaches `toLowerCase` and throws.",
            "The retry loop sleeps on the RPC thread and stalls heartbeats.",
            "`Timestamp` parsing drops the zone offset for negative years.",
            "Closing the reader twice double-frees the Arrow buffer.",
        ]
        assert len(bodies) == MAX_CHECK_FINDINGS
        issues = [_f(b, line=i * 50, path=f"F{i}.scala") for i, b in enumerate(bodies)]
        praise_bodies = [
            "Nice careful handling of the empty partition case here.",
            "Good test: it pins the regression on the ANSI path.",
            "The new guard is correct for the streaming source.",
            "Well done keeping the legacy config key working.",
            "Thanks for documenting the retry semantics so precisely.",
        ]
        praise = [_f(b, line=i, path=f"P{i}.scala") for i, b in enumerate(praise_bodies)]
        out = consolidate([("correctness", issues), ("design", praise)])
        assert len(out[0]) == MAX_CHECK_FINDINGS
        assert len(out[1]) == MAX_PRAISE_FINDINGS
        assert all(f.kind == PRAISE for f in out[1])


class TestJudge:
    def test_batch_verdict_carries_kind(self) -> None:
        raw = json.dumps([{"index": 0, "keep": True, "kind": "praise"}])
        verdicts = _parse_batch_verdicts(raw, 1)
        assert verdicts is not None
        assert verdicts[0].kind == PRAISE

    def test_apply_verdicts_sets_kind(self) -> None:
        kept, _ = apply_verdicts([_f("Good guard.")], [JudgeVerdict(keep=True, kind=PRAISE)])
        assert kept[0].kind == PRAISE

    def test_criteria_keep_specific_praise(self) -> None:
        from franktheunicorn.review.judge import _BATCH_SYSTEM

        assert '"kind": "praise"' in _BATCH_SYSTEM


@pytest.mark.django_db
class TestPersisted:
    def test_drafter_files_praise_apart(self, db_pr: PullRequest) -> None:
        findings = [
            ReviewFinding(file_path="a.py", line_number=3, body=PINS_THE_FIX, severity="important"),
            ReviewFinding(file_path="a.py", line_number=40, body="This may overflow on 2^31."),
        ]
        drafts = create_drafts_from_findings(db_pr, findings, source="agent", project=None)
        by_line = {d.line_number: d for d in drafts}
        assert by_line[3].kind == PRAISE
        assert by_line[3].severity == "informational"
        assert by_line[3].severity_before_praise == "important"
        assert by_line[40].kind == ISSUE

    def test_praise_is_not_a_line_finding(self, db_pr: PullRequest) -> None:
        ReviewDraftFactory(pull_request=db_pr, kind="praise", line_number=4)
        issue = ReviewDraftFactory(pull_request=db_pr, kind="issue", line_number=5)
        assert list(ReviewDraft.objects.filter(ReviewDraft.line_finding_q())) == [issue]

    def test_set_kind_round_trips_severity(self, db_pr: PullRequest) -> None:
        d = ReviewDraftFactory(pull_request=db_pr, severity="critical")
        d.set_kind(PRAISE, "operator")
        assert (d.kind, d.severity, d.severity_before_praise) == (
            PRAISE,
            "informational",
            "critical",
        )
        d.set_kind(ISSUE, "operator")
        assert (d.kind, d.severity, d.severity_before_praise) == (ISSUE, "critical", "")


@pytest.mark.django_db
class TestDashboard:
    def test_pr_detail_lists_praise_apart(self, client: Client, db_pr: PullRequest) -> None:
        ReviewDraftFactory(pull_request=db_pr, kind="praise", comment_body="Pins the fix nicely.")
        ReviewDraftFactory(pull_request=db_pr, comment_body="This leaks the handle.")
        html = client.get(f"/pr/{db_pr.pk}/").content.decode()
        assert "Looks Good (1)" in html
        section = html.index("data-praise-section")
        # The agent-run summary above also quotes bodies; the cards are the last mention.
        assert html.rindex("This leaks the handle.") < section < html.rindex("Pins the fix nicely.")

    def test_reclassify(self, client: Client, db_pr: PullRequest) -> None:
        d = ReviewDraftFactory(pull_request=db_pr, severity="important")
        resp = client.post(f"/draft/{d.pk}/reclassify/", {"kind": "praise"})
        assert resp.status_code == 200
        d.refresh_from_db()
        assert (d.kind, d.kind_source, d.severity) == (PRAISE, "operator", "informational")
        action = OperatorAction.objects.get(review_draft=d)
        assert action.action_type == "reclassify_draft"
        assert client.post(f"/draft/{d.pk}/reclassify/", {"kind": "meh"}).status_code == 400


@pytest.mark.django_db
class TestClassifyFindingsCommand:
    def _run(self, *args: str) -> str:
        out = StringIO()
        call_command("classify_findings", *args, stdout=out)
        return out.getvalue()

    def test_reclassifies_open_prs_only(self, db_pr: PullRequest) -> None:
        live = ReviewDraftFactory(
            pull_request=db_pr, comment_body=PINS_THE_FIX, severity="important"
        )
        issue = ReviewDraftFactory(pull_request=db_pr, comment_body="This may overflow on 2^31.")
        closed_pr = PullRequestFactory(project=db_pr.project, state="closed")
        closed = ReviewDraftFactory(pull_request=closed_pr, comment_body=PINS_THE_FIX)
        out = self._run()
        assert "issue -> praise: 1" in out
        live.refresh_from_db()
        issue.refresh_from_db()
        closed.refresh_from_db()
        assert (live.kind, live.severity, live.severity_before_praise) == (
            PRAISE,
            "informational",
            "important",
        )
        assert issue.kind == ISSUE
        assert closed.kind == ISSUE

    def test_dry_run_writes_nothing(self, db_pr: PullRequest) -> None:
        d = ReviewDraftFactory(pull_request=db_pr, comment_body=PINS_THE_FIX)
        out = self._run("--dry-run")
        assert "Would change" in out
        d.refresh_from_db()
        assert d.kind == ISSUE

    def test_leaves_operator_calls_and_non_findings(self, db_pr: PullRequest) -> None:
        op = ReviewDraftFactory(
            pull_request=db_pr, comment_body=PINS_THE_FIX, kind_source="operator"
        )
        shep = ReviewDraftFactory(
            pull_request=db_pr, comment_body=PINS_THE_FIX, sources=["shepherding"]
        )
        self._run()
        op.refresh_from_db()
        shep.refresh_from_db()
        assert op.kind == ISSUE
        assert shep.kind == ISSUE

    def test_flips_back_a_stale_heuristic_praise(self, db_pr: PullRequest) -> None:
        d = ReviewDraftFactory(
            pull_request=db_pr,
            comment_body="This leaks the file handle on the error path.",
            kind="praise",
            kind_source="heuristic",
            severity="informational",
            severity_before_praise="important",
        )
        self._run()
        d.refresh_from_db()
        assert (d.kind, d.severity) == (ISSUE, "important")

    def test_include_closed_and_project_filter(self, db_pr: PullRequest) -> None:
        closed_pr = PullRequestFactory(project=db_pr.project, state="merged")
        d = ReviewDraftFactory(pull_request=closed_pr, comment_body=PINS_THE_FIX)
        self._run("--include-closed", "--project", db_pr.project.full_name)
        d.refresh_from_db()
        assert d.kind == PRAISE
