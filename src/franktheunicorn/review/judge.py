"""
Second-level review judge (§4) — a cheaper model screens draft comments.

The main review backend tends to over-produce: vague nits ("worth a thought"),
malformed fragments (a sentence that lost its leading subject), claims the diff
does not actually support, and near-duplicates of each other. Rejecting those
one draft at a time is the operator's time, so a second model looks at the
findings *before* they become drafts and says which are worth posting.

Two tiers, both opt-in via :class:`JudgeConfig`:

- **Tier A (batch):** one call sees the diff and every surviving finding and
  returns a keep/drop verdict per finding, may lightly tighten a kept comment's
  wording, and flags the ones it is unsure about as ``borderline``. One call per
  PR, so it is cheap even on a cheaper model, and it is the only tier that can
  see findings side by side (which is what catches semantic near-duplicates).
- **Tier B (verify):** for each ``borderline`` finding, a focused adversarial
  call asks whether that single claim is actually true of the code it targets.
  Capped per PR so a flood of borderline findings cannot run up the bill.

The judge never *adds* findings and never rewrites a claim into something new
— the one exception is turning a question the diff already answers into a
direct statement of what the diff shows, which answers the comment's own
question rather than adding a new one. The worst it can do when it misbehaves
is drop a good comment or keep a weak one, both of which the operator still
sees and can act on (drafts are draft-only). Every failure path returns "keep
unchanged", so a dead or misconfigured judge backend degrades to the
pre-judge behaviour.
"""

from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from franktheunicorn.review.backends.base import (
    _coerce_prose,
    _extract_json_blob,
    _is_nonsense_body,
    json_object_candidates,
)
from franktheunicorn.review.finding_kind import normalize_kind

if TYPE_CHECKING:
    from franktheunicorn.config.models import LLMBackendConfig
    from franktheunicorn.review.backends.base import PRContext, ReviewFinding

logger = logging.getLogger(__name__)

#: How much of the diff the batch judge sees. The judge decides whether a
#: comment is supported by the change, so it needs the change — but a Spark diff
#: can be enormous, and the findings already name their file and line. A generous
#: window that still bounds the prompt.
_MAX_DIFF_CHARS = 24_000

_CRITERIA = """\
DROP a comment that is:
- not clearly supported by the diff (the claim is speculative or wrong),
- vague or non-actionable ("worth a thought", "a lot of manual state
  management", "we should ensure this is safe" with no specific concern),
- a vague affirmation that names nothing specific ("This looks solid", "this
  is what we need") or only restates what the code does. Approval of that sort
  belongs in the review summary, not a line comment,
- a malformed fragment (e.g. it starts mid-sentence with no subject),
- redundant with another comment shown (keep the clearest one),
- pure style noise the project would not want raised,
- a question the diff shown already answers, and the answer shows no problem.

KEEP a comment that makes a specific, correct, actionable point — a real bug,
a concrete risk, or a genuine question the diff cannot answer.

KEEP, with "kind": "praise", a comment that says specifically what is right
and why and asks for no change ("Reverting the guard makes test_x fail, so the
test pins the fix"). It is shown to the maintainer apart from the issues. Every
other kept comment is "kind": "issue". A comment that confirms the code is
right is praise even when its model called it important — never an issue.

You MAY lightly tighten a kept comment's wording: fix a dropped subject, cut a
redundant clause, or — only when a question's answer is already in the diff
shown and shows a real problem — turn it into a direct statement of that
problem. That revision states what the diff already shows, nothing more; it
is not licence to add a new claim. Otherwise do not change a comment's
technical claim, add praise or hedges, or turn it into a different comment.
Leave it unchanged if it is already fine.

Mark "borderline": true when you are not sure and a closer look at the code
would settle it.

For each comment also return:
- "confidence": 0.0-1.0, how sure you are this verdict and body are correct
  and worth posting as-is (1.0 = certain; lower for a plausible but unverified
  claim),
- "severity": one of "critical" (will break something or lose data),
  "important" (a real bug or risk worth fixing before merge), "nit" (minor or
  optional), "informational" (no action needed, FYI only; always for praise),
- "kind": "issue" or "praise"."""

