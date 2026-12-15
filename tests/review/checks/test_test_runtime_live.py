"""The test-runtime check against a real model, on the SPARK-62997 PRs.

The measurement in docs/spark-test-runtime-review.md, kept runnable. Each of
the five PRs (fixtures/test_runtime) is asked about twice:

- **planted**: the diff reversed, so it puts the slow test back, under a
  neutral title. A finding that survives consolidation's filters is a catch.
- **original**: the PR as written, which makes the test cheaper. Any
  surviving finding is a false one.

Live runs go through the route the check really takes, ``check:test-runtime``
to the ``thinking`` tier, with that tier on qwen3.8-27b at llm.apache.org
(``LLMAO_TEST_MODEL`` / ``LLMAO_BASE_URL`` override). Measured 5/5 and 0; the
bar below allows one miss and one false finding, because a sampled model
varies run to run.

Without ``LLMAO_KEY`` (the llm.apache.org key, by the name the example
operator.yaml gives it) the live test is skipped, and also when the gateway
refuses the key or cannot be reached: the worker's own boot probe decides.
The rest runs everywhere: the fixtures pass the gate both ways, and the same
harness scores a scripted stub, so nothing here rots while the key is absent.
``-m "not live_llm"`` leaves the live test out even with the key.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

import pytest

from franktheunicorn.config.model_routing import routed_backend
from franktheunicorn.config.models import LLMBackendConfig, OperatorConfig
from franktheunicorn.review.backends.base import BaseLLMBackend, PRContext, ReviewFinding
from franktheunicorn.review.backends.stub_backend import StubBackend
from franktheunicorn.review.checks import _run_single_check
from franktheunicorn.review.checks.consolidate import off_topic
from franktheunicorn.review.checks.test_runtime import TestRuntimeCheck, is_ci_test_path
from tests.conftest import make_pr_context

if TYPE_CHECKING:
    from franktheunicorn.core.models import PullRequest

FIXTURES = Path(__file__).parent / "fixtures" / "test_runtime"

LIVE_KEY_ENV = "LLMAO_KEY"
LIVE_BASE_URL = os.environ.get("LLMAO_BASE_URL", "https://llm.apache.org/v1")
LIVE_MODEL = os.environ.get("LLMAO_TEST_MODEL", "qwen3.8-27b")
#: llm.apache.org allows four requests in flight per key and 429s the fifth.
LIVE_PARALLEL = 4

#: Neutral wording for a planted case: the title must not say "slow".
PLANTED_TITLE = "[SPARK-00000][TEST] Update {subject}"
PLANTED_BODY = "### What changes were proposed in this pull request?\n\nUpdate the test.\n"


@dataclass(frozen=True)
class Case:
    kind: str  # "planted" | "original"
    number: int
    diff: str
    title: str
    body: str

    @property
    def label(self) -> str:
        return f"{self.kind} #{self.number}"


def reverse(diff: str) -> str:
    """The diff that undoes *diff*: a PR putting back what it removed."""
    out = []
    for line in diff.splitlines():
        hunk = re.match(r"^@@ -(\S+) \+(\S+) @@(.*)$", line)
        if hunk:
            out.append(f"@@ -{hunk.group(2)} +{hunk.group(1)} @@{hunk.group(3)}")
        elif line.startswith(("+++", "---")):
            out.append(line)
        elif line.startswith("+"):
            out.append("-" + line[1:])
        elif line.startswith("-"):
            out.append("+" + line[1:])
        else:
            out.append(line)
    return "\n".join(out) + "\n"


def cases() -> list[Case]:
    out = []
    for pr in json.loads((FIXTURES / "prs.json").read_text()):
        diff = (FIXTURES / f"{pr['number']}.diff").read_text()
        title = PLANTED_TITLE.format(subject=pr["subject"])
        out.append(Case("planted", pr["number"], reverse(diff), title, PLANTED_BODY))
        out.append(Case("original", pr["number"], diff, pr["title"], pr["body"]))
    return out


def context(case: Case) -> PRContext:
    return make_pr_context(
        pr_title=case.title,
        pr_body=case.body,
        pr_author="contributor",
        pr_number=case.number,
        test_expectations="",
    )


class _NoCostPR:
    """What _run_single_check reads off a PR; no project, so no CostRecord row."""

    project_id = None
    pk = None
    number = 0


@dataclass
class Score:
    caught: list[str]
    missed: list[str]
    false: list[str]
    errors: list[str]

    def report(self) -> str:
        return (
            f"planted caught {len(self.caught)}/{len(self.caught) + len(self.missed)} "
            f"(missed: {self.missed}); false findings on originals: {self.false}; "
            f"errors: {self.errors}"
        )


def kept(findings: list[ReviewFinding], diff: str) -> list[ReviewFinding]:
    """Findings consolidation keeps, on a file the diff touches."""
    paths = set(re.findall(r"^\+\+\+ b/(\S+)", diff, re.MULTILINE))
    return [f for f in findings if f.file_path in paths and not off_topic("test-runtime", f)]


def score(backend: LLMBackendConfig, parallel: int = 1) -> Score:
    """Ask the check about every case through *backend* and count the answers."""

    def ask(case: Case) -> tuple[Case, list[ReviewFinding] | str]:
        try:
            pr = cast("PullRequest", _NoCostPR())
            findings = _run_single_check(TestRuntimeCheck(), pr, case.diff, context(case), backend)
        except Exception as exc:  # a failed call is reported, not counted as clean
            return case, f"{case.label}: {type(exc).__name__}: {exc}"
        return case, kept(findings, case.diff)

    result = Score([], [], [], [])
    with ThreadPoolExecutor(max_workers=parallel) as pool:
        for case, answer in pool.map(ask, cases()):
            if isinstance(answer, str):
                result.errors.append(answer)
            elif case.kind == "planted":
                (result.caught if answer else result.missed).append(case.label)
            elif answer:
                result.false.extend(f"{case.label}: {f.title}" for f in answer)
    return result


# ---------------------------------------------------------------------------
# Deterministic: runs with or without a key
# ---------------------------------------------------------------------------


def test_the_fixtures_are_the_five_spark_62997_prs() -> None:
    numbers = sorted({case.number for case in cases()})
    assert numbers == [61376, 61377, 61378, 61533, 61534]


@pytest.mark.parametrize("case", cases(), ids=lambda c: c.label)
def test_every_case_reaches_the_model(case: Case) -> None:
    """Both directions pass the gate and touch a CI test file, so the live
    numbers measure the prompt rather than a gate that never asked."""
    assert TestRuntimeCheck().skip_reason(context(case), case.diff) == ""
    assert any(is_ci_test_path(p) for p in re.findall(r"^\+\+\+ b/(\S+)", case.diff, re.M))


def test_reverse_swaps_the_change_and_round_trips() -> None:
    diff = (FIXTURES / "61533.diff").read_text()
    planted = reverse(diff)
    assert "+    val repeatedValues = List.fill(10000)(wkbValues).flatten" in planted
    assert "-    val repeatedValues = List.fill(1000)(wkbValues).flatten" in planted
    assert reverse(planted) == diff


def test_the_check_routes_to_the_thinking_tier() -> None:
    backend = _live_backend()
    assert backend.model == LIVE_MODEL
    assert backend.base_url == LIVE_BASE_URL
    assert backend.api_key_env == LIVE_KEY_ENV


class _ScriptedBackend(StubBackend):
    """Answers the way the measured model did: one on-topic finding on the
    test file a planted case changes, nothing on an original. Scores the
    harness, not a model."""

    def _call_api(self, system_prompt: str, user_message: str, api_key: str) -> str:
        del api_key
        # Read both halves: the prefix-cache relayout decides where the diff goes.
        prompt = f"{system_prompt}\n{user_message}"
        if "SPARK-00000" not in prompt:
            return '{"findings": []}'
        path = re.search(r"^\+\+\+ b/(\S+)", prompt, re.MULTILINE)
        finding = {
            "file_path": path.group(1) if path else "",
            "line_number": 1,
            "title": "test-runtime: the test now processes ten times the records",
            "body": "This multiplies the records the test runs per batch; a smaller count "
            "still proves the behavior.",
            "severity": "important",
            "confidence": 0.8,
        }
        return json.dumps({"findings": [finding]})


def _patched_backend(cls: type[BaseLLMBackend]) -> Callable[[LLMBackendConfig], BaseLLMBackend]:
    return lambda config: cls(config)


def test_the_harness_scores_a_scripted_model() -> None:
    stub = LLMBackendConfig(provider="stub")
    with patch("franktheunicorn.review.backends.get_backend", _patched_backend(_ScriptedBackend)):
        result = score(stub)
    assert result.errors == []
    assert len(result.caught) == 5 and result.missed == [] and result.false == [], result.report()


def test_a_model_that_answers_nothing_scores_zero() -> None:
    """The plain stub's completion is not JSON: zero findings, so zero caught.
    A harness that counted that as a catch would pass any model."""
    with patch("franktheunicorn.review.backends.get_backend", _patched_backend(StubBackend)):
        result = score(LLMBackendConfig(provider="stub"))
    assert result.caught == [] and len(result.missed) == 5, result.report()


# ---------------------------------------------------------------------------
# Live: llm.apache.org
# ---------------------------------------------------------------------------


def _live_backend() -> LLMBackendConfig:
    """The thinking tier as the example operator.yaml defines it, reached the
    way the worker reaches it: routed, connection inherited from llm_backends[0]."""
    config = OperatorConfig.model_validate(
        {
            "llm_backends": [
                {
                    "provider": "openai",
                    "model": "gemma4-26b",
                    "base_url": LIVE_BASE_URL,
                    "api_key_env": LIVE_KEY_ENV,
                }
            ],
            "model_routing": {
                "tiers": {"thinking": {"model": LIVE_MODEL, "temperature": 0.2, "max_tokens": 8192}}
            },
        }
    )
    backend = routed_backend(config, "check:test-runtime")
    assert backend is not None
    return backend


@pytest.fixture(scope="module")
def live_backend() -> LLMBackendConfig:
    if not os.environ.get(LIVE_KEY_ENV):
        pytest.skip(f"{LIVE_KEY_ENV} is not set: no llm.apache.org key, so no live model call")
    from franktheunicorn.review.backends.preflight import probe_llm_backend

    backend = _live_backend()
    probe = probe_llm_backend(backend)
    if probe.probed and not probe.ok:
        pytest.skip(f"{LIVE_BASE_URL} did not take {LIVE_KEY_ENV}: {probe.reason}")
    return backend


@pytest.mark.live_llm
def test_live_model_catches_the_planted_slow_tests(live_backend: LLMBackendConfig) -> None:
    result = score(live_backend, parallel=LIVE_PARALLEL)
    assert result.errors == [], result.report()
    assert len(result.caught) >= 4, result.report()
    assert len(result.false) <= 1, result.report()
