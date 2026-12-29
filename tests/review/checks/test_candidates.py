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


class TestCompactProtocol:
    def test_the_check_output_contract_is_replaced(self) -> None:
        from franktheunicorn.review.checks.correctness import CorrectnessCheck

        system, _ = CorrectnessCheck().build_prompt("+ x", make_pr_context())
        out = apply_candidate_protocol(system)
        assert "Each finding must match this schema" not in out
        assert out.count("Return only this JSON object") == 1
        assert "logically correct" in out  # the check's own instructions stay

    def test_a_candidate_comment_is_the_models_finding(self) -> None:
        cand = _cand("core/Worker.scala:12")
        cand.update(comment="send and read race on `output` with no lock.", severity="important")
        parsed = parse_candidate_response(_response([cand], []), "concurrency", DIFF)
        [f] = parsed.findings
        assert f.body == "send and read race on `output` with no lock."
        assert f.severity == "important"
        assert parsed.promoted == 0

    def test_a_bad_severity_falls_back_to_nit(self) -> None:
        cand = _cand("a.py:3")
        cand.update(comment="The cast truncates.", severity="P2")
        [f] = parse_candidate_response(_response([cand], []), "type-semantics", "").findings
        assert f.severity == "nit"

    def test_a_comment_on_a_ruled_out_candidate_is_ignored(self) -> None:
        cand = _cand("core/Worker.scala:12", "if (closed.get()) return")
        cand.update(comment="Race on output.", severity="important")
        assert parse_candidate_response(_response([cand], []), "x", DIFF).findings == []

    def test_a_self_dismissing_comment_is_dropped(self) -> None:
        cand = _cand("a.py:3")
        cand.update(comment="This looks fine, so this is safe.", severity="nit")
        assert parse_candidate_response(_response([cand], []), "x", "").findings == []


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
        self.users: list[str] = []

    def _call_api(self, system_prompt: str, user_message: str, api_key: str) -> str:
        raise AssertionError  # pragma: no cover - metered_call is replaced

    def metered_call(self, system_prompt: str, user_message: str, **kw: object) -> str:  # type: ignore[override]
        self.systems.append(system_prompt)
        self.users.append(user_message)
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
        assert '"candidates"' in backend.users[0]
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
        assert '"candidates"' not in backend.users[0]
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
        # pr-description has a scan() of its own, which the dispatcher calls in
        # place of _run_single_check: _run's patch does not reach it. The first
        # thing it does is look the project's PR template up on GitHub. No
        # template is nothing to audit, which is all this test needs of it.
        with patch(
            "franktheunicorn.review.checks.pr_description._fetch_template", return_value=""
        ) as fetch_template:
            self._run(db_pr, {"pr-description": []}, judge=False, candidates=None)
        fetch_template.assert_called_once_with("apache", "spark")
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


class TestPrefixCacheLayout:
    """Checks share one system prompt and put their own instructions after the
    PR, so the gateway's prefix cache serves every check after the first."""

    def _prompts(self, names: list[str]) -> list[tuple[str, str]]:
        ctx = make_pr_context()
        ctx.prompt_nonce = "fixednonce"
        out = []
        for name in names:
            backend = _Backend('{"findings": []}')
            check = _get_registry()[name]()
            with patch("franktheunicorn.review.backends.get_backend", return_value=backend):
                _run_single_check(
                    check,
                    _FakePR(),  # type: ignore[arg-type]
                    DIFF,
                    ctx,
                    LLMBackendConfig(provider="openai", model="m"),
                )
            out.append((backend.systems[0], backend.users[0]))
        return out

    def test_system_prompt_is_shared_and_pr_is_the_common_prefix(self) -> None:
        (sys_a, user_a), (sys_b, user_b) = self._prompts(["correctness", "performance"])
        assert sys_a == sys_b
        header = "CHECK TO RUN"
        prefix_a, _, task_a = user_a.partition(header)
        prefix_b, _, task_b = user_b.partition(header)
        assert prefix_a == prefix_b
        assert "core/Worker.scala" in prefix_a
        assert "logically correct" in task_a
        assert "path that runs often" in task_b

    def test_without_a_shared_nonce_prompts_differ(self) -> None:
        from franktheunicorn.review.prompt import build_user_message

        ctx = make_pr_context()
        assert build_user_message("+ x", ctx) != build_user_message("+ x", ctx)
        ctx.prompt_nonce = "n1"
        assert build_user_message("+ x", ctx) == build_user_message("+ x", ctx)

    @pytest.mark.django_db
    def test_run_enabled_checks_sets_one_nonce_per_pr(self, db_pr: PullRequest) -> None:
        seen: list[str] = []

        def fake(check: BaseCheck, pr: object, diff: str, ctx: object, *a: object) -> list:
            seen.append(ctx.prompt_nonce)  # type: ignore[attr-defined]
            return []

        config = ProjectConfig(owner="apache", repo="spark", llm_checks=["correctness", "compat"])
        op = OperatorConfig(llm_backends=[LLMBackendConfig(provider="stub")])
        with patch("franktheunicorn.review.checks._run_single_check", side_effect=fake):
            run_enabled_checks(db_pr, DIFF, project_config=config, operator_config=op)
        assert len(seen) == 2
        assert seen[0] and seen[0] == seen[1]