_BATCH_SYSTEM = f"""\
You are a senior engineer screening draft code-review comments before a
maintainer sees them. For each draft comment, decide whether it is worth
posting on THIS pull request.

{_CRITERIA}

Return ONLY a JSON array with EXACTLY ONE object per comment — if there are N
comments, return N objects — each carrying the comment's 0-based "index":
[{{"index": 0, "keep": true, "reason": "...", "revised": "", "borderline": false,
  "confidence": 0.8, "severity": "important", "kind": "issue"}},
 {{"index": 1, "keep": false, "reason": "...", "revised": "", "borderline": false,
  "confidence": 0.9, "severity": "nit", "kind": "issue"}}]
Use "revised": "" to keep the wording unchanged. Output only the array — no
markdown fences, no commentary, no reasoning before or after it."""

_ONE_SYSTEM = f"""\
You are a senior engineer screening one draft code-review comment before a
maintainer sees it. Decide whether it is worth posting on THIS pull request.

{_CRITERIA}

Return ONLY a JSON object, nothing else:
{{"keep": true, "reason": "...", "revised": "", "borderline": false,
  "confidence": 0.8, "severity": "important", "kind": "issue"}}"""

_VERIFY_SYSTEM = """\
You are verifying one draft code-review comment against the code it targets.
Decide whether the comment's claim is actually correct and worth posting on
this pull request. Be adversarial: if the claim is speculative, already handled
by the surrounding code, or cannot be judged from what is shown, drop it.

Return ONLY a JSON object: {"keep": true|false, "reason": "...",
"confidence": 0.0-1.0, "severity": "critical"|"important"|"nit"|"informational"}.
confidence and severity are optional — omit either if you are not sure."""


@dataclass
class JudgeVerdict:
    """The judge's decision for one finding, aligned 1:1 with the input list."""

    keep: bool
    reason: str = ""
    #: A tightened body, or "" to keep the finding's own body. Only applied when
    #: it survives coercion and is not nonsense.
    revised_body: str = ""
    #: Tier A was unsure; tier B (if enabled) took a closer look.
    borderline: bool = False
    #: Which tier produced this verdict, for logging/telemetry.
    tier: str = "batch"
    #: The judge's own confidence, 0.0-1.0. None when absent/unparseable —
    #: apply_verdicts then leaves the finding's existing value alone.
    confidence: float | None = None
    #: One of critical/important/nit/informational. None when absent/invalid.
    severity: str | None = None
    #: "issue" / "praise", or "" when absent/invalid (review/finding_kind.py).
    kind: str = ""


_VALID_SEVERITIES = frozenset({"critical", "important", "nit", "informational"})


def _parse_confidence(raw: object) -> float | None:
    """Coerce a judge-supplied confidence into [0, 1], or None if unusable."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int | float):
        value = float(raw)
    elif isinstance(raw, str):
        try:
            value = float(raw.strip())
        except ValueError:
            return None
    else:
        return None
    # The clamp would turn NaN into 1.0.
    return max(0.0, min(1.0, value)) if math.isfinite(value) else None


#: A "revised" body that is the judge's verdict about the comment rather than a
#: comment: "The comment is valid and actionable. The diff shows ...". gemma
#: writes its reason into "revised" often enough (29 drafts in a week) that
#: posting the revision as-is would put the judge's notes on the PR.
_VERDICT_TEXT_RE = re.compile(
    r"^\s*(the|this)\s+(comment|finding|concern|suggestion|question|point|issue raised)\s+"
    r"(is|are|raises|highlights|asks|points|correctly|seems|appears|remains)\b"
    r"|\b(comment|finding) is (valid|actionable|correct|accurate|reasonable)\b",
    re.I,
)


def is_verdict_text(text: str) -> bool:
    """Whether *text* reads as a verdict on a comment rather than a comment."""
    return bool(_VERDICT_TEXT_RE.search(text))


def _parse_severity(raw: object) -> str | None:
    """A canonical severity string, or None if *raw* isn't one."""
    if not isinstance(raw, str):
        return None
    value = raw.strip().lower()
    return value if value in _VALID_SEVERITIES else None


