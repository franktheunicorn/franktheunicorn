"""Test-runtime sub-check: does a changed test cost more to run than it needs to?

Every test a PR adds runs again on every later PR that selects its module, so
a test that takes minutes where seconds would prove the same thing is paid
for by every contributor after it. Nothing else asks about this:
``performance`` is source-scoped and never sees a test file, and
``test-pinning`` / ``coverage`` ask whether the tests prove enough, not what
they cost.

The emit cases are distilled from SPARK-62997 ("Speed up slow unit tests"),
apache/spark#61533, #61534, #61377, #61378 and #61376. Each one measured a
single slow test, named the threshold it had to clear, and kept the
assertion. See docs/spark-test-runtime-review.md for the timings.

Two choices keep it quiet:

- It runs only when the changed lines of a CI test file (a test path, not a
  benchmark) contain a cost driver (:data:`COST_DRIVER_RE`). Tests are over
  half of a Spark diff's bytes, so gating on "touches a test" alone would ask
  on most PRs.
- It is not ``candidate_first``. Measured live on llm.apache.org, 2026-12-15:
  the five source PRs reversed (each then reintroduces its slow test), the
  five as merged, and twelve other recent Spark PRs that pass the gate. On
  gemma4-26b, candidate-first caught 5/5 planted regressions, but 13 false
  findings survived consolidation on the other 17 PRs, mostly "we might
  reduce this" speculation: a runtime worry is an estimate no quoted line
  refutes, so the protocol keeps it. Plain caught 3/5 (missing the two
  10x-size cases) with no false findings, the same on two runs.
  qwen3.8-27b with thinking on caught 5/5 with no false findings at 12-88s a
  call; with thinking off it caught none. So ``check:test-runtime`` routes
  to the ``thinking`` tier by default (config/model_routing.py; the tier is
  in config/examples/operator.yaml), and
  tests/review/checks/test_test_runtime_live.py re-runs the planted and
  original cases against it when ``LLMAO_KEY`` is set.

Consolidation drops a finding of this check on a non-test or benchmark file
(``consolidate.off_topic``): live, gemma4-26b also commented on the source
code the PR changed.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from franktheunicorn.review.checks import (
    _FILE_SPLIT_RE,
    BaseCheck,
    _is_test_path,
    _section_path,
)
from franktheunicorn.review.checks.diff_gates import changed_text
from franktheunicorn.review.prompt import COMMENT_VOICE, build_user_message, finding_schema_json

if TYPE_CHECKING:
    from franktheunicorn.review.backends.base import PRContext


#: What a changed test line has to contain for runtime to be worth asking
#: about. It leans toward including, like ``diff_gates.GATES``: a miss loses
#: this check's findings on that PR, and a false match costs one call. But a
#: bare "touches a test" or "has a number" gate asks on nearly every Spark PR.
#: Measured over 60 apache/spark PRs opened 2026-12-08..15: 55 changed a test
#: file. A first draft matching any 4-digit literal, `range(`, `orderBy` and
#: `LIMIT` passed 46 of them, on JIRA ids in test names, SQLSTATEs and years.
#: This version passes 14, including all five SPARK-62997 PRs. Order-dependence
#: and a context built in a plain setUp are not drivers on their own: they are
#: in nearly every test, and the prompt still covers them when another driver
#: lets the check run.
COST_DRIVER_RE = re.compile(
    # Sizes: a bare literal from 10,000 to 9 digits. The lookarounds exclude
    # JIRA ids (SPARK-62930), quoted codes ("42703"), dates, hex, and decimals.
    # More digits is a timestamp or a type boundary, not a size.
    r"(?<![\w\"'.\-])(?:\d{5,9}|\d{1,3}(?:_\d{3})+|\d+[eE]\d+)[Ll]?(?![\w\"'\-:.])"
    r"|\b(?:to|until)\s+\d{3,}"
    # Partition-count config.
    r"|shuffle\.partitions|SHUFFLE_PARTITIONS"
    # Streaming, where state stores and harness timeouts live.
    r"|readStream|writeStream|testStream|StreamTest|MemoryStream|GroupsWithState"
    r"|transformWithState|withWatermark|applyInPandasWithState|awaitTermination"
    r"|processAllAvailable|Trigger\.|\.trigger\(|[Cc]ontinuous|Kafka"
    # Waiting. Not `eventually`: it returns as soon as its condition holds.
    r"|sleep\(|failAfter|streamingTimeout|\.await\(|[Tt]imeout\s*=\s*\d"
    # Broad negative assertions, which also pass on a timeout.
    r"|intercept\[(?:Exception|Throwable|RuntimeException|SparkException)\]"
    r"|assertRaises\((?:Exception|BaseException)\b|raises\(Exception\b"
    # A context per test. \b keeps ReusedPySparkTestCase out.
    r"|\bPySparkTestCase\b|SparkContext\(|SparkSession\.builder|LocalSparkContext"
    r"|withSparkContext|beforeEach"
)


def is_ci_test_path(path: str) -> bool:
    """A test file CI runs: a test path, but not a benchmark.

    Spark's ``*Benchmark`` files live under ``src/test`` but run only by hand
    or in the benchmark workflow, so their sizes are deliberate.
    """
    return _is_test_path(path) and "benchmark" not in path.rsplit("/", 1)[-1].lower()


def changed_test_text(diff: str) -> tuple[str, int]:
    """The added or removed lines of *diff*'s CI test files, and how many there were."""
    parts: list[str] = []
    count = 0
    for section in _FILE_SPLIT_RE.split(diff):
        if section.startswith("diff --git ") and is_ci_test_path(_section_path(section)):
            count += 1
            parts.append(changed_text(section))
    return "\n".join(parts), count