class TestSkipReason:
    def test_issue_link_without_issue_content_is_not_called(self) -> None:
        from franktheunicorn.review.checks.issue_link import IssueLinkCheck

        ctx = make_pr_context()
        ctx.linked_issues_context = ""
        ctx.jira_context = ""
        assert IssueLinkCheck().skip_reason(ctx, DIFF)
        ctx.jira_context = "SPARK-1: make it faster"
        assert IssueLinkCheck().skip_reason(ctx, DIFF) == ""

    @pytest.mark.django_db
    def test_a_skipped_check_makes_no_call_and_records_no_run(self, db_pr: PullRequest) -> None:
        config = ProjectConfig(owner="apache", repo="spark", llm_checks=["issue-link"])
        op = OperatorConfig(llm_backends=[LLMBackendConfig(provider="stub")])
        with (
            patch("franktheunicorn.review.drafter.fetch_linked_issues_context", return_value=""),
            patch("franktheunicorn.review.checks._run_single_check") as run,
        ):
            run_enabled_checks(db_pr, DIFF, project_config=config, operator_config=op)
        run.assert_not_called()
        db_pr.refresh_from_db()
        assert "check:issue-link" not in (db_pr.agent_runs or {})


SCOPE_DIFF = (
    "diff --git a/sql/core/src/main/Foo.scala b/sql/core/src/main/Foo.scala\n+val x = 1\n"
    "diff --git a/sql/core/src/test/FooSuite.scala b/sql/core/src/test/FooSuite.scala\n+test\n"
    "diff --git a/python/pyspark/tests/test_foo.py b/python/pyspark/tests/test_foo.py\n+t\n"
)


class TestSourceScope:
    def test_test_sections_are_dropped(self) -> None:
        from franktheunicorn.review.checks import source_sections

        scoped, dropped = source_sections(SCOPE_DIFF)
        assert dropped == 2
        assert "Foo.scala" in scoped
        assert "FooSuite" not in scoped
        assert "test_foo" not in scoped

    def test_context_loses_test_files_and_the_prompt_says_so(self) -> None:
        from franktheunicorn.review.checks import _source_scope

        ctx = make_pr_context(
            full_file_context=(
                "## Full files\n\n### sql/core/src/main/Foo.scala\n```scala\nsrc\n```\n\n"
                "### sql/core/src/test/FooSuite.scala\n```scala\nsuite\n```"
            )
        )
        diff, scoped = _source_scope(SCOPE_DIFF, ctx)
        assert "2 test file(s) in this PR are omitted" in diff
        assert "Foo.scala" in scoped.full_file_context
        assert "FooSuite" not in scoped.full_file_context
        assert ctx.full_file_context.count("###") == 2  # the original is untouched

    def test_code_checks_are_source_scoped_and_test_checks_are_not(self) -> None:
        reg = _get_registry()
        for name in ("correctness", "concurrency", "performance", "failure-path", "compat"):
            assert reg[name].diff_scope == "source", name
        for name in ("coverage", "test-pinning", "build-wiring", "doc-accuracy", "security"):
            assert reg[name].diff_scope == "all", name

    @pytest.mark.django_db
    def test_a_test_only_pr_skips_source_checks(self, db_pr: PullRequest) -> None:
        test_only = (
            "diff --git a/sql/core/src/test/FooSuite.scala b/sql/core/src/test/FooSuite.scala\n"
            "+test\n"
        )
        seen: list[str] = []

        def fake(check: BaseCheck, *a: object) -> list:
            seen.append(check.name)
            return []

        config = ProjectConfig(
            owner="apache", repo="spark", llm_checks=["correctness", "test-pinning"]
        )
        op = OperatorConfig(llm_backends=[LLMBackendConfig(provider="stub")])
        with patch("franktheunicorn.review.checks._run_single_check", side_effect=fake):
            run_enabled_checks(db_pr, test_only, project_config=config, operator_config=op)
        assert seen == ["test-pinning"]

    def test_the_source_prompt_omits_tests(self) -> None:
        from franktheunicorn.review.checks.correctness import CorrectnessCheck

        backend = _Backend('{"candidates": []}')
        with patch("franktheunicorn.review.backends.get_backend", return_value=backend):
            _run_single_check(
                CorrectnessCheck(),
                _FakePR(),  # type: ignore[arg-type]
                SCOPE_DIFF,
                make_pr_context(),
                LLMBackendConfig(provider="openai", model="m"),
            )
        assert "FooSuite" not in backend.users[0]
        assert "Foo.scala" in backend.users[0]


