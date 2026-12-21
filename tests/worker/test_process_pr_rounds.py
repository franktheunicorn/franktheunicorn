"""Re-review rounds through ``process_pr``: a push is a round, and the round policy applies."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from franktheunicorn.config.models import (
    LLMBackendConfig,
    OperatorConfig,
    ProjectConfig,
    ReviewRoundsConfig,
)
from franktheunicorn.core.models import ReviewDraft, ReviewRound
from franktheunicorn.review.backends.base import BaseLLMBackend
from tests.factories import PullRequestFactory, ReviewDraftFactory


def _op() -> OperatorConfig:
    oc = OperatorConfig(
        mock_mode=True, llm_backends=[LLMBackendConfig(provider="openai", model="qwen")]
    )
    oc._resolved_agent_cli_reviewers = []  # [] in the field is reseeded from PATH
    return oc


def _diff(lines: list[str]) -> str:
    body = "\n".join(f"+{line}" for line in lines)
    return f"diff --git a/f.py b/f.py\n--- a/f.py\n+++ b/f.py\n@@ -1,0 +1,{len(lines)} @@\n{body}\n"


def _forge(diff: str) -> MagicMock:
    forge = MagicMock()
    forge.get_pull_request.return_value = {"state": "open", "merged": False}
    forge.get_pull_request_diff.return_value = diff
    return forge


def _filing(*findings: dict[str, Any]) -> Any:
    """A fake ``draft_review`` that files these findings."""

    def fake(pr: Any, pc: Any, **kwargs: Any) -> list[ReviewDraft]:
        return [ReviewDraftFactory(pull_request=pr, file_path="f.py", **f) for f in findings]

    return fake


@pytest.mark.django_db
class TestProcessPrRounds:
    def _run(self, pr: Any, pc: ProjectConfig, diff: str, fake: Any, **kw: Any) -> list[str]:
        from franktheunicorn.worker.runner import process_pr

        log: list[str] = []
        with (
            patch("franktheunicorn.review.drafter.draft_review", side_effect=fake),
            patch("franktheunicorn.review.prior_comments.fetch_prior_comments", return_value=[]),
        ):
            process_pr(
                pr, pc, operator_config=_op(), forge_client=_forge(diff), log_lines=log, **kw
            )
        return log

    def test_a_push_opens_round_two_follows_up_and_holds_the_late_nit(self) -> None:
        pr = PullRequestFactory(state="open", head_sha="sha1")
        pc = ProjectConfig(owner=pr.project.owner, repo=pr.project.repo, auto_review_policy="all")
        v1 = _diff(["a = 1", "b = 2", "c = 3", "d = 4", "e = 5", "g = 6", "h = 7", "i = 8"])
        self._run(pr, pc, v1, _filing({"line_number": 2, "severity": "important"}))
        first = ReviewDraft.objects.get(pull_request=pr)
        assert (first.finding_ref, first.found_round) == ("M1", 1)

        pr.head_sha = "sha2"
        pr.save(update_fields=["head_sha"])
        backend = MagicMock(spec=BaseLLMBackend)
        backend.metered_call.return_value = (
            '{"results": [{"id": "M1", "status": "fixed", "reason": "guarded now"}]}'
        )
        with patch("franktheunicorn.review.backends.get_backend", return_value=backend):
            log = self._run(
                pr,
                pc,
                v1 + "+tail = 9\n",
                _filing(
                    {"line_number": 1, "severity": "nit"},
                    {"line_number": 9, "severity": "nit"},
                ),
            )

        assert ReviewRound.objects.filter(pull_request=pr).count() == 2
        first.refresh_from_db()
        assert first.resolution == "fixed"
        by_line = {d.line_number: d for d in ReviewDraft.objects.filter(found_round=2)}
        assert by_line[1].held_reason == "unchanged-code"
        assert by_line[9].is_auto_suppressed is False
        joined = "\n".join(log)
        assert "Review round 2 (full)" in joined
        assert "Follow-up on earlier rounds: 1 earlier finding(s): 1 fixed" in joined
        assert "held back 1 finding(s)" in joined

    def test_force_run_holds_nothing_back(self) -> None:
        pr = PullRequestFactory(state="open", head_sha="sha1")
        pc = ProjectConfig(
            owner=pr.project.owner,
            repo=pr.project.repo,
            review_rounds=ReviewRoundsConfig(max_full_rounds=1),
        )
        self._run(pr, pc, _diff(["a = 1"]), _filing(), force=True)
        pr.head_sha = "sha2"
        pr.save(update_fields=["head_sha"])
        self._run(pr, pc, _diff(["a = 1"]), _filing({"line_number": 1}), force=True)
        draft = ReviewDraft.objects.get(pull_request=pr)
        assert draft.finding_ref == "L1"
        assert draft.is_auto_suppressed is False
        assert ReviewRound.objects.get(pull_request=pr, number=2).forced is True

    def test_a_skipped_review_is_not_a_round(self) -> None:
        pr = PullRequestFactory(state="open", head_sha="sha1")
        pc = ProjectConfig(owner=pr.project.owner, repo=pr.project.repo, auto_review_policy="none")
        self._run(pr, pc, _diff(["a = 1"]), _filing())
        assert not ReviewRound.objects.exists()
