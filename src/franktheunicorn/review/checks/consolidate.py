"""What the checks' findings for one PR become once they have all been judged.

Measured on the first Spark PRs re-reviewed with candidate-first checks
(2026-12-01): ten checks out of twenty-five each posted the same point about
the same two lines of one file ("buildKeys that are not plain attributes are
not remapped"), every finding came back ``important`` at 0.8-1.0 confidence,
and narrow checks drafted comments outside their topic (a config-docs finding
about subquery types). Each check reads the PR on its own, so none of that is
visible to any one of them; it has to be settled across them, deterministically,
after the judge:

- **topic** — a narrow check's finding must mention its own subject;
- **hedges** — a comment that only wonders ("I'm not sure if ...", "We should
  ensure ...") is at most a nit, whatever severity the model or judge gave;
- **one point per spot** — a finding about the same lines as one already kept
  (by the main review or a check ahead of it) and saying much the same thing is
  dropped, and no spot carries more than :data:`MAX_PER_REGION` check findings;
- **a cap** — at most :data:`MAX_CHECK_FINDINGS` per PR, best first.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass

from franktheunicorn.review.backends.base import ReviewFinding, _is_affirmation_body
from franktheunicorn.review.dedup import same_point

logger = logging.getLogger(__name__)

#: Most check findings one PR's run persists.
MAX_CHECK_FINDINGS = 6
#: Most check findings about one spot (same file, within REGION_LINES).
MAX_PER_REGION = 2
REGION_LINES = 5

_SEVERITY_RANK = {"critical": 3, "important": 2, "nit": 1, "informational": 0}

#: What a narrow check's finding has to talk about to be that check's finding.
TOPICS: dict[str, re.Pattern[str]] = {
    "config-docs": re.compile(
        r"\b(conf|config|configuration|setting|flag|default|documented|docs?|"
        r"documentation|migration|release note|spark\.\w)",
        re.I,
    ),
    "error-framework": re.compile(
        r"\b(error|exception|throw|condition|sqlstate|SparkThrowable|_LEGACY_ERROR|"
        r"message parameter)",
        re.I,
    ),
    "observability": re.compile(
        r"\b(metric|log|logging|logged|UI|event|listener|trace|tracing|counter|"
        r"status|progress|monitor)",
        re.I,
    ),
    "platform": re.compile(
        r"\b(windows|mac|macos|linux|posix|os\b|operating system|path separator|"
        r"jdk|jvm|java \d+|python 3\.\d+|arch|aarch64|arm64|x86|locale|encoding|"
        r"case-insensitive|filesystem|line ending)",
        re.I,
    ),
    "performance": re.compile(
        r"(\bcost|\bslow|per[- ](row|batch|task|record|call|request|query|element|iteration)|"
        r"\balloc|\bGC\b|garbage|\bmemory|overhead|quadratic|hot path|latency|\bcopies|"
        r"\bcopy|throughput|\bcache|expensive|O\(n|\bloop|startup|round trip|Nagle|buffer)",
        re.I,
    ),
    "concurrency": re.compile(
        r"(thread|\brace|\block|concurren|synchron|atomic|volatile|interleav|deadlock|"
        r"\bmutex|visib|happens-before|parallel|async|callback|executor service)",
        re.I,
    ),
    "compat": re.compile(
        r"(restart|checkpoint|existing|upgrad|previous|\bold\b|legacy|backward|compat|"
        r"migrat|default|version|client|caller|user code|persist|serializ|breaking|behavior change)",
        re.I,
    ),
    "test-pinning": re.compile(
        r"(\btest|assert|suite|regress|\bcheck(s|ed)? (that|whether))", re.I
    ),
    "coverage": re.compile(r"(\btest|assert|suite|regress|covera|exercis|verif)", re.I),
    "test-runtime": re.compile(
        r"(runtime|\bslow|\bfast|second|minute|\b\d+\s?(ms|s|sec|min)\b|time|sleep|\bwait|"
        r"partition|shuffle|\brows?\b|\brecords?\b|size|large|small|count|threshold|repeat|"
        r"iteration|\btasks?\b|cost|\bCI\b|context|session|restart|order|matrix|subclass|"
        r"speed|state store|harness)",
        re.I,
    ),
    "build-wiring": re.compile(
        r"\b(build|maven|sbt|pom|module|dependency|classpath|ci|workflow|test "
        r"suite|registered|packag|shad|profile|artifact)",
        re.I,
    ),
}

#: A comment that only wonders: it asks the author to check something the
#: reviewer did not. Useful as a nit, never as a blocker.
_HEDGE_RE = re.compile(
    r"^\s*(I'?m not (sure|100% sure|certain)|I wonder|Are we (sure|certain)|"
    r"We should (ensure|verify|confirm|double-check|make sure|consider)|"
    r"Should we (ensure|verify|confirm|double-check|make sure|consider|also)|"
    r"It might be worth|It may be worth|Could we (also )?(verify|confirm|double-check)|"
    r"Is it possible that|Have we considered)",
    re.I,
)


#: A test check describing a test that already does its job: "The X test
#: covers this by asserting ...", "... asserts `dfsCalls` stays constant,
#: pinning the memoization". The general praise filter misses these because
#: they say what *would* go wrong ("would fail if the cached values were wrong").
_TEST_AFFIRMATION_RE = re.compile(
    r"\b(covers? (this|that|it)|is covered by|already (covers|tests|asserts|pins|checks)"
    r"|(specifically |explicitly |directly )?(asserts|verifies|pins)\b.*\b(which|so it) would"
    r"|would (fail|catch (it|this|that|a regression))\b"
    r"|pinning the)",
    re.I,
)
#: ... unless it also doubts the test.
_TEST_DOUBT_RE = re.compile(
    r"\?|\b(but|however|only|not|n't|never|missing|without|instead|unless|weak|loose)\b",
    re.I,
)
_TEST_CHECKS = frozenset({"test-pinning", "coverage"})


def is_praise(check_name: str, body: str) -> bool:
    """A finding that only confirms the change (or its test) is right."""
    if _is_affirmation_body(body):
        return True
    prose = re.sub(r"`[^`]*`", "", body)  # a test named "... do not ..." is not doubt
    return (
        check_name in _TEST_CHECKS
        and bool(_TEST_AFFIRMATION_RE.search(prose))
        and not _TEST_DOUBT_RE.search(prose)
    )


@dataclass
class _Kept:
    file_path: str
    line: int
    body: str
    from_check: bool


def is_hedge(body: str) -> bool:
    return bool(_HEDGE_RE.search(body))


def off_topic(check_name: str, finding: ReviewFinding) -> bool:
    if check_name == "test-runtime" and finding.file_path:
        # Its subject is tests CI runs. Live on Spark it also commented on the
        # source a PR changed, and on benchmarks, which CI never runs.
        from franktheunicorn.review.checks.test_runtime import is_ci_test_path

        if not is_ci_test_path(finding.file_path):
            return True
    topic = TOPICS.get(check_name)
    return topic is not None and not topic.search(finding.body)


def _same_spot(a: _Kept, file_path: str, line: int) -> bool:
    return a.file_path == file_path and abs(a.line - line) <= REGION_LINES


def consolidate(
    groups: list[tuple[str, list[ReviewFinding]]],
    existing: Sequence[tuple[str, int | None, str]] = (),
    *,
    pr_number: int = 0,
) -> list[list[ReviewFinding]]:
    """Settle the judged findings of every check; one output list per input group.

    *groups* is ``(check_name, findings)`` in config order. *existing* is the
    ``(file_path, line, body)`` of drafts this PR already has from other sources
    (the main review), which a check finding must not repeat.
    """
    candidates: list[tuple[int, int, ReviewFinding]] = []
    off, hedged = 0, 0
    for gi, (name, findings) in enumerate(groups):
        for order, f in enumerate(findings):
            if off_topic(name, f) or is_praise(name, f.body):
                off += 1
                continue
            if is_hedge(f.body) and _SEVERITY_RANK.get(f.severity, 1) > _SEVERITY_RANK["nit"]:
                hedged += 1
                f = f.model_copy(update={"severity": "nit", "confidence": min(f.confidence, 0.5)})
            candidates.append((gi, order, f))

    # Best first: severity, then confidence, then config order (stable).
    candidates.sort(key=lambda c: (-_SEVERITY_RANK.get(c[2].severity, 1), -c[2].confidence))

    kept: list[_Kept] = [
        _Kept(path or "", line or 0, body, from_check=False) for path, line, body in existing
    ]
    out: list[list[ReviewFinding]] = [[] for _ in groups]
    total = duplicate = crowded = capped = 0
    for gi, _order, f in candidates:
        path, line = f.file_path or "", f.line_number or 0
        here = [k for k in kept if _same_spot(k, path, line)]
        # The same point is one finding: anywhere in the same file (a race on
        # one field, reported by four checks at four lines of the method), and
        # anywhere in the PR for one check repeating itself ("use a registered
        # error condition" at each of three throw sites).
        same_file = [k for k in kept if path and k.file_path == path]
        if any(same_point(k.body, f.body) for k in same_file) or any(
            same_point(prev.body, f.body) for prev in out[gi]
        ):
            duplicate += 1
            continue
        if path and sum(k.from_check for k in here) >= MAX_PER_REGION:
            crowded += 1
            continue
        if total >= MAX_CHECK_FINDINGS:
            capped += 1
            continue
        kept.append(_Kept(path, line, f.body, from_check=True))
        out[gi].append(f)
        total += 1
    if off or hedged or duplicate or crowded or capped:
        logger.debug(
            "PR #%d: check findings kept %d; dropped %d off-topic or praise, %d repeating a kept "
            "point, %d over the per-spot limit, %d over the cap; %d hedges made nits.",
            pr_number,
            total,
            off,
            duplicate,
            crowded,
            capped,
            hedged,
        )
    return out


__all__ = [
    "MAX_CHECK_FINDINGS",
    "MAX_PER_REGION",
    "TOPICS",
    "consolidate",
    "is_hedge",
    "is_praise",
    "off_topic",
]
