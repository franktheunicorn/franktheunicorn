"""Candidate-first checks: protocol, promotion backstop, diff ordering, judge pass,
and the performance / compat / failure-path checks."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from franktheunicorn.config.models import (
    JudgeConfig,
    LLMBackendConfig,
    OperatorConfig,
    ProjectConfig,
)
from franktheunicorn.core.models import PullRequest, ReviewDraft
from franktheunicorn.review.backends.base import BaseLLMBackend, ReviewFinding
from franktheunicorn.review.checks import (
    BaseCheck,
    _get_registry,
    _prioritise_files,
    _run_single_check,
    run_enabled_checks,
)
from franktheunicorn.review.checks.build_wiring import BuildWiringCheck
from franktheunicorn.review.checks.candidates import (
    CANDIDATE_PROTOCOL,
    apply_candidate_protocol,
    is_comment_rule_out,
    parse_candidate_response,
)
from franktheunicorn.review.checks.compat import CompatCheck
from franktheunicorn.review.checks.failure_path import FailurePathCheck
from franktheunicorn.review.checks.observability import ObservabilityCheck
from franktheunicorn.review.checks.performance import PerformanceCheck
from franktheunicorn.review.checks.plan_rules import PlanRulesCheck
from franktheunicorn.review.checks.platform import PlatformCheck
from franktheunicorn.review.checks.relevance import check_applies
from franktheunicorn.review.checks.type_semantics import TypeSemanticsCheck
from franktheunicorn.review.drafter import _derive_category
from franktheunicorn.review.judge import JudgeVerdict
from tests.conftest import make_pr_context

DIFF = """\
diff --git a/core/Worker.scala b/core/Worker.scala
--- a/core/Worker.scala
+++ b/core/Worker.scala
@@ -10,3 +10,6 @@
+  // The worker is used from one thread at a time, except destroy.
+  private var output: ByteBuffer = null
+  if (closed.get()) return
"""


def _response(candidates: list[dict[str, str]], findings: list[dict[str, object]]) -> str:
    return json.dumps({"candidates": candidates, "findings": findings})


def _cand(where: str, ruled_out_by: str = "", outcome: str = "output is overwritten") -> dict:
    return {
        "where": where,
        "trigger": "A kill thread calls send while read runs",
        "outcome": outcome,
        "ruled_out_by": ruled_out_by,
    }


CANDIDATE_FIRST = sorted(n for n, cls in _get_registry().items() if cls.candidate_first)


class TestProtocol:
    @pytest.mark.parametrize("name", CANDIDATE_FIRST)
    def test_every_empty_array_exit_is_removed(self, name: str) -> None:
        # The exits are what the model took instead of reading the diff; a
        # leftover one would quietly undo the protocol for that check.
        check = _get_registry()[name]()
        system, _user = check.build_prompt("+ x", make_pr_context())
        out = apply_candidate_protocol(system)
        assert "empty findings array" not in out
        assert 'If you have no findings, return: {"findings": []}' not in out
        assert out.endswith(CANDIDATE_PROTOCOL.rstrip() + "\n") or CANDIDATE_PROTOCOL in out

    def test_the_metadata_checks_stay_off(self) -> None:
        # A PR description has no "ways this could break".
        reg = _get_registry()
        for name in ("pr-description", "issue-link", "security-disclosure", "design"):
            assert not reg[name].candidate_first

    def test_the_gap_checks_are_on(self) -> None:
        for name in ("correctness", "concurrency", "edge-case", "doc-accuracy", "test-pinning"):
            assert name in CANDIDATE_FIRST


class TestPromotion:
    def test_an_unruled_candidate_becomes_a_finding(self) -> None:
        parsed = parse_candidate_response(
            _response([_cand("core/Worker.scala:12")], []), "concurrency", DIFF
        )
        assert parsed.promoted == 1
        [f] = parsed.findings
        assert (f.file_path, f.line_number) == ("core/Worker.scala", 12)
        assert f.title == "concurrency"
        assert f.severity == "nit"
        assert f.body.startswith("output is overwritten — when a kill thread")

    def test_a_code_line_rules_it_out(self) -> None:
        parsed = parse_candidate_response(
            _response([_cand("core/Worker.scala:12", "if (closed.get()) return")], []),
            "concurrency",
            DIFF,
        )
        assert parsed.findings == []
        assert parsed.promoted == 0

    def test_a_comment_does_not_rule_it_out(self) -> None:
        # The measured failure: the model quotes the code's own doc comment as
        # proof, which is the claim being checked.
        quote = "The worker is used from one thread at a time, except destroy."
        parsed = parse_candidate_response(
            _response([_cand("core/Worker.scala:12", quote)], []), "concurrency", DIFF
        )
        assert parsed.promoted == 1
        assert parsed.comment_rule_outs == 1

    def test_a_quote_that_is_itself_a_comment(self) -> None:
        assert is_comment_rule_out("// only one thread", "")
        assert is_comment_rule_out("# guarded upstream", "")
        assert not is_comment_rule_out("lock.synchronized { send() }", "")
        assert not is_comment_rule_out("", DIFF)

    def test_a_model_finding_nearby_covers_it(self) -> None:
        finding = {
            "file_path": "core/Worker.scala",
            "line_number": 14,
            "title": "concurrency",
            "body": "send and read race on output.",
            "severity": "important",
        }
        parsed = parse_candidate_response(
            _response([_cand("core/Worker.scala:12")], [finding]), "concurrency", DIFF
        )
        assert len(parsed.findings) == 1
        assert parsed.promoted == 0

    def test_a_self_dismissing_outcome_is_not_promoted(self) -> None:
        for outcome in (
            "This is likely safe but worth noting",
            "which is the expected cleanup path",
            "The loop exits correctly, so this is safe",
            "The test is registered in the module map, so it should run in CI",
            "The class is added to __all__, so it is exported correctly",
        ):
            parsed = parse_candidate_response(
                _response([_cand("core/Worker.scala:12", outcome=outcome)], []), "x", DIFF
            )
            assert parsed.findings == [], outcome

    def test_a_negated_outcome_is_still_promoted(self) -> None:
        parsed = parse_candidate_response(
            _response(
                [_cand("modules.py:10", outcome="The new test is not registered in any module")],
                [],
            ),
            "build-wiring",
            DIFF,
        )
        assert parsed.promoted == 1

    def test_where_without_a_line(self) -> None:
        parsed = parse_candidate_response(
            _response([_cand("`core/Worker.scala`")], []), "edge-case", DIFF
        )
        [f] = parsed.findings
        assert f.file_path == "core/Worker.scala"
        assert f.line_number is None

    def test_prose_or_a_plain_array_yields_no_candidates(self) -> None:
        for raw in ("not json at all", '{"findings": []}', "[]"):
            parsed = parse_candidate_response(raw, "x", DIFF)
            assert parsed.candidates == []
            assert parsed.findings == []

    def test_fenced_json(self) -> None:
        raw = "```json\n" + _response([_cand("a.py:1")], []) + "\n```"
        assert parse_candidate_response(raw, "x", "").promoted == 1


class TestPrioritiseFiles:
    DIFF = (
        "diff --git a/python/tests/test_a.py b/python/tests/test_a.py\n+t\n"
        "diff --git a/docs/guide.md b/docs/guide.md\n+d\n"
        "diff --git a/sql/core/src/main/Foo.scala b/sql/core/src/main/Foo.scala\n+s\n"
        "diff --git a/sql/core/src/test/FooSuite.scala b/sql/core/src/test/FooSuite.scala\n+u\n"
    )

    def _order(self, diff: str) -> list[str]:
        return [line.split(" b/")[1] for line in diff.splitlines() if line.startswith("diff --git")]

    def test_source_then_docs_then_tests(self) -> None:
        assert self._order(_prioritise_files(self.DIFF, tests_first=False)) == [
            "sql/core/src/main/Foo.scala",
            "docs/guide.md",
            "python/tests/test_a.py",
            "sql/core/src/test/FooSuite.scala",
        ]

    def test_tests_first_for_the_test_checks(self) -> None:
        assert self._order(_prioritise_files(self.DIFF, tests_first=True))[:2] == [
            "python/tests/test_a.py",
            "sql/core/src/test/FooSuite.scala",
        ]

    def test_nothing_is_lost(self) -> None:
        out = _prioritise_files(self.DIFF, tests_first=False)
        assert sorted(out.splitlines()) == sorted(self.DIFF.splitlines())

    def test_truncation_keeps_the_source(self) -> None:
        from franktheunicorn.review.checks import _cap_diff_for_checks

        tests = "diff --git a/python/tests/test_a.py b/python/tests/test_a.py\n" + "+t\n" * 60_000
        src = "diff --git a/sql/main/Foo.scala b/sql/main/Foo.scala\n+the change\n"
        capped = _cap_diff_for_checks(tests + src, make_pr_context())
        assert "+the change" in capped


class _Backend(BaseLLMBackend):
    def __init__(self, response: str) -> None:
        super().__init__(LLMBackendConfig(provider="openai", model="m"))
        self.response = response
        self.systems: list[str] = []

    def _call_api(self, system_prompt: str, user_message: str, api_key: str) -> str:
        raise AssertionError  # pragma: no cover - metered_call is replaced

    def metered_call(self, system_prompt: str, user_message: str, **kw: object) -> str:  # type: ignore[override]
        self.systems.append(system_prompt)
        return self.response


class _FakePR:
    project_id = 1
    pk = 1
    number = 1


class TestSingleCheck:
    def test_candidate_first_check_gets_the_protocol_and_counts(self) -> None:
        from franktheunicorn.review.checks.concurrency import ConcurrencyCheck

        backend = _Backend(_response([_cand("core/Worker.scala:12"), _cand("b.py:1", "x = 1")], []))
        check = ConcurrencyCheck()
        with patch("franktheunicorn.review.backends.get_backend", return_value=backend):
            findings = _run_single_check(
                check,
                _FakePR(),  # type: ignore[arg-type]
                DIFF,
                make_pr_context(),
                LLMBackendConfig(provider="openai", model="m"),
            )
        assert '"candidates"' in backend.systems[0]
        assert check.last_candidate_count == 2
        assert len(findings) == 1  # b.py's was ruled out by a code line

    def test_other_checks_are_untouched(self) -> None:
        from franktheunicorn.review.checks.pr_description import PRDescriptionCheck

        backend = _Backend('{"findings": []}')
        check = PRDescriptionCheck()
        with patch("franktheunicorn.review.backends.get_backend", return_value=backend):
            _run_single_check(
                check,
                _FakePR(),  # type: ignore[arg-type]
                DIFF,
                make_pr_context(),
                LLMBackendConfig(provider="openai", model="m"),
            )
        assert '"candidates"' not in backend.systems[0]
        assert check.last_candidate_count is None


def _finding(body: str) -> ReviewFinding:
    return ReviewFinding(
        file_path="core/Worker.scala", line_number=12, title="x", body=body, severity="important"
    )


@pytest.mark.django_db
class TestRunnerIntegration:
    def _run(
        self,
        pr: PullRequest,
        per_check: dict[str, list[ReviewFinding]],
        *,
        judge: bool,
        candidates: int | None = 3,
    ) -> list[ReviewDraft]:
        config = ProjectConfig(
            owner="apache", repo="spark", llm_checks=list(per_check), tone_guard_enabled=False
        )
        op_config = OperatorConfig(
            llm_backends=[LLMBackendConfig(provider="stub")],
            judge=JudgeConfig(enabled=judge),
        )

        def fake(check: BaseCheck, *args: object) -> list[ReviewFinding]:
            check.last_candidate_count = candidates
            return list(per_check[check.name])

        with patch("franktheunicorn.review.checks._run_single_check", side_effect=fake):
            return run_enabled_checks(pr, DIFF, project_config=config, operator_config=op_config)

    def test_candidate_count_is_recorded(self, db_pr: PullRequest) -> None:
        self._run(db_pr, {"correctness": []}, judge=False, candidates=4)
        db_pr.refresh_from_db()
        run = db_pr.agent_runs["check:correctness"]
        assert run["findings"] == 0
        assert run["candidates"] == 4

    def test_a_non_candidate_check_records_no_count(self, db_pr: PullRequest) -> None:
        self._run(db_pr, {"pr-description": []}, judge=False, candidates=None)
        db_pr.refresh_from_db()
        assert "candidates" not in db_pr.agent_runs["check:pr-description"]

    def test_one_judge_call_across_checks_and_drops_land_per_check(
        self, db_pr: PullRequest
    ) -> None:
        per_check = {
            "correctness": [_finding("Inverted guard drops the last row.")],
            "concurrency": [_finding("send and read race on output.")],
        }
        calls: list[int] = []

        def fake_judge(findings: list[ReviewFinding], *a: object, **kw: object) -> list:
            calls.append(len(findings))
            # Drop the first (correctness), keep the second.
            return [
                JudgeVerdict(keep=i != 0, reason="", tier="batch") for i in range(len(findings))
            ]

        with patch("franktheunicorn.review.judge.judge_findings", side_effect=fake_judge):
            drafts = self._run(db_pr, per_check, judge=True)
        assert calls == [2]
        assert [d.backend_used for d in drafts] == ["check:concurrency"]

    def test_judge_off_keeps_everything(self, db_pr: PullRequest) -> None:
        per_check = {"correctness": [_finding("Inverted guard drops the last row.")]}
        with patch("franktheunicorn.review.judge.judge_findings") as judge:
            drafts = self._run(db_pr, per_check, judge=False)
        judge.assert_not_called()
        assert len(drafts) == 1


NEW_CHECKS = [
    (PerformanceCheck, "performance", "code"),
    (CompatCheck, "compat", "config"),
    (FailurePathCheck, "failure-path", "code"),
    (TypeSemanticsCheck, "type-semantics", "code"),
    (PlanRulesCheck, "plan-rules", "code"),
    (PlatformCheck, "platform", "code"),
    (ObservabilityCheck, "observability", "code"),
    (BuildWiringCheck, "build-wiring", "config"),
]


class TestNewChecks:
    @pytest.mark.parametrize(("cls", "key", "_kind"), NEW_CHECKS)
    def test_registered_and_candidate_first(self, cls: type, key: str, _kind: str) -> None:
        assert _get_registry()[key] is cls
        assert cls.candidate_first

    @pytest.mark.parametrize(("cls", "key", "_kind"), NEW_CHECKS)
    def test_prompt_pins_category_and_schema(self, cls: type, key: str, _kind: str) -> None:
        system, user = cls().build_prompt("+ x", make_pr_context(pr_number=7))
        assert f'Set category to "{key}"' in system
        assert "file_path" in system
        assert "PR #7" in user

    @pytest.mark.parametrize(("_cls", "key", "_kind"), NEW_CHECKS)
    def test_category_maps_back(self, _cls: type, key: str, _kind: str) -> None:
        assert _derive_category(key) == key

    @pytest.mark.parametrize(("_cls", "key", "kind"), NEW_CHECKS)
    def test_skipped_on_docs_only(self, _cls: type, key: str, kind: str) -> None:
        assert not check_applies(key, ["docs/guide.md"])
        sample = "src/Foo.scala" if kind == "code" else "conf/defaults.yaml"
        assert check_applies(key, [sample])

    def test_known_to_config(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level("WARNING"):
            ProjectConfig(owner="a", repo="b", llm_checks=["performance", "compat", "failure-path"])
        assert "Unknown llm_check" not in caplog.text


def test_test_pinning_asks_about_unpinned_settings() -> None:
    from franktheunicorn.review.checks.test_pinning import TestPinningCheck

    system, _user = TestPinningCheck().build_prompt("+ x", make_pr_context())
    assert "does not pin" in system
