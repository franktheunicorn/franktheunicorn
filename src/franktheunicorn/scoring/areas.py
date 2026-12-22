"""Which of a project's areas of interest a PR touches. Pure; no Django imports.

``review_areas_of_interest`` began as free-text descriptors handed to the model
("flag for extra consideration when the PR touches these"). Whether a PR
touched one was the model's call, it came back as a bare boolean that named no
area, and it was only asked on paths that were already spending a call — so the
interest score, the dashboard and the default review gate never saw it.

An area that carries ``paths`` / ``keywords`` / ``labels`` is matched here
instead, from what is already on the PR row (changed files, title, description,
labels), and the match keeps its evidence: which of the operator's patterns
fired and on which files. One function answers for every reader — the scorer's
``area_of_interest`` signal, the stored ``PullRequest.areas_of_interest``, the
review gates (``review.mergeability.interest_reason``, for the areas that set
``auto_review``) and the prompts — so they cannot disagree about what "touches"
means.

An area with no matchers (a plain descriptor string, or a name and description
only) never matches here. It stays what it was: prompt text for the model to
weigh, and the triage's ``touches_area_of_interest`` question.

Disagreement is an edit, not a button: every match says which pattern or
keyword produced it, and narrowing that entry in the project YAML is the fix.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING

from franktheunicorn.scoring.signals import path_matches

if TYPE_CHECKING:
    from franktheunicorn.config.models import ProjectConfig
    from franktheunicorn.core.models import PullRequest

#: Matched files named in a reason before "(+N more)".
MAX_FILES_SHOWN = 3
#: Matched files kept on a stored match. A bulk refactor can touch hundreds.
MAX_FILES_STORED = 10


@dataclass(frozen=True)
class AreaSpec:
    """An area of interest as the matcher reads it.

    The config's ``AreaOfInterest`` has the same attributes; this is the shape
    the scorer rebuilds from the plain dict it is handed (``coerce_areas``).
    """

    name: str
    description: str = ""
    paths: tuple[str, ...] = ()
    #: Looked for in the title and the description.
    keywords: tuple[str, ...] = ()
    #: Looked for in the title only.
    title_keywords: tuple[str, ...] = ()
    labels: tuple[str, ...] = ()
    weight: int | None = None
    auto_review: bool = False


@dataclass(frozen=True)
class AreaMatch:
    """One area a PR touches, with the evidence."""

    name: str
    description: str = ""
    #: The operator's path patterns that matched, in config order.
    patterns: tuple[str, ...] = ()
    #: The changed files those patterns matched.
    files: tuple[str, ...] = ()
    #: The operator's keywords found in the title, and those found only in
    #: the description.
    in_title: tuple[str, ...] = ()
    in_description: tuple[str, ...] = ()
    #: The operator's labels the PR carries.
    labels: tuple[str, ...] = ()
    weight: int | None = None
    auto_review: bool = False

    def why(self) -> str:
        """The evidence, for the dashboard and the logs.

        Names the changed files, which are the contributor's text: escape it
        where it is rendered, and use :meth:`why_trusted` in a prompt.
        """
        parts: list[str] = []
        if self.files:
            shown = ", ".join(self.files[:MAX_FILES_SHOWN])
            extra = len(self.files) - MAX_FILES_SHOWN
            parts.append(f"changes {shown}" + (f" (+{extra} more)" if extra > 0 else ""))
        if self.in_title:
            parts.append(f"title mentions {_quoted(self.in_title)}")
        if self.in_description:
            parts.append(f"description mentions {_quoted(self.in_description)}")
        if self.labels:
            parts.append(f"labelled {', '.join(self.labels)}")
        return "; ".join(parts)

    def why_trusted(self) -> str:
        """The evidence in the operator's own words only — safe outside a prompt fence.

        A file path is whatever the contributor named the file. The pattern that
        matched it is the project YAML's, and says the same thing to a reviewer.
        """
        parts: list[str] = []
        if self.patterns:
            parts.append(f"changed files match {', '.join(f'`{p}`' for p in self.patterns)}")
        if self.in_title:
            parts.append(f"the title mentions {_quoted(self.in_title)}")
        if self.in_description:
            parts.append(f"the description mentions {_quoted(self.in_description)}")
        if self.labels:
            parts.append(f"labelled {', '.join(self.labels)}")
        return "; ".join(parts)

    def to_dict(self) -> dict[str, object]:
        """The shape stored on ``PullRequest.areas_of_interest``."""
        return {
            "name": self.name,
            "why": self.why(),
            "files": list(self.files[:MAX_FILES_STORED]),
            "auto_review": self.auto_review,
        }


def _quoted(words: Sequence[str]) -> str:
    return ", ".join(f'"{w}"' for w in words)


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(s for s in (str(item).strip() for item in value) if s)


def _field(item: object, key: str) -> object:
    return item.get(key) if isinstance(item, Mapping) else getattr(item, key, None)


def _weight(value: object) -> int | None:
    # bool is an int; `weight: true` is a typo, not one point.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def coerce_areas(raw: object) -> list[AreaSpec]:
    """Read areas from config objects or from the plain dicts the scorer is handed.

    Anything without a name is dropped: a match has to be able to say which
    area it is.
    """
    if not isinstance(raw, (list, tuple)):
        return []
    areas: list[AreaSpec] = []
    for item in raw:
        if isinstance(item, AreaSpec):
            areas.append(item)
            continue
        name = str(_field(item, "name") or "").strip()
        if not name:
            continue
        areas.append(
            AreaSpec(
                name=name,
                description=str(_field(item, "description") or "").strip(),
                paths=_strings(_field(item, "paths")),
                keywords=_strings(_field(item, "keywords")),
                title_keywords=_strings(_field(item, "title_keywords")),
                labels=_strings(_field(item, "labels")),
                weight=_weight(_field(item, "weight")),
                auto_review=_field(item, "auto_review") is True,
            )
        )
    return areas


@lru_cache(maxsize=512)
def _keyword_pattern(keyword: str) -> re.Pattern[str]:
    return re.compile(re.escape(keyword), re.IGNORECASE)


def _starts_word(text: str, index: int) -> bool:
    """Whether a word starts at ``text[index]``: after a non-alphanumeric, or at a camelCase hump."""
    if index == 0:
        return True
    prev, cur = text[index - 1], text[index]
    if not prev.isalnum():
        return True
    if not cur.isupper():
        return False
    # fooBar, foo2Bar, and the last capital of an acronym run: UDFRunner.
    nxt = text[index + 1] if index + 1 < len(text) else ""
    return prev.islower() or prev.isdigit() or nxt.islower()


def keyword_in(keyword: str, text: str) -> bool:
    """Whether *text* mentions *keyword*: case-insensitive, at the start of a word.

    A plain substring test makes ``connect`` fire on "disconnect" and ``ai`` on
    "maintain"; anchoring where a word starts keeps the useful half of substring
    matching — ``transpil`` still covers transpile, transpiler and transpilation
    — without that. A word starts after anything that is not a letter or digit
    (so ``udf`` matches in ``pandas_udf``) and at a camelCase hump (so it also
    matches in ``PythonUDF``, and ``transpil`` in ``ResolveTranspiledPythonUDF``).
    A keyword that itself starts with punctuation (``[K8S]``) is matched wherever
    it appears.
    """
    needle = keyword.strip()
    if not needle or not text:
        return False
    anchored = needle[0].isalnum()
    for hit in _keyword_pattern(needle).finditer(text):
        if not anchored or _starts_word(text, hit.start()):
            return True
    return False


def match_areas(
    areas: Iterable[object],
    *,
    changed_files: Sequence[str] = (),
    title: str = "",
    body: str = "",
    labels: Sequence[str] = (),
) -> list[AreaMatch]:
    """The areas this PR touches, in config order.

    An area matches when any one of its matchers does: a changed file under one
    of its ``paths`` (a prefix, or a glob when it has ``*?[`` — see
    ``signals.path_matches``), one of its ``keywords`` in the title or the
    description or one of its ``title_keywords`` in the title
    (``keyword_in``), or one of its ``labels`` on the PR (case-insensitive).
    An area with no matchers never matches.

    The two keyword lists exist because a description mentions a great deal in
    passing. In 1,496 recent Spark commits "decommission" was in one title and
    in six other descriptions, most of them about something else; an umbrella
    JIRA id or a function name, on the other hand, is as good a signal in the
    description as anywhere.
    """
    files = [f for f in changed_files if f]
    pr_labels = {str(label).strip().lower() for label in labels if str(label).strip()}
    matches: list[AreaMatch] = []
    for area in coerce_areas(list(areas)):
        # A blank pattern is a prefix of every path; it must match nothing.
        patterns = tuple(
            p for p in area.paths if p.strip() and any(path_matches(f, p) for f in files)
        )
        hit_files = (
            tuple(f for f in files if any(path_matches(f, p) for p in patterns)) if patterns else ()
        )
        title_words = dict.fromkeys((*area.keywords, *area.title_keywords))
        in_title = tuple(k for k in title_words if keyword_in(k, title))
        in_body = tuple(k for k in area.keywords if k not in in_title and keyword_in(k, body))
        hit_labels = tuple(label for label in area.labels if label.lower() in pr_labels)
        if not (patterns or in_title or in_body or hit_labels):
            continue
        matches.append(
            AreaMatch(
                name=area.name,
                description=area.description,
                patterns=patterns,
                files=hit_files,
                in_title=in_title,
                in_description=in_body,
                labels=hit_labels,
                weight=area.weight,
                auto_review=area.auto_review,
            )
        )
    return matches


def match_pr_areas(pr: PullRequest, project_config: ProjectConfig | None) -> list[AreaMatch]:
    """:func:`match_areas` for a stored PR against its project's config."""
    if project_config is None or not project_config.review_areas_of_interest:
        return []
    return match_areas(
        project_config.review_areas_of_interest,
        changed_files=list(pr.changed_files or []),
        title=pr.title or "",
        body=pr.body or "",
        labels=[str(label) for label in (pr.labels or [])],
    )


def earning_review(matches: Sequence[AreaMatch]) -> list[AreaMatch]:
    """The matches whose area asks for the full review on a match alone.

    ``auto_review`` is the area's own switch, and the same one under every
    review policy: without it a match scores, shows and is pointed out to the
    reviewer, and whether the PR is reviewed is decided as it would have been
    anyway. A broad area (every PySpark change) is worth a badge long before it
    is worth a standing order for reviews.
    """
    return [match for match in matches if match.auto_review]


def describe_matches(matches: Sequence[AreaMatch]) -> str:
    """``"UDF transpilation, AI functions"`` — for a log line or a skip reason."""
    return ", ".join(m.name for m in matches)


def format_matches_for_prompt(matches: Sequence[AreaMatch]) -> list[str]:
    """One line per matched area for a review prompt, operator-authored text only.

    The area's own description rides along: when the PR is known to touch the
    area, what the operator said to weigh there is the instruction.
    """
    lines: list[str] = []
    for match in matches:
        line = match.name
        if match.description and match.description != match.name:
            line += f": {match.description}"
        why = match.why_trusted()
        if why:
            line += f" (matched: {why})"
        lines.append(line)
    return lines


__all__ = [
    "MAX_FILES_SHOWN",
    "MAX_FILES_STORED",
    "AreaMatch",
    "AreaSpec",
    "coerce_areas",
    "describe_matches",
    "earning_review",
    "format_matches_for_prompt",
    "keyword_in",
    "match_areas",
    "match_pr_areas",
]