def _keep_all(findings: list[ReviewFinding], reason: str) -> list[JudgeVerdict]:
    return [JudgeVerdict(keep=True, reason=reason, tier="skipped") for _ in findings]


def _truncate_diff(diff: str) -> str:
    if len(diff) <= _MAX_DIFF_CHARS:
        return diff
    return diff[:_MAX_DIFF_CHARS] + "\n… (diff truncated)"


def _render_findings(findings: list[ReviewFinding]) -> str:
    lines: list[str] = []
    for i, f in enumerate(findings):
        loc = f.file_path or "(no file)"
        if f.line_number:
            loc += f":{f.line_number}"
        lines.append(f"[{i}] {loc}\n{f.body}")
    return "\n\n".join(lines)


def _get_metered_backend(backend_config: LLMBackendConfig | None) -> object | None:
    """Resolve a backend able to make metered calls, or None to skip judging."""
    if backend_config is None or backend_config.provider == "stub":
        return None
    from franktheunicorn.review.backends import get_backend

    backend = get_backend(backend_config)
    if not hasattr(backend, "metered_call"):
        return None
    return backend


def _batch_items(raw: str) -> tuple[list[dict[str, object]], bool] | None:
    """The verdict objects in *raw*, and whether they are in order.

    The clean case is a JSON array (ordered); a smaller model often returns a
    bare object (one verdict), objects separated by newlines or prose, or the
    array fenced in markdown. Prefer the array, then fall back to harvesting
    every balanced ``{...}`` — those are unordered, so each must carry its own
    ``index``. ``None`` means nothing parseable was found at all.
    """
    blob = _extract_json_blob(raw)
    if isinstance(blob, list):
        items = [x for x in blob if isinstance(x, dict)]
        if items:
            return items, True
    harvested: list[dict[str, object]] = []
    for cand in json_object_candidates(raw):
        try:
            obj = json.loads(cand)
        except ValueError:
            continue
        if isinstance(obj, dict) and "keep" in obj:
            harvested.append(obj)
    return (harvested, False) if harvested else None


def _parse_batch_verdicts(raw: str, n: int) -> list[JudgeVerdict] | None:
    """Parse the batch judge's response into n verdicts, or None if unusable."""
    result = _batch_items(raw)
    if result is None:
        return None
    items, ordered = result
    # Index by the model's own "index" field when present. For a clean (ordered)
    # array we fall back to position; harvested objects are unordered, so one
    # without an index is dropped rather than guessed onto the wrong finding.
    verdicts: list[JudgeVerdict | None] = [None] * n
    for pos, item in enumerate(items):
        raw_idx = item.get("index")
        idx = raw_idx if isinstance(raw_idx, int) else (pos if ordered else None)
        if not isinstance(idx, int) or not (0 <= idx < n):
            continue
        revised = _coerce_prose(str(item.get("revised", "") or "")).strip()
        if _is_nonsense_body(revised) or is_verdict_text(revised):
            revised = ""
        verdicts[idx] = JudgeVerdict(
            keep=bool(item.get("keep", True)),
            reason=str(item.get("reason", "") or ""),
            revised_body=revised,
            borderline=bool(item.get("borderline", False)),
            confidence=_parse_confidence(item.get("confidence")),
            severity=_parse_severity(item.get("severity")),
            kind=normalize_kind(item.get("kind")),
            tier="batch",
        )
    # A finding the batch said nothing about is marked "unruled" so the caller
    # can re-ask about it one-on-one (small models often answer only the first
    # comment of a batch). If that fallback is off, an unruled finding is kept —
    # silence is never a rejection.
    return [v or JudgeVerdict(keep=True, reason="no verdict", tier="unruled") for v in verdicts]


def _finding_location(finding: ReviewFinding) -> str:
    loc = finding.file_path or "(no file)"
    if finding.line_number:
        loc += f":{finding.line_number}"
    return loc


