"""Who has looked at a PR, and who has been asking somebody to.

Two "To review" tabs read this, and neither is a ``PullRequest.queue`` value —
like the almost-ready tab they cut across the routing queues:

* **Small & Old** — a small diff, opened a while ago, that no reviewer has
  touched in a while (or ever). The PRs that are cheap to read and simply
  never got love.
* **Asking for Review** — the author has been asking for eyes (a "gentle
  ping", a "PTAL", an @-mention of somebody) and nobody has answered since.

Both come from one pure read of what the poller already fetched: the PR's
conversation comments and its reviews. No model, no extra forge call. A
*reviewer event* is a comment or a submitted review by a person who is not the
author and not a bot; an *ask* is an author comment that pings. An ask is
unanswered while no reviewer event follows it, so one reply clears every ask
before it, and a PR that was reviewed, fixed and then pinged three times into
silence counts the same as one nobody ever opened.

Age is not stored: the tabs filter on the timestamps kept here against the
clock at page load (:func:`small_old_q`, :func:`seeking_review_q`), so a PR
ages into a tab without a refresh. ``attention_read_at`` is NULL until a
refresh has read both comments and reviews, and both tabs leave such a row
out — "never reviewed" must not be what "not looked yet" renders as.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from django.db.models import F, Q
from django.utils import timezone

if TYPE_CHECKING:
    from franktheunicorn.config.models import SeekingReviewConfig, SmallOldConfig
    from franktheunicorn.core.models import PullRequest

logger = logging.getLogger(__name__)

#: The tab keys. Module constants so the dashboard and the tests spell them once.
SMALL_OLD_QUEUE = "small-old"
SEEKING_REVIEW_QUEUE = "seeking-review"

#: The fields :func:`apply_attention` writes.
ATTENTION_FIELDS = (
    "reviewer_comment_count",
    "reviewer_last_activity_at",
    "author_ask_count",
    "author_first_ask_at",
    "author_last_ask_at",
    "attention_detail",
    "attention_read_at",
)

#: Accounts that comment on PRs without being a person looking at one. The
#: ``[bot]`` suffix and GitHub's ``user.type == "Bot"`` catch apps; these are
#: the ordinary user accounts that are bots anyway. ``attention.ignore_logins``
#: in operator.yaml adds to it.
KNOWN_BOTS = frozenset(
    {
        "amplabjenkins",
        "asf-ci",
        "asfgit",
        "codecov-commenter",
        "codecov-io",
        "coderabbitai",
        "dependabot",
        "github-actions",
        "k8s-ci-robot",
        "sparkqa",
    }
)

#: Asks kept on the row for the dashboard to quote (the count is not capped).
MAX_STORED_ASKS = 5
_EXCERPT_CHARS = 160

# What a request for eyes reads like. Deliberately about *asking*: "ready for
# review" in a status update is one, "I reviewed the failure" is not.
_ASK_RE = re.compile(
    r"""
    \b(?:ping|bump|ptal|nudge)\b
    | \bgentle\s+reminder\b
    | \bfriendly\s+reminder\b
    | \bkindly\s+(?:review|help|take)\b
    | \bplease\s+(?:help\s+(?:to\s+)?)?(?:take\s+a\s+look|have\s+a\s+look|review|merge)\b
    | \b(?:could|can|would|may|might|will)\s+
        (?:some(?:one|body)|any(?:one|body)|you|y'?all|a\s+(?:committer|maintainer|reviewer)|
           the\s+(?:committers|maintainers|reviewers)|i)\b
        [^.?!\n]{0,60}?
        \b(?:review|look|merge|feedback|eyes)\b
    | \bany\s+(?:update|updates|feedback|thoughts|news|chance|progress)\b
    | \b(?:waiting|looking|ready|open)\s+for\s+(?:a\s+|another\s+|your\s+)?(?:re-?)?review
    | \bneeds?\s+(?:a\s+|another\s+)?(?:re-?)?review
    | \b(?:mind|able\s+to)\s+(?:taking|take)\s+a(?:nother)?\s+look\b
    | \bwdyt\b
    | \bcc\s*:?\s*@
    """,
    re.IGNORECASE | re.VERBOSE,
)

_MENTION_RE = re.compile(r"(?<![\w/`.])@([A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?)(?![\w-])")
_FENCE_RE = re.compile(r"```.*?(?:```|\Z)|~~~.*?(?:~~~|\Z)", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)

# "@Override", "@Test": code written into prose without backticks is not a
# person. GitHub logins can be capitalised too, so this is a short list of the
# annotations and decorators that actually turn up, not a rule about case.
_NOT_A_LOGIN = frozenset(
    {
        "after",
        "aftereach",
        "before",
        "beforeeach",
        "classmethod",
        "dataclass",
        "deprecated",
        "developerapi",
        "experimental",
        "evolving",
        "expressiondescription",
        "nonnull",
        "nullable",
        "override",
        "param",
        "property",
        "pytest",
        "return",
        "since",
        "stable",
        "staticmethod",
        "suppresswarnings",
        "tailrec",
        "test",
        "throws",
        "transient",
        "unstable",
        "volatile",
    }
)


@dataclass(frozen=True)
class Ask:
    """One author comment asking for eyes."""

    at: datetime
    #: "ping" (it reads as a request) or "mention" (it only @-names somebody).
    kind: str
    excerpt: str
    mentions: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "at": self.at.isoformat(),
            "kind": self.kind,
            "excerpt": self.excerpt,
            "mentions": list(self.mentions),
        }


@dataclass(frozen=True)
class Attention:
    """What the conversation says about who looked and who asked."""

    #: Comments and reviews by people other than the author (bots left out).
    reviewer_events: int = 0
    reviewer_last_at: datetime | None = None
    #: Who they were, most recent first.
    reviewers: tuple[str, ...] = ()
    #: The author's asks nobody has answered, oldest first.
    asks: tuple[Ask, ...] = field(default_factory=tuple)
    #: Every ask the author made, answered or not.
    asks_total: int = 0

    @property
    def first_ask_at(self) -> datetime | None:
        return self.asks[0].at if self.asks else None

    @property
    def last_ask_at(self) -> datetime | None:
        return self.asks[-1].at if self.asks else None


def _parse(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def is_bot(user: Mapping[str, Any] | None, ignore: Iterable[str] = ()) -> bool:
    """Whether a comment's ``user`` payload is an account, not a person looking."""
    if not user:
        return True
    login = str(user.get("login") or "").lower()
    if not login:
        return True
    if str(user.get("type") or "").lower() == "bot":
        return True
    return login.endswith("[bot]") or login in KNOWN_BOTS or login in {i.lower() for i in ignore}