class TestDiffGates:
    from franktheunicorn.review.checks.diff_gates import gate_skip_reason as _gate

    PLAIN = (
        "diff --git a/sql/core/src/main/Foo.scala b/sql/core/src/main/Foo.scala\n"
        "--- a/sql/core/src/main/Foo.scala\n+++ b/sql/core/src/main/Foo.scala\n"
        "@@ -1,1 +1,1 @@\n-  val x = a + b\n+  val x = a - b\n"
    )

    @pytest.mark.parametrize(
        ("check", "line"),
        [
            ("config-docs", '+  buildConf("spark.sql.foo.enabled")'),
            ("error-framework", "+    throw new SparkException(msg)"),
            ("platform", "+    val pb = new ProcessBuilder(cmd)"),
            ("observability", '+    logWarning("lookup took too long")'),
        ],
    )
    def test_a_line_in_the_subject_runs_the_check(self, check: str, line: str) -> None:
        from franktheunicorn.review.checks.diff_gates import gate_skip_reason

        assert gate_skip_reason(check, self.PLAIN) != ""
        assert gate_skip_reason(check, self.PLAIN + line + "\n") == ""

    def test_a_path_in_the_subject_runs_the_check(self) -> None:
        from franktheunicorn.review.checks.diff_gates import gate_skip_reason

        rules = self.PLAIN.replace("sql/core/src/main/Foo", "sql/catalyst/optimizer/Foo")
        assert gate_skip_reason("plan-rules", self.PLAIN) != ""
        assert gate_skip_reason("plan-rules", rules) == ""

    def test_build_wiring_runs_for_a_new_file(self) -> None:
        from franktheunicorn.review.checks.diff_gates import gate_skip_reason

        added = self.PLAIN.replace("--- a/", "new file mode 100644\n--- a/", 1)
        assert gate_skip_reason("build-wiring", self.PLAIN) != ""
        assert gate_skip_reason("build-wiring", added) == ""

    def test_an_empty_diff_never_skips(self) -> None:
        from franktheunicorn.review.checks.diff_gates import GATES, gate_skip_reason

        for check in GATES:
            assert gate_skip_reason(check, "") == ""

    def test_ungated_checks_always_run(self) -> None:
        from franktheunicorn.review.checks.diff_gates import gate_skip_reason

        assert gate_skip_reason("correctness", self.PLAIN) == ""

    def test_removed_lines_count(self) -> None:
        # Deleting the last raise of a condition is error-framework's subject.
        from franktheunicorn.review.checks.diff_gates import gate_skip_reason

        removed = self.PLAIN + "-    raise PySparkValueError(errorClass='X')\n"
        assert gate_skip_reason("error-framework", removed) == ""


