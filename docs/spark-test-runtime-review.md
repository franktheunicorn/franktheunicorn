# Reviewing new Spark tests for runtime

Guidelines for an agent reviewing an Apache Spark PR that adds or changes a
test, distilled from Nicholas Chammas's test-speed work under
[SPARK-62997](https://issues.apache.org/jira/browse/SPARK-62997) ("Speed up
slow unit tests"). The condensed prose version is in the `review_guidance`
block of `config/examples/projects/apache-spark.yaml`. Agent-CLI reviewers
get that block prepended to their prompt. Copy it into
`config/active/projects/apache-spark.yaml` to use it.

The same cases drive the `test-runtime` LLM check
(`src/franktheunicorn/review/checks/test_runtime.py`). Enable it with
`llm_checks: [test-runtime]`; the Spark example profile has it on. It was
needed because frank's `performance` check has `diff_scope = "source"`, so it
never sees a test file, and nothing else in the check list asked what a new
test costs. The check makes no model call unless a test file's changed lines
contain a cost driver (`COST_DRIVER_RE`): a size literal of 10,000 or more, a
shuffle-partitions setting, a streaming call, a wait, a broad `intercept`, or
a per-test context. Of 60 Spark PRs opened 8–15 Dec 2026, 55 changed a test
and 14 passed that gate, including all five below.

## Live measurement of the check (2026-12-15, llm.apache.org)

There were 22 cases, each run through frank's own check path
(`_run_single_check`). Findings were then filtered the way consolidation
filters them, dropping off-topic findings and findings on non-test files and
capping hedges at nit:

- **Planted:** the five PRs below applied in reverse, so each one
  reintroduces its slow test, under a neutral title and description.
- **Originals:** the five PRs as written.
- **Noise:** twelve other Spark PRs opened 8–15 Dec that pass the gate.

| Configuration | Planted caught | False findings on originals | False findings on noise |
| --- | --- | --- | --- |
| gemma4-26b, plain, first prompt | 1/5 | 0 | 0 |
| gemma4-26b, plain, current prompt (two runs) | 3/5 | 0 | 0 |
| gemma4-26b, candidate-first | 5/5 | 3 | 10 |
| qwen3.8-27b, thinking on | 5/5 | 0 | 0 |
| qwen3.8-27b, thinking off | 0/5 | 0 | 0 |

Plain gemma4-26b misses the two 10×-size cases (ParquetGeoSuite rows,
PushDownShuffleExchangeThroughUnionSuite partitions) and catches the three
streaming ones. qwen3.8-27b with thinking on also named the row-order
dependence in the FlatMapGroupsWithState case. Its one inaccuracy: it put the
partition bound at 200 rather than 200 × 2.0 = 400, though its suggested 500
still clears it. It takes 12–88s a call against 0.5–13s.
`check:test-runtime` routes to the built-in `thinking` tier by default;
`config/examples/operator.yaml` shows that tier on qwen3.8-27b. Without a
`thinking` tier the check falls back to `reasoning`, then the review model.
The twelve noise PRs had no finding under any plain configuration. That shows
the check stays quiet; it doesn't show they have no slow tests.

`tests/review/checks/test_test_runtime_live.py` re-runs the planted and
original cases against the model (qwen3.8-27b unless `LLMAO_TEST_MODEL` says
otherwise). It runs only when `LLMAO_KEY` is set and the gateway accepts it,
and skips otherwise. Without the key, the same harness runs against a scripted
stub, so the fixtures and the scoring are still tested. Leave the live test
out with `-m "not live_llm"`.

## Status of the sources (as of 2026-12-15)

All five PRs are **open**. Only one has a review: uros-b approved
[apache/spark#61533](https://github.com/apache/spark/pull/61533)
("LGTM"). None of them has an inline review comment. So these guidelines come
from the PR descriptions, the diffs, the umbrella ticket, and the Spark test
harness code they rely on. They don't come from review debate, and the project
may still push back on any of them.

| PR | Change | Before → after | Lesson |
| --- | --- | --- | --- |
| [apache/spark#61533](https://github.com/apache/spark/pull/61533) (SPARK-62998) | `ParquetGeoSuite` "dictionary encoding": `List.fill(10000)` → `List.fill(1000)` of 7 WKB values | ~38s → ~7s for the test; suite ~25s | Size input to the threshold. 7,000 rows of 7 distinct values is still well above Parquet's dictionary-encoding needs. The test ran 8 full `checkAnswer` comparisons (2 dictionary × 2 writers × 2 readers). |
| [apache/spark#61534](https://github.com/apache/spark/pull/61534) (SPARK-62999) | `PushDownShuffleExchangeThroughUnionSuite`: `REPARTITION(10000, k)` → `REPARTITION(1000, k)` | ~65s → ~9–10s | The bound is 200 partitions × factor 2.0 = 400, and 1,000 is still 2.5× over it. 10,000 partitions over 10 rows meant 10,000 tasks, run twice (expected result and tested query). The test asserts the rejection path (`numShufflesOnUnion(initial) === 1`), which is why the smaller number is safe. |
| [apache/spark#61377](https://github.com/apache/spark/pull/61377) (SPARK-62855) | `StreamingDeduplicationConnectInteropSuite`: set `spark.sql.shuffle.partitions=5` in `sparkConf` | 134s → 15s in a full `connect/test` run; 219s → 56s standalone | Connect sessions come from `newSession()` and don't inherit `TestSQLContext.overrideConfs`. AQE doesn't coalesce stateful streaming shuffles, so each micro-batch ran 200 state store partitions. |
| [apache/spark#61378](https://github.com/apache/spark/pull/61378) (SPARK-62856) | `FlatMapGroupsWithStateStreamingSuite`: shuffle partitions 5 in `beforeAll`, plus `.orderBy("id")` before `checkDataset` | median 487s → 80s across 4 tests | `RemoteSparkSession` doesn't set shuffle partitions; sibling `TransformWithStateConnectSuite` already did. Lowering them exposed hard-coded row orders that only matched at 200 partitions. |
| [apache/spark#61376](https://github.com/apache/spark/pull/61376) (SPARK-62854) | Kafka `assertQueryFailOnStartOffsetStrategyAsError`: start the query directly and `intercept[StreamingQueryException]` on `awaitTermination`, asserting "No offset matched", instead of `intercept[Exception] { testStream(...) }` | ~200s → ~19s per test; ~12 min per `KafkaContinuousSourceSuite` run | In continuous mode `testStream` waited out `streamingTimeout` several times. `intercept[Exception]` passed on that timeout, not on the real error. The fix is faster and checks more. Four inherited tests × 2 calls each ran in every concrete subclass. |

Two categories named in the umbrella have **no PR yet**: "unnecessary sleeps
or timeouts" in general, and "redundant context restarts". The guidelines
below mark them as such.

## Guidelines

### 1. Size synthetic input to the threshold the test proves

- Work out the threshold the number has to clear. Examples: Parquet's
  dictionary-encoding point, a partition bound of
  `spark.sql.shuffle.partitions × factor`, a batch or spill size. Ask for the
  smallest value with a clear margin (2–5× in the PRs above), and a comment
  that names the threshold.
- Multiply through. Rows × settings matrix × reader/writer combinations ×
  (expected + actual) is the real cost. `checkAnswer` collects every row to
  the driver.
- Partition count costs tasks no matter how little data there is.
  `REPARTITION(10000)` on 10 rows is 10,000 tasks.
- A test that needs N to trigger behaviour X should assert that X happened:
  the plan shape, the encoding, the spill counter. Then a later shrink can't
  silently stop covering it. Without that assertion, ask how the author knows
  the path still runs at the smaller size.
- If the threshold is a config, lowering the config can be cheaper than
  growing the input. *(This one is an extension. None of the PRs did it.)*

### 2. Stateful streaming tests need few shuffle partitions

- Classic `sql/core` test sessions get `spark.sql.shuffle.partitions=5` from
  `TestSQLContext.overrideConfs`. These don't:
  - Connect server tests (`SparkConnectServerTest`): Connect sessions come
    from `newSession()`.
  - Connect JVM client tests (`RemoteSparkSession`).
  - PySpark: neither `python/pyspark/testing/` nor `python/run-tests.py` sets
    it. *(The harness is checked, but no PR has touched a PySpark suite yet.)*
- AQE doesn't coalesce stateful streaming shuffles, so a session without the
  override runs 200 state store partitions per micro-batch.
- So a new test in one of those harnesses should set the conf low. That means
  any aggregation, `dropDuplicates`, `flatMapGroupsWithState`,
  `transformWithState`, or stream-stream join. Use `5`, the classic default,
  which `TransformWithStateConnectSuite` also sets. In a `SharedSparkSession`
  subclass, override `sparkConf`. In a remote-session suite, set it in
  `beforeAll`.

### 3. Don't assert an order nothing guarantees

- The Connect client's `checkDataset` compares in order. A hard-coded expected
  order against an unsorted memory sink only matches at one partition count,
  and it pins the test against the speedup in guideline 2.
- Ask for an explicit `orderBy`, or the order-insensitive helper
  (`checkDatasetUnorderly`).
- Classic `QueryTest.checkAnswer` sorts both sides unless the plan has a
  `Sort`, so this mostly bites `checkDataset`, `collect()` comparisons, and
  Python `assertEqual` on `collect()` output.

### 4. Negative tests should fail fast on the real error

- `intercept[Exception]` around a streaming harness call is a smell. It
  passes on a harness timeout as readily as on the expected failure, so it is
  slow and weak at once.
- Prefer starting the query directly, then `awaitTermination(<bound>)` or
  `processAllAvailable()`. Assert the specific exception type and its message,
  or use `checkError` when there is an error condition. That matches the
  profile's existing error-framework guidance.
- A test defined in an abstract base suite runs once per concrete subclass
  (micro-batch v1/v2, continuous, …). Price it accordingly.

### 5. Waiting and context churn *(named in SPARK-62997; no PR yet)*

- `Thread.sleep` / `time.sleep` used to wait for state: ask for `eventually`,
  `processAllAvailable`, `awaitTermination`, or a latch. A sleep is a minimum
  cost on every run and still flakes on a slow runner. `eventually(timeout(…))`
  is fine: it returns as soon as the condition holds.
- A fresh context per test: PySpark's `PySparkTestCase` creates a
  `SparkContext` in `setUp`, while `ReusedPySparkTestCase`,
  `ReusedSQLTestCase` and `ReusedConnectTestCase` share one per class. Ask for
  the reused base unless the test needs a fresh context, for example because
  it stops the context or sets static confs. The Scala equivalent is
  `SharedSparkSession` versus a `SparkContext` per test.

### 6. Ask for numbers, and don't trade coverage for speed

- When a new test is likely to take tens of seconds, ask for its runtime from
  a targeted run. Likely cases: stateful streaming, Kafka, continuous mode,
  high partition counts, large generated data. Use
  `build/sbt '<project>/testOnly <Suite> -- -z "<test name>"'` on the JVM
  side. The PRs above all quote before/after numbers from such a run.
- The bar in every one of these PRs: the same path is still exercised, and
  the assertion is the same or stronger. Flag a speedup that drops an
  assertion, narrows a matrix, or deletes a case without saying what covers
  it instead.

### 7. Where the test runs

Nicholas's earlier `sparktestsupport` work
([apache/spark#61432](https://github.com/apache/spark/pull/61432),
[apache/spark#61403](https://github.com/apache/spark/pull/61403),
[apache/spark#61141](https://github.com/apache/spark/pull/61141)) covers the
other half of test cost:

- A new suite in a new sbt project or directory has to be claimed by a module
  in `dev/sparktestsupport/modules.py`. That module must be wired into
  `build_and_test.yml` (and `maven_test.yml`), or the suite never runs: before
  apache/spark#61432, `udf-worker-grpc`'s suites ran in no CI at all.
- A new lint or script goal should run when its inputs change, not
  unconditionally.

frank's `build-wiring` check covers this part already. It's listed here so a
reviewer reading test PRs knows to expect it.
