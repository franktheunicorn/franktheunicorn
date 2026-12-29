"""scoring/attention.py: who looked at a PR, and which asks nobody answered."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from franktheunicorn.config.models import SeekingReviewConfig, SmallOldConfig
from franktheunicorn.core.models import PullRequest
from franktheunicorn.scoring.attention import (
    apply_attention,
    classify_ask,
    is_bot,
    mentions_in,
    read_attention,
    seeking_review_q,
    small_old_q,
)
from tests.factories import PullRequestFactory

NOW = datetime(2026, 12, 1, tzinfo=UTC)


def _comment(login: str, body: str, at: str, **user: Any) -> dict[str, Any]:
    return {"user": {"login": login, **user}, "body": body, "created_at": at}


def _review(login: str, state: str, at: str, body: str = "") -> dict[str, Any]:
    return {"user": {"login": login}, "state": state, "body": body, "submitted_at": at}


class TestClassifyAsk:
    @pytest.mark.parametrize(
        "body",
        [
            "gentle ping",
            "Ping @cloud-fan",
            "PTAL when you have time",
            "Could someone take a look at this?",
            "Can a committer review this please",
            "Any update on this?",
            "bump",
            "This is ready for review.",
            "cc @HyukjinKwon",
            "Would you mind taking another look?",
            "please help review",
        ],
    )
    def test_requests_for_eyes_are_pings(self, body: str) -> None:
        ask = classify_ask(body, author="alice")
        assert ask is not None
        assert ask.kind == "ping"

    @pytest.mark.parametrize(
        "body",
        [
            "Rebased onto master.",
            "Fixed the lint failure.",
            "I reviewed the failing test and it is unrelated.",
            "The shipping code path is unchanged.",
            "",
        ],
    )
    def test_status_updates_are_not_asks(self, body: str) -> None:
        assert classify_ask(body, author="alice") is None

    def test_a_bare_mention_is_an_ask(self) -> None:
        ask = classify_ask("@cloud-fan I addressed the comment above.", author="alice")
        assert ask is not None
        assert ask.kind == "mention"
        assert ask.mentions == ("cloud-fan",)

    def test_quoted_and_code_text_is_not_the_authors_words(self) -> None:
        body = "> gentle ping @bob\n\n```\n@Override ping()\n```\nDone, pushed `@carol`."
        assert classify_ask(body, author="alice") is None

    def test_excerpt_is_bounded(self) -> None:
        ask = classify_ask("ping " + "x" * 500, author="alice")
        assert ask is not None
        assert len(ask.excerpt) <= 160


class TestMentions:
    def test_self_bots_annotations_and_emails_are_not_people(self) -> None:
        body = "@alice @dependabot @Override @Test mail me a@b.com, cc @Bob and @bob again"
        assert mentions_in(body, exclude=["alice"]) == ("Bob",)


class TestIsBot:
    def test_bots(self) -> None:
        assert is_bot({"login": "github-actions[bot]"})
        assert is_bot({"login": "renovate", "type": "Bot"})
        assert is_bot({"login": "SparkQA"})
        assert is_bot({"login": "our-ci"}, ignore=["Our-CI"])
        assert is_bot(None)
        assert not is_bot({"login": "cloud-fan", "type": "User"})


class TestReadAttention:
    def test_nobody_looked_and_nobody_asked(self) -> None:
        got = read_attention("alice", [], [])
        assert got.reviewer_events == 0
        assert got.reviewer_last_at is None
        assert got.asks == ()

    def test_bot_comments_are_not_eyes(self) -> None:
        comments = [
            _comment("github-actions[bot]", "CI failed", "2026-10-01T00:00:00Z"),
            _comment("alice", "gentle ping", "2026-10-05T00:00:00Z"),
            _comment("SparkQA", "Test build finished", "2026-10-06T00:00:00Z"),
        ]
        got = read_attention("alice", comments, [])
        assert got.reviewer_events == 0
        assert len(got.asks) == 1
        assert got.first_ask_at == datetime(2026, 10, 5, tzinfo=UTC)

    def test_a_reply_answers_every_ask_before_it(self) -> None:
        comments = [
            _comment("alice", "ping", "2026-10-01T00:00:00Z"),
            _comment("alice", "ping again", "2026-10-08T00:00:00Z"),
            _comment("bob", "Will look this week.", "2026-10-09T00:00:00Z"),
            _comment("alice", "@bob any update?", "2026-11-01T00:00:00Z"),
        ]
        got = read_attention("Alice", comments, [])
        assert got.reviewer_events == 1
        assert got.reviewer_last_at == datetime(2026, 10, 9, tzinfo=UTC)
        assert got.reviewers == ("bob",)
        assert got.asks_total == 3
        assert [a.at for a in got.asks] == [datetime(2026, 11, 1, tzinfo=UTC)]
        assert got.asks[0].mentions == ("bob",)

    def test_a_review_is_eyes_and_a_pending_one_is_not(self) -> None:
        comments = [_comment("alice", "PTAL", "2026-10-01T00:00:00Z")]
        pending = [_review("bob", "PENDING", "2026-10-02T00:00:00Z")]
        assert len(read_attention("alice", comments, pending).asks) == 1

        submitted = [_review("bob", "COMMENTED", "2026-10-02T00:00:00Z")]
        got = read_attention("alice", comments, submitted)
        assert got.asks == ()
        assert got.reviewer_events == 1

    def test_the_authors_own_review_reply_can_be_an_ask(self) -> None:
        reviews = [
            _review("bob", "CHANGES_REQUESTED", "2026-10-01T00:00:00Z"),
            _review("alice", "COMMENTED", "2026-10-02T00:00:00Z", body="Fixed, PTAL"),
        ]
        got = read_attention("alice", [], reviews)
        assert got.reviewer_events == 1
        assert len(got.asks) == 1

    def test_a_bot_authors_own_comments_are_not_asks(self) -> None:
        comments = [_comment("SparkQA", "ping @cloud-fan", "2026-10-01T00:00:00Z")]
        assert read_attention("SparkQA", comments, []).asks == ()
        ours = [_comment("our-ci", "please review", "2026-10-01T00:00:00Z")]
        assert read_attention("our-ci", ours, [], ignore=["Our-CI"]).asks == ()
        assert len(read_attention("our-ci", ours, []).asks) == 1

    def test_events_without_a_timestamp_are_dropped(self) -> None:
        got = read_attention("alice", [_comment("bob", "hi", "")], [_review("bob", "APPROVED", "")])
        assert got.reviewer_events == 0


@pytest.mark.django_db
class TestApplyAndFilter:
    def _pr(self, **kwargs: Any) -> PullRequest:
        defaults: dict[str, Any] = {
            "additions": 5,
            "deletions": 2,
            "github_created_at": NOW - timedelta(days=90),
            "attention_read_at": NOW,
        }
        return PullRequestFactory(**{**defaults, **kwargs})

    def test_apply_writes_the_row(self) -> None:
        pr = self._pr(author="alice")
        comments = [
            _comment("bob", "looks odd", "2026-10-01T00:00:00Z"),
            _comment("alice", "ping", "2026-10-02T00:00:00Z"),
            _comment("alice", "ping @bob", "2026-10-09T00:00:00Z"),
        ]
        apply_attention(pr, read_attention("alice", comments, []))
        assert pr.reviewer_comment_count == 1
        assert pr.reviewer_last_activity_at == datetime(2026, 10, 1, tzinfo=UTC)
        assert pr.author_ask_count == 2
        assert pr.author_first_ask_at == datetime(2026, 10, 2, tzinfo=UTC)
        assert pr.author_last_ask_at == datetime(2026, 10, 9, tzinfo=UTC)
        assert pr.attention_detail["asks"][-1]["excerpt"] == "ping @bob"
        assert pr.attention_detail["reviewers"] == ["bob"]
        assert pr.attention_read_at is not None

    def _small_old(self, config: SmallOldConfig | None = None) -> set[int]:
        q = small_old_q(config or SmallOldConfig(), NOW)
        return set(PullRequest.objects.filter(q).values_list("number", flat=True))

    def test_small_old_membership(self) -> None:
        self._pr(number=1)  # small, old, never reviewed
        self._pr(number=2, reviewer_last_activity_at=NOW - timedelta(days=60))  # long quiet
        self._pr(number=3, reviewer_last_activity_at=NOW - timedelta(days=3))  # being looked at
        self._pr(number=4, additions=400)  # not small
        self._pr(number=5, github_created_at=NOW - timedelta(days=5))  # not old
        self._pr(number=6, additions=0, deletions=0)  # diff stats never read
        self._pr(number=7, attention_read_at=None)  # conversation never read
        self._pr(number=8, is_draft=True)
        self._pr(number=9, queue="wip", queues=["wip"])
        self._pr(number=10, is_operator_pr=True)
        self._pr(number=11, state="closed")
        self._pr(number=12, merge_intent="approved")
        self._pr(number=13, author="dependabot[bot]")
        self._pr(number=14, additions=30, deletions=20)  # exactly max_lines
        self._pr(number=15, additions=30, deletions=21)

        assert self._small_old() == {1, 2, 14}

    def test_small_old_thresholds_and_off_switch(self) -> None:
        self._pr(number=1, additions=150, github_created_at=NOW - timedelta(days=10))
        assert self._small_old() == set()
        assert self._small_old(SmallOldConfig(max_lines=200, min_age_days=7)) == {1}
        assert (
            self._small_old(SmallOldConfig(enabled=False, max_lines=200, min_age_days=7)) == set()
        )

    def test_plain_login_bots_are_left_out_of_both_tabs(self) -> None:
        asked = {"author_ask_count": 2, "author_first_ask_at": NOW - timedelta(days=20)}
        self._pr(number=1, author="SparkQA", **asked)  # a known bot, no [bot] suffix
        self._pr(number=2, author="our-ci", **asked)
        self._pr(number=3, author="alice", **asked)

        assert self._small_old() == {2, 3}
        assert self._seeking() == {2, 3}
        only_people = PullRequest.objects.filter(
            small_old_q(SmallOldConfig(), NOW, ignore=["Our-CI"])
            & seeking_review_q(SeekingReviewConfig(), NOW, ignore=["Our-CI"])
        )
        assert set(only_people.values_list("number", flat=True)) == {3}

    def _seeking(self, config: SeekingReviewConfig | None = None) -> set[int]:
        q = seeking_review_q(config or SeekingReviewConfig(), NOW)
        return set(PullRequest.objects.filter(q).values_list("number", flat=True))

    def test_seeking_review_membership(self) -> None:
        long_ago = NOW - timedelta(days=20)
        self._pr(number=1, additions=900, author_ask_count=1, author_first_ask_at=long_ago)
        self._pr(number=2, author_ask_count=1, author_first_ask_at=NOW - timedelta(days=2))
        self._pr(number=3)  # never asked
        self._pr(number=4, author_ask_count=2, author_first_ask_at=long_ago, is_draft=True)
        self._pr(number=5, author_ask_count=2, author_first_ask_at=long_ago, is_operator_pr=True)
        self._pr(number=6, author_ask_count=3, author_first_ask_at=long_ago)

        assert self._seeking() == {1, 6}
        assert self._seeking(SeekingReviewConfig(min_asks=2)) == {6}
        assert self._seeking(SeekingReviewConfig(min_wait_days=1)) == {1, 2, 6}
        assert self._seeking(SeekingReviewConfig(enabled=False)) == set()