def _prose(body: str) -> str:
    """*body* without what the author did not say: code, quotes, HTML comments."""
    text = _HTML_COMMENT_RE.sub(" ", body)
    text = _FENCE_RE.sub(" ", text)
    text = _INLINE_CODE_RE.sub(" ", text)
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith(">"))


def mentions_in(body: str, *, exclude: Iterable[str] = ()) -> tuple[str, ...]:
    """The people *body* @-names, in order, without repeats, bots or *exclude*."""
    skip = {login.lower() for login in exclude}
    found: list[str] = []
    for match in _MENTION_RE.finditer(_prose(body)):
        login = match.group(1)
        key = login.lower()
        if key in skip or key in _NOT_A_LOGIN or key in KNOWN_BOTS:
            continue
        skip.add(key)
        found.append(login)
    return tuple(found)


def classify_ask(body: str, *, author: str, ignore: Iterable[str] = ()) -> Ask | None:
    """Read one author comment: an :class:`Ask` (``at`` unset) or ``None``."""
    prose = _prose(body)
    mentions = mentions_in(body, exclude=[author, *ignore])
    is_ping = bool(_ASK_RE.search(prose))
    if not is_ping and not mentions:
        return None
    excerpt = " ".join(prose.split())
    if len(excerpt) > _EXCERPT_CHARS:
        excerpt = excerpt[: _EXCERPT_CHARS - 1].rstrip() + "\u2026"
    return Ask(
        at=datetime.min.replace(tzinfo=UTC),
        kind="ping" if is_ping else "mention",
        excerpt=excerpt,
        mentions=mentions,
    )


