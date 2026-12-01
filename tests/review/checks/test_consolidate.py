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
    findings = [_f(f"Distinct `thing{i}Value` problem number {i}.", line=i * 100) for i in range(8)]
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