def _judge_one(
    backend: object,
    finding: ReviewFinding,
    diff: str,
    *,
    project_id: int | None,
    pr_id: int | None,
) -> JudgeVerdict:
    """Per-finding batch-criteria judgement, for a finding the batch left unruled.

    A smaller model often answers only the first comment of a batch; asking
    about the rest one at a time is reliable. Returns keep-unchanged on any
    parse or call failure.
    """
    user = (
        f"Comment on {_finding_location(finding)}:\n{finding.body}\n\nDiff:\n{_truncate_diff(diff)}"
    )
    try:
        raw = backend.metered_call(  # type: ignore[attr-defined]
            _ONE_SYSTEM,
            user,
            action_type="judge-one",
            project_id=project_id,
            pr_id=pr_id,
        )
    except Exception:
        logger.warning("Judge per-finding call failed; keeping finding.", exc_info=True)
        return JudgeVerdict(keep=True, reason="per-finding call failed", tier="one")

    blob = _extract_json_blob(raw)
    if not isinstance(blob, dict):
        return JudgeVerdict(keep=True, reason="unparseable per-finding", tier="one")
    revised = _coerce_prose(str(blob.get("revised", "") or "")).strip()
    if _is_nonsense_body(revised) or is_verdict_text(revised):
        revised = ""
    return JudgeVerdict(
        keep=bool(blob.get("keep", True)),
        reason=str(blob.get("reason", "") or ""),
        revised_body=revised,
        borderline=bool(blob.get("borderline", False)),
        confidence=_parse_confidence(blob.get("confidence")),
        severity=_parse_severity(blob.get("severity")),
        kind=normalize_kind(blob.get("kind")),
        tier="one",
    )


def _verify_one(
    backend: object,
    finding: ReviewFinding,
    diff: str,
    *,
    project_id: int | None,
    pr_id: int | None,
) -> JudgeVerdict:
    """Tier B: focused adversarial check of a single borderline finding."""
    user = (
        f"Comment on {_finding_location(finding)}:\n{finding.body}\n\nDiff:\n{_truncate_diff(diff)}"
    )
    try:
        raw = backend.metered_call(  # type: ignore[attr-defined]
            _VERIFY_SYSTEM,
            user,
            action_type="judge-verify",
            project_id=project_id,
            pr_id=pr_id,
        )
    except Exception:
        logger.warning("Judge verify call failed; keeping borderline finding.", exc_info=True)
        return JudgeVerdict(keep=True, reason="verify failed", borderline=True, tier="verify")

    blob = _extract_json_blob(raw)
    if not isinstance(blob, dict):
        return JudgeVerdict(keep=True, reason="unparseable verify", borderline=True, tier="verify")
    return JudgeVerdict(
        keep=bool(blob.get("keep", True)),
        reason=str(blob.get("reason", "") or ""),
        borderline=True,
        confidence=_parse_confidence(blob.get("confidence")),
        severity=_parse_severity(blob.get("severity")),
        tier="verify",
    )


