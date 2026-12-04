"""Is a finding asking for a change, or saying the code is good?

Every finding used to be treated as a request for a change. The models do not
only produce those: asked whether a test pins a fix, a check will happily file
"If the change is reverted, test_x would fail ... This confirms the test pins
the fix" at ``important`` — a correct observation that the PR is *right*, sitting
in the queue looking like a defect. Three places used to drop such comments
outright (the parser, the judge, the check consolidator). Dropping loses the
ones worth posting: a maintainer saying "good test, this pins the regression"
is a review comment too, just not one the author has to act on.

So a finding has a *kind*:

- ``issue`` — the author should change, answer, or look at something.
- ``praise`` — it says something is done well and asks for nothing.

Praise is kept, but apart: it is lowered to ``informational`` (so it never
reads as a blocker — not in the "approved with critical findings" flag, not in
the findings count a PR is scored on), listed in its own section below the
issues on the PR page, and posted only when the operator approves it, like
everything else.

The classifier is deterministic and conservative in one direction: any sign of
a request, a doubt or a defect claim keeps a finding an issue. A misread issue
hidden among praise is the costly mistake; a misread praise left among issues
is one more row to reject. A model-supplied ``kind`` of ``praise`` is trusted;
a model-supplied ``issue`` is not, because that is exactly the label the
models put on confirmations. The operator's own reclassification
(``kind_source="operator"``) always wins and is never re-run.
"""

from __future__ import annotations

import re

from franktheunicorn.review.backends.base import _is_affirmation_body

ISSUE = "issue"
PRAISE = "praise"
KINDS = (ISSUE, PRAISE)

#: Where a draft's kind came from. ``model`` — the model or judge said praise;
#: ``heuristic`` — :func:`classify`; ``operator`` — a button press, final.
SOURCE_MODEL = "model"
SOURCE_HEURISTIC = "heuristic"
SOURCE_OPERATOR = "operator"

#: Praise never outranks the lowest real finding.
PRAISE_SEVERITY = "informational"

#: Below this many words an affirmation has nothing specific to post ("This
#: looks solid.", "LGTM") and is still dropped at parse time; approval of that
#: sort belongs in the overall vibe. Longer ones say *what* is right and are
#: kept as praise.
MIN_PRAISE_WORDS = 8

_PRAISE_ALIASES = frozenset({"praise", "positive", "good", "kudos", "affirmation", "lgtm"})
_ISSUE_ALIASES = frozenset({"issue", "change", "needs-change", "concern", "problem", "negative"})

_CODE_FENCE_RE = re.compile(r"```.*?```", re.S)
_CODE_SPAN_RE = re.compile(r"`[^`]*`")

#: A request, a doubt, or a defect claim. Narrower than the parser's
#: ``_CHANGE_SIGNAL_RE`` — which counts "would" and "instead", both of which a
#: test-pinning confirmation uses to describe what the *old* code did — but any
#: hit here still means the finding is an issue.
_ASK_RE = re.compile(
    r"\b("
    r"should(?:n't| not)?|consider|please|suggest(?:s|ed|ion)?|recommend"
    r"|(?:could|would|can|will) (?:you|we)|(?:would|it'd) be (?:nice|good|better|cleaner|safer)"
    r"|needs? to|need (?:a|an|the|more|some)|have to|must|todo|nit"
    r"|missing|misses|lacks?|lacking|without a"
    r"|add(?:ing)? (?:a|an|the|more|some)|remove|rename|avoid|prefer"
    r"|wrong|incorrect(?:ly)?|bug(?:gy)?|leaks?|unsafe|race|deadlock|overflow|npe"
    r"|risk(?:y|s)?|concern(?:s|ed)?|problem(?:atic)?|fragile|brittle|flaky|skipped"
    r"|but|however|although|though|unless|not sure|unclear|why|what if|might"
    r"|may (?:fail|break|leak|be|not)|breaks?|broken"
    r"|could (?:leak|fail|break|overflow|race|throw|lose|corrupt|miss|hide|mask)"
    r"|does(?:n't| not) (?:pin|cover|reach|test|exercise|assert|check|catch|handle|fail|verify)"
    r"|(?:never|not) (?:reach(?:es|ed)?|exercised|covered|tested|pinned|verified)"
    r"|stays? green|still pass(?:es)?|would (?:still )?pass|can(?:not|'t) (?:fail|distinguish)"
    r"|only (?:checks|asserts|tests|verifies)"
    r")\b",
    re.IGNORECASE,
)

#: Says something is right. Searched only once :data:`_ASK_RE` found nothing.
_PRAISE_RE = re.compile(
    r"\b("
    r"(?:confirms?|confirmed|demonstrates|shows) (?:that )?(?:the |this )?"
    r"(?:test|fix|change|behaviou?r|guard|assertion)"
    r"|pins? (?:down )?(?:the |this )?(?:fix|change|behaviou?r|regression|new behaviou?r|bug)"
    r"|(?:is|are|looks?|seems?) (?:correct|right|sound|safe|fine|good|solid|clean|reasonable)"
    r"|(?:properly|correctly|adequately|well|thoroughly|fully) "
    r"(?:tested|covered|handled|guarded|pinned|scoped|documented|validated)"
    r"|(?:good|great|nice|solid) (?:test|fix|change|coverage|catch|call|cleanup|refactor|work)"
    r"|thanks? (?:you )?for|nicely done|well done|lgtm"
    r"|no (?:further )?(?:action|change)s? (?:is |are )?(?:needed|required|necessary)"
    r"|nothing (?:to|that needs to) (?:change|fix|do)"
    r"|already (?:covers|tests|asserts|pins|checks|handles)"
    r"|(?:correctly|properly) (?:covers|tests|asserts|pins|checks|handles|guards|rejects)"
    r"|as intended|works as expected"
    r")\b",
    re.IGNORECASE,
)

