"""Tests for the deterministic area-of-interest matcher (scoring/areas.py)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from franktheunicorn.config.models import AreaOfInterest, ProjectConfig
from franktheunicorn.scoring.areas import (
    MAX_FILES_SHOWN,
    MAX_FILES_STORED,
    AreaMatch,
    AreaSpec,
    coerce_areas,
    describe_matches,
    earning_review,
    format_matches_for_prompt,
    keyword_in,
    match_areas,
    match_pr_areas,
)

TRANSPILE = AreaSpec(
    name="UDF transpilation",
    description="Ask about ANSI and NULL parity.",
    paths=("python/pyspark/sql/transpile.py", "*Transpil*"),
    keywords=("transpil", "SPARK-54783"),
)
K8S = AreaSpec(name="Kubernetes", paths=("resource-managers/kubernetes/",), labels=("KUBERNETES",))


class TestKeywordIn:
    @pytest.mark.parametrize(
        ("keyword", "text"),
        [
            ("transpil", "Support transpiling len()"),
            ("transpil", "Transpilation of string methods"),
            ("transpil", "fix the UDF transpiler"),
            # A camelCase hump starts a word, wherever it sits in the identifier.
            ("transpil", "ResolveTranspiledPythonUDFOptions drops the option"),
            ("udf", "PythonUDF evaluation"),
            ("udf", "pandas_udf with Arrow"),
            ("runner", "PythonUDFRunner leaks the worker"),
            ("SPARK-54783", "[spark-54783][PYTHON] follow-up"),
            ("ai_", "Add AI_SUMMARIZE and ai_extract"),
            ("AI function", "SPIP: AI Functions for Spark"),
            ("connect", "Spark Connect: reattach on disconnect"),
            # Punctuation-led keywords match wherever they are.
            ("[K8S]", "[SPARK-1][K8S] Pod template"),
        ],
    )
    def test_matches_at_the_start_of_a_word(self, keyword: str, text: str) -> None:
        assert keyword_in(keyword, text)

    @pytest.mark.parametrize(
        ("keyword", "text"),
        [
            ("connect", "Fix reconnect after a disconnect"),
            ("ai", "maintain the retained details"),
            ("ai_", "detail_page and fail_fast flags"),
            ("udf", "a cloudformation template"),
            ("park", "[SPARK-1] rename"),
            ("transpil", ""),
            ("", "anything"),
            ("   ", "anything"),
        ],
    )
    def test_does_not_match_inside_a_word(self, keyword: str, text: str) -> None:
        assert not keyword_in(keyword, text)

    def test_spark_pr_template_does_not_trip_ai_keywords(self) -> None:
        template = (
            "### What changes were proposed in this pull request?\n"
            "### Does this PR introduce _any_ user-facing change?\n"
            "### Was this patch authored or co-authored using generative AI tooling?\nNo.\n"
        )
        assert not keyword_in("AI function", template)
        assert not keyword_in("ai_", template)


class TestMatchAreas:
    def test_path_prefix_and_glob(self) -> None:
        [match] = match_areas(
            [TRANSPILE],
            changed_files=[
                "python/pyspark/sql/transpile.py",
                "sql/core/src/test/scala/org/apache/spark/sql/execution/python/"
                "TranspiledUDFParameterSuite.scala",
                "docs/sql-ref.md",
            ],
            title="[SPARK-1][PYTHON] Lower str.strip",
        )
        assert match.name == "UDF transpilation"
        assert match.patterns == ("python/pyspark/sql/transpile.py", "*Transpil*")
        assert len(match.files) == 2
        assert "docs/sql-ref.md" not in match.files
        assert match.in_title == ()

    def test_only_the_patterns_that_fired_are_reported(self) -> None:
        [match] = match_areas(
            [TRANSPILE], changed_files=["sql/catalyst/x/ConvertTranspiledThing.scala"]
        )
        assert match.patterns == ("*Transpil*",)

    def test_keyword_in_title_beats_the_same_keyword_in_body(self) -> None:
        [match] = match_areas(
            [TRANSPILE],
            title="Transpile len()",
            body="Follow-up to SPARK-54783; more transpilation.",
        )
        assert match.in_title == ("transpil",)
        # Reported once, where it is strongest.
        assert match.in_description == ("SPARK-54783",)
        assert match.files == ()

    def test_a_title_keyword_is_not_looked_for_in_the_description(self) -> None:
        area = AreaSpec(name="Decommissioning", title_keywords=("decommission",))
        assert match_areas([area], title="Fix a leak", body="seen after a decommission") == []
        [match] = match_areas([area], title="Decommission executors sooner", body="")
        assert match.in_title == ("decommission",)
        assert match.in_description == ()

    def test_keywords_and_title_keywords_both_read_the_title(self) -> None:
        area = AreaSpec(name="A", keywords=("zap", "pow"), title_keywords=("pow", "bam"))
        [match] = match_areas([area], title="pow bam zap", body="zap")
        # Each once, the both-lists keyword included.
        assert match.in_title == ("zap", "pow", "bam")
        assert match.in_description == ()

    def test_label_is_case_insensitive(self) -> None:
        [match] = match_areas([K8S], labels=["kubernetes", "CORE"])
        assert match.labels == ("KUBERNETES",)

    def test_no_match(self) -> None:
        assert (
            match_areas(
                [TRANSPILE, K8S],
                changed_files=["sql/core/src/main/scala/Foo.scala"],
                title="Fix a typo",
                body="",
                labels=["SQL"],
            )
            == []
        )

    def test_config_order_is_kept(self) -> None:
        matches = match_areas(
            [K8S, TRANSPILE],
            changed_files=["resource-managers/kubernetes/core/pom.xml"],
            title="transpile on k8s",
        )
        assert [m.name for m in matches] == ["Kubernetes", "UDF transpilation"]

    def test_an_area_without_matchers_never_matches(self) -> None:
        prose = AreaOfInterest.model_validate("ML vectors — the Vector UDT, flag it")
        assert not prose.has_matchers
        assert match_areas([prose], changed_files=["mllib/x.scala"], title="ML vectors") == []

    def test_blank_changed_files_are_ignored(self) -> None:
        assert match_areas([AreaSpec(name="root", paths=("",))], changed_files=["", "a.py"]) == []

    def test_weight_and_auto_review_ride_on_the_match(self) -> None:
        area = AreaSpec(name="A", keywords=("zap",), weight=40, auto_review=True)
        [match] = match_areas([area], title="zap it")
        assert match.weight == 40
        assert match.auto_review is True


class TestCoerceAreas:
    def test_from_config_objects_and_dicts(self) -> None:
        model = AreaOfInterest(name="A", paths=["a/"], keywords=["k"], weight=10)
        from_model, from_dict = coerce_areas([model, model.model_dump()])
        assert from_model == from_dict
        assert from_model == AreaSpec(name="A", paths=("a/",), keywords=("k",), weight=10)

    def test_specs_pass_through(self) -> None:
        assert coerce_areas([TRANSPILE]) == [TRANSPILE]

    def test_unnamed_and_malformed_entries_are_dropped(self) -> None:
        assert coerce_areas([{"paths": ["a/"]}, {"name": "  "}, None, 7]) == []
        assert coerce_areas("not a list") == []
        assert coerce_areas(None) == []

    def test_a_single_string_matcher_is_a_list_of_one(self) -> None:
        [area] = coerce_areas(
            [{"name": "A", "paths": "a/", "labels": None, "keywords": 3, "title_keywords": "t"}]
        )
        assert area.paths == ("a/",)
        assert area.labels == ()
        assert area.keywords == ()
        assert area.title_keywords == ("t",)

    def test_a_boolean_weight_is_not_a_weight(self) -> None:
        [area] = coerce_areas([{"name": "A", "weight": True}])
        assert area.weight is None
        [area] = coerce_areas([{"name": "A", "weight": 12.0}])
        assert area.weight == 12


class TestAreaMatchRendering:
    def _match(self, files: int = 2) -> AreaMatch:
        return AreaMatch(
            name="UDF transpilation",
            description="Ask about ANSI and NULL parity.",
            patterns=("*Transpil*",),
            files=tuple(f"sql/x/Transpiled{i}.scala" for i in range(files)),
            in_title=("transpil",),
            in_description=("SPARK-54783",),
            labels=("PYTHON",),
        )

    def test_why_names_the_files(self) -> None:
        why = self._match().why()
        assert why == (
            "changes sql/x/Transpiled0.scala, sql/x/Transpiled1.scala; "
            'title mentions "transpil"; description mentions "SPARK-54783"; labelled PYTHON'
        )

    def test_why_caps_the_file_list(self) -> None:
        why = self._match(files=MAX_FILES_SHOWN + 4).why()
        assert "(+4 more)" in why
        assert f"Transpiled{MAX_FILES_SHOWN}.scala" not in why

    def test_why_trusted_never_names_a_file(self) -> None:
        trusted = self._match().why_trusted()
        assert "Transpiled0.scala" not in trusted
        assert "`*Transpil*`" in trusted
        assert 'the title mentions "transpil"' in trusted

    def test_to_dict_is_the_stored_shape(self) -> None:
        stored = self._match(files=MAX_FILES_STORED + 5).to_dict()
        assert stored["name"] == "UDF transpilation"
        assert stored["why"].startswith("changes sql/x/Transpiled0.scala")
        assert len(stored["files"]) == MAX_FILES_STORED
        assert stored["auto_review"] is False

    def test_earning_review_is_the_areas_own_switch(self) -> None:
        quiet = AreaMatch(name="Python UDF runtime")
        loud = AreaMatch(name="UDF transpilation", auto_review=True)
        assert earning_review([quiet, loud]) == [loud]
        assert earning_review([quiet]) == []
        assert earning_review([]) == []

    def test_describe_matches(self) -> None:
        assert describe_matches([self._match(), AreaMatch(name="Kubernetes")]) == (
            "UDF transpilation, Kubernetes"
        )

    def test_prompt_lines_carry_the_description_and_the_trusted_reason(self) -> None:
        [line] = format_matches_for_prompt([self._match()])
        assert line.startswith("UDF transpilation: Ask about ANSI and NULL parity. (matched: ")
        assert "Transpiled0.scala" not in line

    def test_prompt_line_without_description_or_reason(self) -> None:
        assert format_matches_for_prompt([AreaMatch(name="Kubernetes")]) == ["Kubernetes"]


class TestMatchPrAreas:
    def _pr(self, **kw: object) -> SimpleNamespace:
        fields: dict[str, object] = {
            "changed_files": ["python/pyspark/sql/transpile.py"],
            "title": "t",
            "body": None,
            "labels": None,
        }
        fields.update(kw)
        return SimpleNamespace(**fields)

    def test_matches_against_the_project_config(self) -> None:
        pc = ProjectConfig(
            owner="apache",
            repo="spark",
            review_areas_of_interest=[
                "a plain descriptor — never matches",
                {"name": "UDF transpilation", "paths": ["python/pyspark/sql/transpile.py"]},
            ],
        )
        assert [m.name for m in match_pr_areas(self._pr(), pc)] == ["UDF transpilation"]

    def test_no_config_or_no_areas(self) -> None:
        assert match_pr_areas(self._pr(), None) == []
        assert match_pr_areas(self._pr(), ProjectConfig(owner="a", repo="b")) == []

    def test_a_row_with_nothing_on_it(self) -> None:
        pc = ProjectConfig(
            owner="a", repo="b", review_areas_of_interest=[{"name": "A", "keywords": ["zap"]}]
        )
        empty = self._pr(changed_files=None, title=None)
        assert match_pr_areas(empty, pc) == []
