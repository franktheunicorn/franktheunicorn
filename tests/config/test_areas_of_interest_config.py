"""Tests for ``review_areas_of_interest`` in the project config: both spellings."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from franktheunicorn.config.models import AreaOfInterest, ProjectConfig
from franktheunicorn.scoring.areas import match_areas

SPARK_EXAMPLE = (
    Path(__file__).resolve().parents[2] / "config" / "examples" / "projects" / "apache-spark.yaml"
)


def _pc(areas: object) -> ProjectConfig:
    return ProjectConfig(owner="apache", repo="spark", review_areas_of_interest=areas)


class TestPlainStrings:
    def test_a_string_is_kept_word_for_word(self) -> None:
        text = "iceberg/** — Iceberg integration, flag for extra consideration"
        [area] = _pc([text]).review_areas_of_interest
        assert area.descriptor == text
        assert area.name == "iceberg/**"
        assert not area.has_matchers
        assert area.auto_review is False

    @pytest.mark.parametrize(
        ("text", "name"),
        [
            ("vector type — flag", "vector type"),
            ("ML vectors – Vector UDT", "ML vectors"),  # noqa: RUF001
            ("shuffle - push-based merge", "shuffle"),
            ("AQE: coalescing rules", "AQE"),
            ("catalog -- v2 table APIs", "catalog"),
            ("AQE", "AQE"),
        ],
    )
    def test_the_name_is_what_stands_before_the_first_separator(self, text: str, name: str) -> None:
        assert AreaOfInterest.model_validate(text).name == name

    def test_a_long_string_with_no_separator_gets_a_short_name(self) -> None:
        text = "anything that changes how the optimizer orders its batches " * 3
        area = AreaOfInterest.model_validate(text)
        assert len(area.name) <= 60
        # Still the start of the sentence, so the descriptor is the sentence.
        assert area.descriptor == text.strip()

    def test_blank_entries_are_dropped(self) -> None:
        pc = _pc(["AQE", "   ", "", None])
        assert pc.area_descriptors() == ["AQE"]

    def test_none_and_a_bare_string_are_tolerated(self) -> None:
        assert _pc(None).review_areas_of_interest == []
        assert _pc("AQE — flag").area_descriptors() == ["AQE — flag"]


class TestMappings:
    def test_full_entry(self) -> None:
        [area] = _pc(
            [
                {
                    "name": "  UDF transpilation ",
                    "description": " Ask about ANSI parity. ",
                    "paths": ["python/pyspark/sql/transpile.py", " ", "*Transpil*"],
                    "keywords": ["transpil"],
                    "title_keywords": ["ConvertToCatalyst"],
                    "labels": ["PYTHON"],
                    "weight": 30,
                    "auto_review": True,
                }
            ]
        ).review_areas_of_interest
        assert area.name == "UDF transpilation"
        assert area.description == "Ask about ANSI parity."
        assert area.paths == ["python/pyspark/sql/transpile.py", "*Transpil*"]
        assert area.title_keywords == ["ConvertToCatalyst"]
        assert area.weight == 30
        assert area.auto_review is True
        assert area.has_matchers
        assert area.descriptor == "UDF transpilation — Ask about ANSI parity."

    def test_descriptor_does_not_repeat_a_name_the_description_leads_with(self) -> None:
        area = AreaOfInterest(name="AQE", description="AQE coalescing and skew rules")
        assert area.descriptor == "AQE coalescing and skew rules"

    def test_name_only(self) -> None:
        area = AreaOfInterest(name="Iceberg")
        assert area.descriptor == "Iceberg"
        assert not area.has_matchers

    def test_a_single_string_matcher_is_a_list_of_one(self) -> None:
        area = AreaOfInterest.model_validate(
            {"name": "K8s", "paths": "resource-managers/", "keywords": None}
        )
        assert area.paths == ["resource-managers/"]
        assert area.keywords == []

    def test_a_missing_name_is_cut_from_the_description(self) -> None:
        area = AreaOfInterest.model_validate({"description": "Kubernetes: pods", "paths": ["k/"]})
        assert area.name == "Kubernetes"

    def test_an_entry_with_neither_name_nor_description_is_rejected(self) -> None:
        with pytest.raises(ValidationError, match="needs a name"):
            _pc([{"paths": ["sql/"]}])

    def test_a_matcher_that_is_not_text_is_rejected(self) -> None:
        with pytest.raises(ValidationError):
            _pc([{"name": "Shuffle", "paths": 5}])

    def test_areas_that_are_not_a_list_are_rejected(self) -> None:
        with pytest.raises(ValidationError):
            _pc(5)

    @pytest.mark.parametrize("weight", [-1, 101])
    def test_weight_out_of_range_is_rejected(self, weight: int) -> None:
        with pytest.raises(ValidationError, match="weight must be 0-100"):
            _pc([{"name": "A", "weight": weight}])

    def test_a_typoed_key_is_named_in_a_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING, logger="franktheunicorn.config.models"):
            [area] = _pc([{"name": "A", "path": ["sql/"], "keyword": "x"}]).review_areas_of_interest
        assert not area.has_matchers
        assert "'A'" in caplog.text
        assert "keyword, path" in caplog.text
        assert "title_keywords" in caplog.text, "the known keys are listed"

    def test_duplicate_names_warn(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING, logger="franktheunicorn.config.models"):
            _pc([{"name": "AQE", "paths": ["a/"]}, "aqe — rules", "shuffle"])
        assert "more than one review_areas_of_interest entry named" in caplog.text
        assert "apache/spark" in caplog.text

    def test_distinct_names_do_not_warn(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING, logger="franktheunicorn.config.models"):
            _pc(["AQE", "shuffle"])
        assert "more than one" not in caplog.text


class TestSparkExample:
    """The sample is what people copy. Keep it loading, and matching what it says."""

    @pytest.fixture(scope="class")
    def config(self) -> ProjectConfig:
        return ProjectConfig(**yaml.safe_load(SPARK_EXAMPLE.read_text()))

    def test_areas_are_named_once_and_every_one_can_match(self, config: ProjectConfig) -> None:
        names = [area.name for area in config.review_areas_of_interest]
        assert len(names) == len(set(names))
        assert all(area.has_matchers for area in config.review_areas_of_interest)
        assert all(area.description for area in config.review_areas_of_interest)

    def test_the_areas_the_operator_asked_for_are_there(self, config: ProjectConfig) -> None:
        names = {area.name for area in config.review_areas_of_interest}
        assert {
            "UDF transpilation",
            "Language-agnostic UDFs",
            "AI functions",
            "Connect parallel reads",
            "Decommissioning",
            "ML vectors",
        } <= names

    def test_the_design_docs_list_of_cares_is_covered(self, config: ProjectConfig) -> None:
        # docs/franktheunicorn-master-design.md, section 2.9: memory limits, the
        # language bridge, YARN/K8s, UDF transpilation, deprecation without migration.
        names = {area.name for area in config.review_areas_of_interest}
        assert {
            "Memory limits",
            "Python UDF runtime",
            "Scala and Python API parity",
            "Kubernetes and YARN",
            "UDF transpilation",
            "Deprecations",
        } <= names

    def test_only_narrow_areas_ask_for_a_review_by_themselves(self, config: ProjectConfig) -> None:
        auto = {area.name for area in config.review_areas_of_interest if area.auto_review}
        assert auto == {
            "UDF transpilation",
            "Language-agnostic UDFs",
            "AI functions",
            "Connect parallel reads",
            "Decommissioning",
        }

    # Titles, descriptions and paths below are real Spark changes (Oct-Dec 2026).
    @pytest.mark.parametrize(
        ("title", "body", "files", "expected"),
        [
            (
                "[SPARK-59816][PYTHON] Transpile str upper, lower, startswith, and endswith",
                "",
                ["python/pyspark/sql/transpile.py"],
                "UDF transpilation",
            ),
            (
                "[SPARK-58780][SQL] Keep the cross join guard for transpiled Python UDFs",
                "",
                [
                    "sql/catalyst/src/main/scala/org/apache/spark/sql/catalyst/optimizer/Optimizer.scala"
                ],
                "UDF transpilation",
            ),
            (
                "[SPARK-1][SQL] Resolve options earlier",
                "",
                [
                    "sql/catalyst/src/main/scala/org/apache/spark/sql/catalyst/analysis/"
                    "ResolveTranspiledPythonUDFOptions.scala"
                ],
                "UDF transpilation",
            ),
            (
                "[SPARK-59886][UDF] Route external UDF dispatch through worker specifications",
                "",
                ["udf/worker/grpc/src/main/scala/org/apache/spark/udf/worker/grpc/X.scala"],
                "Language-agnostic UDFs",
            ),
            (
                "[SPARK-60613][CORE][PYTHON] Add an init response to the Python worker protocol",
                "Part of the language-agnostic UDF protocol, SPARK-55278.",
                ["python/pyspark/daemon.py"],
                "Language-agnostic UDFs",
            ),
            (
                "[SPARK-2][SQL] Plan external UDFs under a window",
                "",
                [
                    "sql/core/src/main/scala/org/apache/spark/sql/execution/externalUDF/"
                    "ExtractExternalUDFFromWindow.scala"
                ],
                "Language-agnostic UDFs",
            ),
            (
                "[SPARK-60088][SQL] Remove non-existent built-in functions `ai_complete` and "
                "`ai_embed` from the single-pass resolver",
                "",
                ["sql/catalyst/src/main/scala/Foo.scala"],
                "AI functions",
            ),
            (
                "[SPARK-3][SQL] Add a retry policy for model calls",
                "First piece of the AI Functions SPIP (SPARK-61672).",
                ["sql/core/src/main/scala/Bar.scala"],
                "AI functions",
            ),
            (
                "[SPARK-4][CONNECT] Serve result partitions from executors",
                "Implements SPARK-60738.",
                [],
                "Connect parallel reads",
            ),
            (
                "[SPARK-62875][CORE] Do not count tasks on a decommissioning executor",
                "",
                ["core/src/main/scala/org/apache/spark/scheduler/TaskSetManager.scala"],
                "Decommissioning",
            ),
            (
                "[SPARK-62853][K8S] Add user env vars with `$(VAR)` after the others",
                "",
                ["resource-managers/kubernetes/core/src/main/scala/X.scala"],
                "Kubernetes and YARN",
            ),
            (
                "[SPARK-61364][SQL][ML] Check vector schema nullability in VectorDotProduct",
                "",
                [
                    "sql/catalyst/src/main/scala/org/apache/spark/sql/catalyst/expressions/ml/"
                    "VectorDotProduct.scala"
                ],
                "ML vectors",
            ),
            (
                "[SPARK-58965][SQL][PYTHON] Add gcd and lcm math functions",
                "",
                [
                    "python/pyspark/sql/functions/builtin.py",
                    "sql/api/src/main/scala/org/apache/spark/sql/functions.scala",
                ],
                "Scala and Python API parity",
            ),
            (
                # The case the area is for: the Scala entry point moved, no Python did.
                "[SPARK-60283][CONNECT] Validate Spark Connect JDBC connections against "
                "the server in isValid",
                "",
                ["sql/api/src/main/scala/org/apache/spark/sql/SparkSession.scala"],
                "Scala and Python API parity",
            ),
            (
                "[SPARK-63079][ML][CONNECT] Warn on importing deprecated pyspark.ml.connect, "
                "skip its tests and unpin torch",
                "",
                ["python/pyspark/ml/connect/__init__.py"],
                "Deprecations",
            ),
        ],
    )
    def test_matches_real_spark_changes(
        self,
        config: ProjectConfig,
        title: str,
        body: str,
        files: list[str],
        expected: str,
    ) -> None:
        matched = match_areas(
            config.review_areas_of_interest, changed_files=files, title=title, body=body
        )
        assert expected in [m.name for m in matched]

    @pytest.mark.parametrize(
        ("title", "body"),
        [
            # Spark's PR template, on a PR about something else entirely.
            (
                "[SPARK-5][SQL] Fix a typo in an error message",
                "### Was this patch authored or co-authored using generative AI tooling?\nNo.",
            ),
            # Mentions in passing, the way descriptions do.
            (
                "[SPARK-62646][CORE] Fix storage usage increasing in `AppStatusListener`",
                "Seen after an executor was decommissioned; the OOM followed an hour later.",
            ),
            ("[SPARK-6][CONNECT] Reconnect after a disconnect", "Maintains the session."),
            ("[SPARK-7][SQL] Tidy the join planner", "Also drops a call to a deprecated helper."),
        ],
    )
    def test_does_not_match_a_mention_in_passing(
        self, config: ProjectConfig, title: str, body: str
    ) -> None:
        files = ["sql/core/src/main/scala/org/apache/spark/sql/Foo.scala"]
        matched = match_areas(
            config.review_areas_of_interest, changed_files=files, title=title, body=body
        )
        assert matched == []

    def test_ml_vectors_reads_to_the_reviewer_as_it_did(self, config: ProjectConfig) -> None:
        # The entry predates matchers; converting it must not reword the prompt.
        assert (
            "ML vectors — ml.linalg Vector UDT and sql/catalyst ml/ vector expressions "
            "(round-trip through parquet/orc/arrow, UDF support) flag for extra consideration"
        ) in config.area_descriptors()