def read_attention(
    author: str,
    comments: Sequence[Mapping[str, Any]],
    reviews: Sequence[Mapping[str, Any]],
    *,
    ignore: Iterable[str] = (),
) -> Attention:
    """Read a PR's conversation: who looked, and which asks are unanswered.

    *comments* are the forge's issue comments (``user``, ``body``,
    ``created_at``), *reviews* its submitted reviews (``user``, ``state``,
    ``body``, ``submitted_at``). A PENDING review has not been submitted and a
    DISMISSED one was still somebody reading the PR. The author's own review
    (a reply to an inline thread arrives as one) is read like their comment.
    An event with no usable timestamp is dropped rather than guessed at.
    """
    ignored = list(ignore)
    author_key = author.lower()
    # A bot's own comments on its own PR are not somebody asking for eyes.
    author_is_bot = is_bot({"login": author}, ignored)
    events: list[tuple[datetime, str, str, Mapping[str, Any]]] = []
    for comment in comments:
        when = _parse(comment.get("created_at"))
        if when is not None:
            events.append((when, "comment", str(comment.get("body") or ""), comment))
    for review in reviews:
        if str(review.get("state") or "").upper() == "PENDING":
            continue
        when = _parse(review.get("submitted_at"))
        if when is not None:
            events.append((when, "review", str(review.get("body") or ""), review))
    events.sort(key=lambda event: event[0])

    reviewer_events = 0
    reviewer_last_at: datetime | None = None
    reviewers: list[str] = []
    pending: list[Ask] = []
    asks_total = 0
    for when, _kind, body, payload in events:
        user = payload.get("user")
        user = user if isinstance(user, Mapping) else None
        login = str((user or {}).get("login") or "")
        if login.lower() == author_key:
            if author_is_bot:
                continue
            ask = classify_ask(body, author=author, ignore=ignored)
            if ask is not None:
                asks_total += 1
                pending.append(Ask(when, ask.kind, ask.excerpt, ask.mentions))
            continue
        if is_bot(user, ignored):
            continue
        reviewer_events += 1
        reviewer_last_at = when
        if login in reviewers:
            reviewers.remove(login)
        reviewers.insert(0, login)
        pending = []  # somebody answered: every ask so far has had its eyes
    return Attention(
        reviewer_events=reviewer_events,
        reviewer_last_at=reviewer_last_at,
        reviewers=tuple(reviewers),
        asks=tuple(pending),
        asks_total=asks_total,
    )


def apply_attention(pr: PullRequest, attention: Attention) -> None:
    """Write *attention* onto *pr* (not saved): :data:`ATTENTION_FIELDS`."""
    pr.reviewer_comment_count = attention.reviewer_events
    pr.reviewer_last_activity_at = attention.reviewer_last_at
    pr.author_ask_count = len(attention.asks)
    pr.author_first_ask_at = attention.first_ask_at
    pr.author_last_ask_at = attention.last_ask_at
    pr.attention_detail = {
        "reviewers": list(attention.reviewers[:10]),
        "asks_total": attention.asks_total,
        # The most recent ones: what the row quotes is the latest ask.
        "asks": [ask.to_dict() for ask in attention.asks[-MAX_STORED_ASKS:]],
    }
    pr.attention_read_at = timezone.now()


def _waiting_for_a_reviewer_q(ignore: Iterable[str] = ()) -> Q:
    """Open, read, and not something another tab already owns.

    Drafts and WIP are not asking for a review yet; the operator's own PRs are
    "Your PRs"; a bot's PR is nobody waiting — a ``[bot]`` app, one of
    :data:`KNOWN_BOTS`, or a login in *ignore* (``attention.ignore_logins``).
    """
    from franktheunicorn.core.models import PullRequest

    by_bot = Q(author__iendswith="[bot]")
    for login in sorted({*KNOWN_BOTS, *(i.lower() for i in ignore)}):
        by_bot |= Q(author__iexact=login)
    return (
        Q(state="open", is_draft=False, is_operator_pr=False, attention_read_at__isnull=False)
        & ~PullRequest.queue_filter("wip")
        & ~by_bot
    )


def small_old_q(
    config: SmallOldConfig, now: datetime | None = None, *, ignore: Iterable[str] = ()
) -> Q:
    """Rows of the "Small & Old" tab.

    Small is ``additions + deletions`` between 1 and ``max_lines`` (0 lines is
    a row whose diff stats were never read, not an empty PR). Old is opened at
    least ``min_age_days`` ago. Unloved is no reviewer event in ``quiet_days``,
    or none ever. A PR an approver already said yes to is the Intending to
    Merge tab's, so it is left out here.
    """
    if not config.enabled:
        return Q(pk__in=[])
    now = now or timezone.now()
    quiet_since = now - timedelta(days=config.quiet_days)
    return (
        _waiting_for_a_reviewer_q(ignore)
        & Q(merge_intent="")
        & Q(additions__gte=1 - F("deletions"), additions__lte=config.max_lines - F("deletions"))
        & Q(github_created_at__lte=now - timedelta(days=config.min_age_days))
        & (
            Q(reviewer_last_activity_at__isnull=True)
            | Q(reviewer_last_activity_at__lte=quiet_since)
        )
    )


def seeking_review_q(
    config: SeekingReviewConfig, now: datetime | None = None, *, ignore: Iterable[str] = ()
) -> Q:
    """Rows of the "Asking for Review" tab.

    At least ``min_asks`` unanswered asks, the oldest of them at least
    ``min_wait_days`` ago: the wait is measured from the first ask nobody
    answered, not from the PR's opening.
    """
    if not config.enabled:
        return Q(pk__in=[])
    now = now or timezone.now()
    return _waiting_for_a_reviewer_q(ignore) & Q(
        author_ask_count__gte=config.min_asks,
        author_first_ask_at__lte=now - timedelta(days=config.min_wait_days),
    )