@pytest.mark.django_db
class TestInputReuse:
    BASE = (
        "diff --git a/core/Worker.scala b/core/Worker.scala\n"
        "--- a/core/Worker.scala\n+++ b/core/Worker.scala\n"
        "@@ -10,3 +10,4 @@ class Worker {\n   ctx\n+  private var output: ByteBuffer = null\n"
        "diff --git a/core/src/test/WorkerSuite.scala b/core/src/test/WorkerSuite.scala\n"
        "--- a/core/src/test/WorkerSuite.scala\n+++ b/core/src/test/WorkerSuite.scala\n"
        '@@ -1,1 +1,2 @@\n+  test("a")\n'
    )

    def _run(
        self,
        pr: PullRequest,
        diff: str,
        *,
        force: bool = False,
        areas: list[object] | None = None,
    ) -> list[str]:
        asked: list[str] = []

        def fake(check: BaseCheck, *a: object) -> list:
            asked.append(check.name)
            return []

        config = ProjectConfig(
            owner="apache",
            repo="spark",
            llm_checks=["correctness", "test-pinning"],
            review_areas_of_interest=areas or [],
        )
        op = OperatorConfig(llm_backends=[LLMBackendConfig(provider="stub")])
        with patch("franktheunicorn.review.checks._run_single_check", side_effect=fake):
            run_enabled_checks(pr, diff, project_config=config, operator_config=op, force=force)
        pr.refresh_from_db()
        return asked

    def test_same_input_is_not_asked_again_but_is_recorded(self, db_pr: PullRequest) -> None:
        assert self._run(db_pr, self.BASE) == ["correctness", "test-pinning"]
        db_pr.head_sha = "newhead"
        db_pr.save(update_fields=["head_sha"])
        assert self._run(db_pr, self.BASE) == []
        run = db_pr.agent_runs["check:correctness"]
        assert run["reused"] is True
        assert run["head_sha"] == "newhead"

    def test_a_rebase_that_moves_hunks_is_the_same_input(self, db_pr: PullRequest) -> None:
        self._run(db_pr, self.BASE)
        rebased = self.BASE.replace("@@ -10,3 +10,4 @@", "@@ -42,3 +42,4 @@").replace(
            "   ctx\n", "   other context\n"
        )
        assert self._run(db_pr, rebased) == []

    def test_a_test_only_push_reasks_only_the_test_check(self, db_pr: PullRequest) -> None:
        self._run(db_pr, self.BASE)
        pushed = self.BASE.replace('test("a")', 'test("b")')
        assert pushed != self.BASE
        assert self._run(db_pr, pushed) == ["test-pinning"]

    def test_a_source_change_reasks_both(self, db_pr: PullRequest) -> None:
        self._run(db_pr, self.BASE)
        pushed = self.BASE.replace("= null", "= ByteBuffer.allocate(8)")
        assert sorted(self._run(db_pr, pushed)) == ["correctness", "test-pinning"]

    def test_force_asks_everything(self, db_pr: PullRequest) -> None:
        self._run(db_pr, self.BASE)
        assert self._run(db_pr, self.BASE, force=True) == ["correctness", "test-pinning"]

    def test_a_failed_run_is_asked_again(self, db_pr: PullRequest) -> None:
        self._run(db_pr, self.BASE)
        runs = dict(db_pr.agent_runs)
        runs["check:correctness"] = {**runs["check:correctness"], "status": "failed"}
        PullRequest.objects.filter(pk=db_pr.pk).update(agent_runs=runs)
        db_pr.refresh_from_db()
        assert self._run(db_pr, self.BASE) == ["correctness"]

    # db_pr changes sql/catalyst/rules/Optimizer.scala and README.md.
    OPTIMIZER_AREA = {"name": "Optimizer", "paths": ["sql/catalyst/"]}

    def test_a_newly_matched_area_of_interest_asks_again(self, db_pr: PullRequest) -> None:
        # Every check reads the matched areas in the user message, so a PR that
        # starts matching one has not been asked this question yet.
        self._run(db_pr, self.BASE)
        with_area = self._run(db_pr, self.BASE, areas=[self.OPTIMIZER_AREA])
        assert sorted(with_area) == ["correctness", "test-pinning"]
        assert self._run(db_pr, self.BASE, areas=[self.OPTIMIZER_AREA]) == []

    def test_an_area_the_pr_does_not_match_asks_nothing(self, db_pr: PullRequest) -> None:
        self._run(db_pr, self.BASE)
        elsewhere = {"name": "Kubernetes", "paths": ["resource-managers/"]}
        assert self._run(db_pr, self.BASE, areas=[elsewhere, "shuffle — flag it"]) == []

    def test_without_a_matched_area_the_fingerprint_is_what_it_always_was(self) -> None:
        """The fingerprints are stored on every reviewed PR. A part hashed
        unconditionally would change all of them at once, and the next cycle
        would re-ask every check on every open PR."""
        import hashlib

        from franktheunicorn.review.checks import _input_fingerprint

        class Recorder:
            def __init__(self) -> None:
                self.parts: list[bytes] = []

            def update(self, data: bytes) -> None:
                self.parts.append(data)

            def hexdigest(self) -> str:
                return hashlib.md5(b"".join(self.parts)).hexdigest()

        def record(ctx: object) -> list[bytes]:
            recorder = Recorder()
            with patch("hashlib.sha256", return_value=recorder):
                _input_fingerprint(_get_registry()["correctness"](), self.BASE, ctx)
            return recorder.parts

        plain = record(make_pr_context())
        matched = record(make_pr_context(matched_areas_of_interest=["Optimizer", "AQE"]))
        # Seven fixed parts, each followed by a separator, then a path and its
        # changed text for the one source section.
        fixed = 7 * 2
        assert plain.count(b"\0") == 7 + 2
        # The areas are one more part, after the fixed ones — and only then.
        assert matched == [*plain[:fixed], b"Optimizer\nAQE", b"\0", *plain[fixed:]]


def test_every_candidate_first_check_has_a_category() -> None:
    """A candidate finding is titled with its check's name; that name must map back."""
    from franktheunicorn.review.checks import _get_registry

    for name, cls in _get_registry().items():
        if cls.candidate_first:
            assert _derive_category(name) != "other", name
    assert _derive_category("coverage") == "test-coverage"
