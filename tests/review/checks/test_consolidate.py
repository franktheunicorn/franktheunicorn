"""Settling the checks' findings across checks (checks/consolidate.py)."""

from __future__ import annotations

from franktheunicorn.review.backends.base import ReviewFinding
from franktheunicorn.review.checks.consolidate import (
    MAX_CHECK_FINDINGS,
    MAX_PER_REGION,
    consolidate,
    is_hedge,
    off_topic,
)
from franktheunicorn.review.dedup import same_point
from franktheunicorn.review.judge import is_verdict_text


def _f(
    body: str, line: int = 10, path: str = "A.scala", severity: str = "important"
) -> ReviewFinding:
    return ReviewFinding(
        file_path=path, line_number=line, title="x", body=body, severity=severity, confidence=0.9
    )


def test_ten_checks_making_one_point_leave_one() -> None:
    # PR 60604: the same remark about `buildKeys` from every check that read the hunk.
    bodies = [
        "If `buildKeys` contains expressions that aren't direct `AttributeReference`s they "
        "keep stale ids.",
        "I'm concerned that if `buildKeys` contains expressions other than "
        "`AttributeReference`, they won't be updated.",
        "The `newBuildKeys` logic uses `transform` but only handles `AttributeReference`.",
    ]
    groups = [(f"c{i}", [_f(b, line=263 + i % 2)]) for i, b in enumerate(bodies)]
    out = consolidate(groups)
    assert sum(len(x) for x in out) == 1


def test_a_spot_holds_at_most_the_per_region_limit() -> None:
    distinct = [
        "`zip` misaligns attributes when `renewed.output` is reordered.",
        "A failure in `attrMap.getOrElse` silently keeps stale ids.",
        "The recursive CTE test never exercises the `DynamicPruningSubquery` branch.",
    ]
    out = consolidate([(f"c{i}", [_f(b)]) for i, b in enumerate(distinct)])
    assert sum(len(x) for x in out) == MAX_PER_REGION


def test_the_main_review_already_said_it() -> None:
    existing = [("A.scala", 10, "The `count == 3 || count == 4` check in `isStandaloneAppDir`.")]
    out = consolidate(
        [("correctness", [_f("The check `(count == 3 || count == 4)` assumes one depth.")])],
        existing,
    )
    assert out == [[]]


def test_cap_keeps_the_most_severe() -> None:
    bodies = [
        "`estimatedBytes` overflows past Long.MaxValue and bypasses the guard.",
        "A close racing `next()` leaves the reader holding a released buffer.",
        "The executor directory leaks when `createDirs` throws halfway.",
        "Rows come back reordered once the subquery is pushed under LIMIT.",
        "Timestamps parsed without a zone shift by the session offset.",
        "Non-UTF8 file names are rejected by `isStandaloneAppDir`.",
        "Negative zero groups separately from positive zero in the sketch.",
        "Retrying the fetch re-registers the shuffle output twice.",
    ]
    findings = [_f(b, line=i * 100) for i, b in enumerate(bodies)]
    findings.append(_f("`criticalPath` loses data on retry.", line=5000, severity="critical"))
    (kept,) = consolidate([("correctness", findings)])
    assert len(kept) == MAX_CHECK_FINDINGS
    assert kept[0].severity == "critical"


def test_hedges_become_nits() -> None:
    assert is_hedge("I'm not sure if `x` covers every subquery type.")
    assert is_hedge("We should ensure the codegen path is tested too.")
    assert not is_hedge("`estimatedBytes` overflows for rows over 8 EiB, bypassing the guard.")
    (kept,) = consolidate([("coverage", [_f("We should verify that `-0.0` is handled.")])])
    assert kept[0].severity == "nit"


def test_narrow_checks_stay_on_topic() -> None:
    assert off_topic("error-framework", _f("The test calls `.next()` outside `withSQLConf`."))
    assert not off_topic("error-framework", _f("Throw a registered error condition here."))
    assert not off_topic("correctness", _f("anything"))


def test_same_point_ignores_shared_short_names() -> None:
    assert not same_point(
        "`zip` misaligns `id` when the output is reordered.",
        "A failure in `getOrElse` keeps the old `id`.",
    )


def test_verdict_text_is_not_a_comment() -> None:
    assert is_verdict_text("The comment is valid and actionable. The diff shows that X.")
    assert is_verdict_text("This concern is valid; the diff shows the guard is missing.")
    assert not is_verdict_text("The `canPush` guard misses scalar subqueries.")
    # A real comment can say what the diff shows.
    assert not is_verdict_text("The guide says X. However, the diff shows Y still happens.")


def test_a_test_check_praising_a_test_is_dropped() -> None:
    from franktheunicorn.review.checks.consolidate import is_praise

    assert is_praise(
        "test-pinning",
        "The `repeated queries do not re-traverse the graph` test specifically asserts "
        "that `dfsCalls` remains constant, pinning the memoization behaviour.",
    )
    assert is_praise(
        "test-pinning",
        "The `diamond graph` test covers this by asserting the returned sets.",
    )
    assert not is_praise(
        "test-pinning",
        "The assertion only verifies that Catalyst is preferred; it would not catch a regression.",
    )
    assert not is_praise("correctness", "The `diamond graph` test covers this.")


def test_a_check_repeating_itself_at_other_sites_is_one_finding() -> None:
    bodies = [
        "We should use a registered error condition instead of raising "
        "`UnsupportedOperationException` with an inline message here.",
        "This error path should use a registered error condition rather than a raw "
        "exception with an inline message.",
        "Let's use a registered error condition here instead of a raw exception.",
    ]
    findings = [_f(b, line=100 * i) for i, b in enumerate(bodies)]
    (kept,) = consolidate([("error-framework", findings)])
    assert len(kept) == 1


def test_one_race_reported_at_four_lines_of_a_file_is_one_finding() -> None:
    bodies = [
        "There's a race where `post_to_all` resets `self._sync_pending` before "
        "`_sync_handler_thread` runs.",
        "If several callbacks set `_sync_pending`, `post_to_all` spawns one "
        "`_sync_handler_thread` and drops the rest.",
    ]
    out = consolidate(
        [("correctness", [_f(bodies[0], line=10)]), ("concurrency", [_f(bodies[1], line=40)])]
    )
    assert sum(len(x) for x in out) == 1


def test_performance_findings_must_be_about_cost() -> None:
    assert off_topic("performance", _f("If `length` is less than 8 the offset goes negative."))
    assert not off_topic("performance", _f("`getVariant` allocates per row in this loop."))
