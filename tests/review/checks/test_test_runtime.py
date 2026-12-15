"""Tests for the test-runtime sub-check (SPARK-62997; docs/spark-test-runtime-review.md)."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from franktheunicorn.config.models import LLMBackendConfig, OperatorConfig, ProjectConfig
from franktheunicorn.core.models import PullRequest
from franktheunicorn.review.backends.base import ReviewFinding
from franktheunicorn.review.checks import BaseCheck, _get_registry, run_enabled_checks
from franktheunicorn.review.checks.consolidate import off_topic
from franktheunicorn.review.checks.relevance import check_applies
from franktheunicorn.review.checks.test_runtime import (
    TestRuntimeCheck,
    changed_test_text,
    is_ci_test_path,
)
from franktheunicorn.review.drafter import _derive_category
from tests.conftest import make_pr_context


def _section(path: str, *lines: str) -> str:
    body = "".join(f"{line}\n" for line in lines)
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1,1 +1,2 @@\n{body}"


PARQUET_SUITE = (
    "sql/core/src/test/scala/org/apache/spark/sql/execution/datasources/parquet/"
    "ParquetGeoSuite.scala"
)
KAFKA_SUITE = (
    "connector/kafka-0-10-sql/src/test/scala/org/apache/spark/sql/kafka010/"
    "KafkaMicroBatchSourceSuite.scala"
)
SOURCE = "sql/core/src/main/scala/org/apache/spark/sql/Foo.scala"
PY_TEST = "python/pyspark/sql/tests/test_foo.py"

#: A test change with nothing in it that costs time.
PLAIN_TEST = _section(PARQUET_SUITE, "-    assert(x === 1)", "+    assert(x === 2)")


class TestRegistration:
    def test_registered_under_its_name(self) -> None:
        registry = _get_registry()
        assert registry["test-runtime"] is TestRuntimeCheck
        assert TestRuntimeCheck.name == "test-runtime"

    def test_reads_tests_and_keeps_them_on_truncation(self) -> None:
        check = TestRuntimeCheck()
        assert check.diff_scope == "all"
        assert check.tests_first

    def test_not_candidate_first(self) -> None:
        # Measured live (module docstring): candidate-first kept 13 false
        # findings on 17 clean PRs, because no quoted line refutes a runtime
        # worry.
        assert not TestRuntimeCheck.candidate_first

    def test_spark_example_profile_enables_it(self) -> None:
        from pathlib import Path

        import yaml

        path = Path(__file__).parents[3] / "config/examples/projects/apache-spark.yaml"
        profile = yaml.safe_load(path.read_text())
        assert "test-runtime" in profile["llm_checks"]


class TestPrompt:
    def test_prompt_pins_category_and_schema(self) -> None:
        system, _user = TestRuntimeCheck().build_prompt("+ diff", make_pr_context())
        assert 'Set category to "test-runtime"' in system
        assert "findings" in system
        assert "file_path" in system
        assert "empty findings array" in system

    @pytest.mark.parametrize(
        "case",
        [
            "REPARTITION(10000, k)",  # apache/spark#61534
            "List.fill(10000)",  # apache/spark#61533
            "spark.sql.shuffle.partitions",  # apache/spark#61377, #61378
            "RemoteSparkSession",  # apache/spark#61378
            "checkDataset",  # apache/spark#61378's row order
            "intercept[Exception]",  # apache/spark#61376
            "time.sleep",
            "PySparkTestCase",
        ],
    )
    def test_prompt_names_the_source_cases(self, case: str) -> None:
        system, _user = TestRuntimeCheck().build_prompt("+ diff", make_pr_context())
        assert case in system

    def test_prompt_refuses_speculation_and_weaker_tests(self) -> None:
        system, _user = TestRuntimeCheck().build_prompt("+ diff", make_pr_context())
        assert "A cost you cannot name from the diff is not a finding" in system
        assert "Do NOT ask the author to verify a runtime" in system
        assert "would weaken what the test proves" in system

    def test_prompt_limits_the_partition_case_to_harnesses_without_the_default(self) -> None:
        # Live, gemma4-26b flagged classic StreamTest suites, which already get 5.
        system, _user = TestRuntimeCheck().build_prompt("+ diff", make_pr_context())
        assert "already" in system and "gets 5 from TestSQLContext: do not flag it" in system

    def test_severity_guidance_is_above_the_output_contract(self) -> None:
        # The candidate protocol strips everything from the output contract on;
        # severity guidance must not live there.
        system, _user = TestRuntimeCheck().build_prompt("+ diff", make_pr_context())
        assert system.index("Severity: important") < system.index("Return your review")

    def test_user_message_contains_diff_and_pr(self) -> None:
        ctx = make_pr_context(pr_number=61533, pr_title="Reduce repeated row count")
        _system, user = TestRuntimeCheck().build_prompt(PLAIN_TEST, ctx)
        assert "PR #61533" in user
        assert "Reduce repeated row count" in user
        assert "```diff" in user


class TestGate:
    def _skip(self, diff: str) -> str:
        return TestRuntimeCheck().skip_reason(make_pr_context(), diff)

    def test_source_only_diff_is_skipped(self) -> None:
        diff = _section(SOURCE, "-  Thread.sleep(1000)", "+  Thread.sleep(10)")
        assert self._skip(diff) == "no test file in the diff"

    def test_test_change_without_a_cost_driver_is_skipped(self) -> None:
        assert "no runtime cost driver" in self._skip(PLAIN_TEST)

    def test_a_cost_driver_in_source_does_not_count(self) -> None:
        diff = _section(SOURCE, "+  Thread.sleep(10000)") + PLAIN_TEST
        assert "no runtime cost driver" in self._skip(diff)

    def test_benchmark_only_diff_is_skipped(self) -> None:
        bench = "sql/core/src/test/scala/org/apache/spark/sql/KafkaBatchReadBenchmark.scala"
        diff = _section(bench, "+    val numRecords = 2000000")
        assert self._skip(diff) == "no test file in the diff"

    def test_empty_diff_means_unknown_and_runs(self) -> None:
        assert self._skip("") == ""

    @pytest.mark.parametrize(
        ("path", "line"),
        [
            # The lines the SPARK-62997 PRs changed, as they stood before.
            (PARQUET_SUITE, "-    val repeatedValues = List.fill(10000)(wkbValues).flatten"),
            (PARQUET_SUITE, "+            | SELECT /*+ REPARTITION(10000, k) */ k, v FROM small"),
            (PARQUET_SUITE, '+      spark.conf.set("spark.sql.shuffle.partitions", "5")'),
            (PARQUET_SUITE, '+    super.sparkConf.set(SQLConf.SHUFFLE_PARTITIONS.key, "5")'),
            (KAFKA_SUITE, "+    intercept[Exception] {"),
            (KAFKA_SUITE, "+      testStream(df)(makeSureGetOffsetCalled)"),
            # The umbrella's other two categories.
            (PY_TEST, "+        time.sleep(5)"),
            (PY_TEST, "+class FooTests(PySparkTestCase):"),
            (PY_TEST, "+        df = self.spark.range(1_000_000)"),
            (PY_TEST, "+        with self.assertRaises(Exception):"),
        ],
    )
    def test_a_cost_driver_in_a_test_runs_the_check(self, path: str, line: str) -> None:
        assert self._skip(_section(path, line)) == ""

    @pytest.mark.parametrize(
        "line",
        [
            # What made the first draft of the gate pass 46 of 55 Spark PRs.
            '+  test("SPARK-62930: reject a bad offset") {',
            '+    checkError(e, condition = "UNRESOLVED_COLUMN", sqlState = "42703")',
            '+    val ts = Timestamp.valueOf("2024-01-01 00:00:00")',
            '+    checkAnswer(sql("SELECT * FROM t ORDER BY a LIMIT 3"), Row(1))',
            "+        df = self.spark.range(10)",
            # Data values, not sizes.
            "+    val epoch = 1704096000L",
            "+    assert(f(Int.MaxValue) === 2147483647)",
            # Cheap on purpose.
            "+class FooTests(ReusedPySparkTestCase):",
            "+      eventually(timeout(30.seconds)) {",
        ],
    )
    def test_a_common_test_line_is_not_a_cost_driver(self, line: str) -> None:
        assert "no runtime cost driver" in self._skip(_section(PY_TEST, line))

    def test_removed_lines_count(self) -> None:
        # A PR that shrinks a test is reviewed too: is the new size still enough?
        diff = _section(
            PARQUET_SUITE,
            "-    val repeatedValues = List.fill(10000)(wkbValues).flatten",
            "+    val repeatedValues = List.fill(1000)(wkbValues).flatten",
        )
        assert self._skip(diff) == ""

    @pytest.mark.parametrize(
        ("path", "ci"),
        [
            (PARQUET_SUITE, True),
            (PY_TEST, True),
            (SOURCE, False),
            ("sql/core/src/test/scala/org/apache/spark/sql/TPCDSQueryBenchmark.scala", False),
        ],
    )
    def test_is_ci_test_path(self, path: str, ci: bool) -> None:
        assert is_ci_test_path(path) is ci

    def test_changed_test_text_reads_only_test_sections(self) -> None:
        diff = _section(SOURCE, "+  source line") + _section(PY_TEST, "+  test line")
        text, count = changed_test_text(diff)
        assert count == 1
        assert "test line" in text
        assert "source line" not in text


class TestRelevanceAndConsolidation:
    def test_needs_a_code_file(self) -> None:
        assert not check_applies("test-runtime", ["docs/sql-ref.md"])
        assert check_applies("test-runtime", [PARQUET_SUITE])

    def test_category_maps_back(self) -> None:
        assert _derive_category("test-runtime: ParquetGeoSuite") == "test-runtime"

    def test_on_topic_finding_is_kept(self) -> None:
        finding = ReviewFinding(
            file_path=PARQUET_SUITE,
            line_number=143,
            body="70,000 rows across 8 comparisons takes ~38s; 7,000 still exceeds the cutoff.",
            title="test-runtime: row count",
        )
        assert not off_topic("test-runtime", finding)

    @pytest.mark.parametrize(
        "path",
        [SOURCE, "connector/kafka/src/test/scala/KafkaBatchReadBenchmark.scala"],
    )
    def test_a_finding_outside_ci_tests_is_dropped(self, path: str) -> None:
        # Live, gemma4-26b commented on the rule a PR changed and on a benchmark.
        finding = ReviewFinding(
            file_path=path,
            line_number=10,
            body="200 shuffle partitions per micro-batch makes this slow.",
            title="test-runtime: partitions",
        )
        assert off_topic("test-runtime", finding)

    def test_the_path_rule_is_this_checks_alone(self) -> None:
        finding = ReviewFinding(file_path=SOURCE, line_number=1, body="Off-by-one in the loop.")
        assert not off_topic("correctness", finding)

    def test_off_topic_finding_is_dropped(self) -> None:
        finding = ReviewFinding(
            file_path=PARQUET_SUITE,
            line_number=143,
            body="Rename this helper to match the suite's naming convention.",
            title="test-runtime: naming",
        )
        assert off_topic("test-runtime", finding)


@pytest.mark.django_db
class TestRunEnabledChecks:
    def _asked(self, pr: PullRequest, diff: str) -> list[str]:
        asked: list[str] = []

        def fake(check: BaseCheck, *a: object) -> list[object]:
            asked.append(check.name)
            return []

        config = ProjectConfig(owner="apache", repo="spark", llm_checks=["test-runtime"])
        op = OperatorConfig(llm_backends=[LLMBackendConfig(provider="stub")])
        with patch("franktheunicorn.review.checks._run_single_check", side_effect=fake):
            run_enabled_checks(pr, diff, project_config=config, operator_config=op)
        return asked

    def test_a_slow_test_is_asked_about(self, db_pr: PullRequest) -> None:
        diff = _section(KAFKA_SUITE, "+    intercept[Exception] {")
        assert self._asked(db_pr, diff) == ["test-runtime"]

    def test_a_plain_test_change_costs_no_call(self, db_pr: PullRequest) -> None:
        assert self._asked(db_pr, PLAIN_TEST) == []