def judge_findings(
    findings: list[ReviewFinding],
    pr_context: PRContext,
    backend_config: LLMBackendConfig | None,
    *,
    diff: str = "",
    verify_borderline: bool = True,
    max_verify: int = 5,
    max_reask: int = 5,
    project_id: int | None = None,
    pr_id: int | None = None,
) -> list[JudgeVerdict]:
    """Judge *findings*, returning a verdict per finding (aligned 1:1).

    Tier A runs one batch call; tier B re-checks each borderline finding when
    ``verify_borderline`` is set, up to ``max_verify`` calls. A finding the
    batch left unruled is re-asked one-on-one (a small model often answers
    only the first comment of a batch), up to ``max_reask`` calls — beyond
    that it is kept, since silence is never a rejection. Any failure keeps
    the finding unchanged — the judge only ever trims, it never blocks review.
    """
    if not findings:
        return []

    backend = _get_metered_backend(backend_config)
    if backend is None:
        return _keep_all(findings, "judge backend unavailable")

    user = (
        f"Pull request diff:\n{_truncate_diff(diff)}\n\n"
        f"There are {len(findings)} draft comments; return {len(findings)} verdict "
        f"object(s).\n\nDraft comments:\n" + _render_findings(findings)
    )
    try:
        raw = backend.metered_call(  # type: ignore[attr-defined]
            _BATCH_SYSTEM,
            user,
            action_type="judge-batch",
            project_id=project_id,
            pr_id=pr_id,
        )
    except Exception:
        logger.warning("Judge batch call failed; keeping all findings.", exc_info=True)
        return _keep_all(findings, "batch call failed")

    verdicts = _parse_batch_verdicts(raw, len(findings))
    if verdicts is None:
        logger.warning("Judge batch response was not a JSON array; keeping all findings.")
        return _keep_all(findings, "unparseable batch response")

    # A finding the batch did not rule on (a small model often answers only the
    # first) is re-asked one-on-one, which such models handle reliably — capped,
    # because on a small judge model the unruled tail can be most of the batch
    # and each re-ask costs what the batch call did. Past the cap the finding
    # is kept as-is: silence is never a rejection.
    reasked = 0
    unruled_total = sum(1 for v in verdicts if v.tier == "unruled")
    for i, verdict in enumerate(verdicts):
        if verdict.tier != "unruled":
            continue
        if reasked >= max_reask:
            verdicts[i] = JudgeVerdict(keep=True, reason="re-ask cap reached", tier="unruled")
            continue
        reasked += 1
        verdicts[i] = _judge_one(backend, findings[i], diff, project_id=project_id, pr_id=pr_id)
    if unruled_total > reasked:
        # A gate that stopped configured work says so at INFO, naming the
        # setting that changes it — the alternative is findings kept for a
        # reason nobody can see in the log.
        logger.info(
            "Judge: %d unruled finding(s) kept without a re-ask (cap %d); "
            "raise judge.max_reask to screen them individually.",
            unruled_total - reasked,
            max_reask,
        )

    if verify_borderline and max_verify > 0:
        spent = 0
        for i, verdict in enumerate(verdicts):
            # Only spend a verify call where it can change the outcome: a
            # borderline finding the batch tier is still keeping.
            if not (verdict.borderline and verdict.keep):
                continue
            if spent >= max_verify:
                break
            spent += 1
            check = _verify_one(backend, findings[i], diff, project_id=project_id, pr_id=pr_id)
            # Keep the batch tier's tightened wording, and its confidence/severity
            # where verify didn't offer its own, even if verify confirms the keep.
            check.revised_body = verdict.revised_body
            if check.confidence is None:
                check.confidence = verdict.confidence
            if check.severity is None:
                check.severity = verdict.severity
            check.kind = check.kind or verdict.kind
            verdicts[i] = check

    dropped = sum(1 for v in verdicts if not v.keep)
    logger.info(
        "Judge: %d finding(s) in, %d dropped, %d kept (%d borderline-verified).",
        len(findings),
        dropped,
        len(findings) - dropped,
        sum(1 for v in verdicts if v.tier == "verify"),
    )
    return verdicts


def apply_verdicts(
    findings: list[ReviewFinding],
    verdicts: list[JudgeVerdict],
) -> tuple[list[ReviewFinding], list[int]]:
    """Return the kept findings (with any revised body applied) and their indices.

    The indices let the caller filter parallel lists (sources, categories) so
    everything stays aligned after the judge drops a finding.
    """
    kept: list[ReviewFinding] = []
    kept_indices: list[int] = []
    for i, (finding, verdict) in enumerate(zip(findings, verdicts, strict=False)):
        if not verdict.keep:
            continue
        updates: dict[str, object] = {}
        if verdict.revised_body:
            updates["body"] = verdict.revised_body
        if verdict.confidence is not None:
            updates["confidence"] = verdict.confidence
        if verdict.severity is not None:
            updates["severity"] = verdict.severity
        if verdict.kind:
            updates["kind"] = verdict.kind
        if updates:
            finding = finding.model_copy(update=updates)
        kept.append(finding)
        kept_indices.append(i)
    return kept, kept_indices