_SYSTEM_PROMPT = """\
You are checking what the tests in this pull request cost to run. CI runs \
every test again on every later PR that selects its module, so a test that \
takes minutes where seconds would prove the same thing costs every \
contributor after it. Judge only test files the diff adds or changes. Never \
comment on non-test source, and never on a benchmark (`*Benchmark*`): CI does \
not run those, and their sizes are deliberate.

Emit a finding when one of these is true, and name the cost driver you can \
see in the diff (a size, a partition count, a timeout, a sleep, a context \
per test):
- Synthetic input far larger than the behavior under test needs: a row \
count, repeat count, loop bound or partition count (`REPARTITION(10000, k)`, \
`List.fill(10000)`, `range(1000000)`) where a value just past the threshold \
would do. A size the PR raises by an order of magnitude, or a new test sized \
in the tens of thousands, is a finding unless the diff or the PR description \
says why that size is needed. Name the threshold when the code shows \
it (a dictionary-encoding cutoff, a bound of shuffle partitions x factor, a \
batch or spill size) and a smaller value with clear margin. Count the \
multipliers: a settings matrix, reader/writer combinations, an expected \
answer the engine also computes, every row collected to the driver. A \
partition count costs tasks however little data there is
- A stateful streaming query (aggregation, deduplication, \
flatMapGroupsWithState, transformWithState, stream-stream join) running at \
the default 200 shuffle partitions. AQE does not coalesce stateful shuffles, \
so every micro-batch runs 200 state store partitions. Only flag this when the \
diff or context shows such a session: a suite extending RemoteSparkSession \
or SparkConnectServerTest (Connect sessions do not inherit the test \
default), a PySpark test class (the PySpark test bases set no default), or a \
PR that removes an existing `spark.sql.shuffle.partitions` override. A suite \
extending StreamTest, SharedSparkSession or QueryTest in sql/core already \
gets 5 from TestSQLContext: do not flag it
- An assertion that depends on a row order nothing guarantees: an \
order-sensitive comparison (the Connect client's `checkDataset`, equality on \
`collect()`) against a hard-coded order with no orderBy. It pins the test to \
one partition count, so it breaks when someone lowers that count to speed \
the test up
- A negative test that waits out a timeout instead of failing on the error: \
a broad `intercept[Exception]` or `assertRaises(Exception)` around a \
streaming harness (`testStream`) or another blocking call, which passes on \
the harness timeout as readily as on the expected failure. The fix is to \
start the query directly, wait with a bound, and assert the specific \
exception and message, or use `checkError` when there is an error condition
- A fixed sleep (`Thread.sleep`, `time.sleep`) waiting for state that a \
condition-based wait (`eventually`, `processAllAvailable`, \
`awaitTermination`, a latch) would cover
- A fresh SparkContext or session per test method (PySparkTestCase, a \
context built in setUp or beforeEach, LocalSparkContext) that the test does \
not need, instead of the shared per-class base (ReusedSQLTestCase, \
ReusedConnectTestCase, SharedSparkSession)
- A test in a shared base suite, or parameterized over a matrix, whose \
expensive part runs in every subclass or parameter when only one needs it
- The PR shrinks or speeds up an existing test, and the new value no longer \
clears the threshold the test proves, or the speedup drops an assertion or a \
case without saying what still covers it

A concern is ruled out by a line showing that the size is already small or \
just past its threshold, that the shuffle-partitions conf is set or comes \
from the suite's base class, that the wait is condition-based (`eventually`, \
a latch or `await` with a timeout returns as soon as it fires, so its bound \
costs nothing on the passing path), that the context is shared, or that the \
test needs a context of its own (it stops the context or sets static confs).

Severity: important when the cost is tens of seconds or more per run (a size \
raised well past its threshold and collected or shuffled, a stateful query at \
200 partitions, a harness timeout waited out, a cost multiplied across a \
matrix or subclasses); nit for a smaller saving.

Say what the cost is (the measured number if the PR description gives one, \
otherwise what drives it) and what would keep the same coverage for less. A \
cost you cannot name from the diff is not a finding. Do NOT ask the author to \
verify a runtime, speculate that a suite may be slow, or post a point that \
concedes the cost is needed. Do NOT flag a size that is already small or a \
speedup that would weaken what the test proves. Do NOT comment on whether the \
test is correct or covers the change; other passes own that. If no changed \
test has a real runtime cost, return an empty findings array.

The finding body is one or two sentences. No patch.

{comment_voice}

Return your review as a JSON object: {{"findings": [...]}}
Each finding must match this schema:
{schema}

Set severity to one of: critical, important, nit, informational.
Set category to "test-runtime" in the title field of every finding.
If you have no findings, return: {{"findings": []}}
"""


class TestRuntimeCheck(BaseCheck):
    """Flags tests that cost more CI time than the behavior they prove needs."""

    name = "test-runtime"
    tests_first = True

    def skip_reason(self, pr_context: PRContext, diff: str) -> str:
        reason = super().skip_reason(pr_context, diff)
        if reason or not diff.strip():
            return reason
        text, test_files = changed_test_text(diff)
        if not test_files:
            return "no test file in the diff"
        if not COST_DRIVER_RE.search(text):
            return (
                "no runtime cost driver (a size of 10,000+, shuffle partitions, streaming, a "
                "wait, a broad intercept, a per-test context) in the changed test lines"
            )
        return ""

    def build_prompt(self, diff: str, pr_context: PRContext) -> tuple[str, str]:
        system_prompt = _SYSTEM_PROMPT.format(
            schema=finding_schema_json(),
            comment_voice=COMMENT_VOICE,
        )
        user_message = build_user_message(diff, pr_context)
        return system_prompt, user_message