#: A negation just before a praise phrase undoes it ("does not correctly
#: handle", "isn't well tested").
_NEGATED_RE = re.compile(r"(?:\bnot|n't|\bnever|\bno longer)\W+(?:\w+\W+){0,2}$", re.IGNORECASE)

#: A test check describing a test that already does its job. Only for the test
#: checks, and "would fail" only beside a counterfactual: elsewhere it is
#: usually the defect ("this would fail on Windows").
_TEST_COVERS_RE = re.compile(
    r"\b(covers? (this|that|it)|is covered by|already (covers|tests|asserts|pins|checks)"
    r"|(specifically |explicitly |directly )?(asserts|verifies|pins)\b.*\b(which|so it) would"
    r"|pinning the)",
    re.I,
)
_TEST_WOULD_FAIL_RE = re.compile(r"\bwould (fail|catch (it|this|that|a regression))\b", re.I)
_COUNTERFACTUAL_RE = re.compile(
    r"\b(revert\w*|invert\w*|undo(ne)?|old code|previous code|without (the|this) (change|fix))\b",
    re.I,
)
_TEST_CHECKS = frozenset({"test-pinning", "coverage"})


def _prose(body: str) -> str:
    """The body without code: a test named ``test_does_not_leak`` is not doubt."""
    return _CODE_SPAN_RE.sub(" ", _CODE_FENCE_RE.sub(" ", body or ""))


def _has_praise(prose: str) -> bool:
    for m in _PRAISE_RE.finditer(prose):
        if not _NEGATED_RE.search(prose[max(0, m.start() - 30) : m.start()]):
            return True
    return False


def is_praise_body(body: str, *, check_name: str = "") -> bool:
    """Whether *body* says something is right and asks for nothing."""
    prose = _prose(body).strip()
    if not prose or "?" in prose:
        return False
    if _is_affirmation_body(prose):
        return True
    if _ASK_RE.search(prose):
        return False
    if _has_praise(prose):
        return True
    if check_name not in _TEST_CHECKS:
        return False
    if _TEST_COVERS_RE.search(prose):
        return True
    return bool(_TEST_WOULD_FAIL_RE.search(prose) and _COUNTERFACTUAL_RE.search(prose))


def is_bare_affirmation(body: str) -> bool:
    """Praise too short to say what is right — dropped, not kept as praise."""
    return is_praise_body(body) and len(_prose(body).split()) < MIN_PRAISE_WORDS


def normalize_kind(raw: object) -> str:
    """A model's ``kind`` value as ``issue`` / ``praise``, or "" if unusable."""
    if not isinstance(raw, str):
        return ""
    key = raw.strip().lower().replace("_", "-")
    if key in _PRAISE_ALIASES:
        return PRAISE
    if key in _ISSUE_ALIASES:
        return ISSUE
    return ""


def classify(body: str, *, check_name: str = "", model_kind: str = "") -> tuple[str, str]:
    """``(kind, kind_source)`` for a finding.

    A model's ``praise`` is trusted; its ``issue`` is not (it is the label the
    models put on confirmations), so the heuristic still gets a look.
    """
    if normalize_kind(model_kind) == PRAISE:
        return PRAISE, SOURCE_MODEL
    if is_praise_body(body, check_name=check_name):
        return PRAISE, SOURCE_HEURISTIC
    return ISSUE, SOURCE_HEURISTIC


def check_name_from_sources(sources: object) -> str:
    """``"test-pinning"`` from a draft's ``["check:test-pinning", ...]``."""
    if isinstance(sources, list):
        for s in sources:
            if isinstance(s, str) and s.startswith("check:"):
                return s.split(":", 1)[1]
    return ""


def severity_for(kind: str, severity: str) -> str:
    """Praise is informational whatever the model said; an issue keeps its own."""
    return PRAISE_SEVERITY if kind == PRAISE else severity


def kind_fields(
    body: str, severity: str, *, check_name: str = "", model_kind: str = ""
) -> dict[str, str]:
    """The ``ReviewDraft`` kwargs a new finding's kind sets: kind, kind_source,
    severity (lowered for praise) and severity_before_praise."""
    kind, source = classify(body, check_name=check_name, model_kind=model_kind)
    lowered = kind == PRAISE and severity != PRAISE_SEVERITY
    return {
        "kind": kind,
        "kind_source": source,
        "severity": severity_for(kind, severity),
        "severity_before_praise": severity if lowered else "",
    }


__all__ = [
    "ISSUE",
    "KINDS",
    "MIN_PRAISE_WORDS",
    "PRAISE",
    "PRAISE_SEVERITY",
    "SOURCE_HEURISTIC",
    "SOURCE_MODEL",
    "SOURCE_OPERATOR",
    "check_name_from_sources",
    "classify",
    "is_bare_affirmation",
    "is_praise_body",
    "kind_fields",
    "normalize_kind",
    "severity_for",
]
