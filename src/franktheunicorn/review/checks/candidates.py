"""Candidate-first output for the code-review sub-checks.

Why this exists. Measured 2026-11-25 against the configured first backend
(gemma4-26b) over two weeks of apache/spark reviews: each code-review check
ran on ~585 PRs and returned findings on 0-4% of them, while the main review
returned findings on ~40%. Replaying the exact prompts showed why — the model
answered ``{"findings": []}`` in 0.3-0.8s, on a 4K-char diff as readily as on
a 120K one, i.e. without generating anything but the exit the prompt offered
("If the change looks correct, return an empty findings array"). Asking for
the candidate problems FIRST turned 0/N into real findings on the same PRs,
and the model's own candidate list showed the second failure: it lists the
right problem (an unsynchronised field read by a kill thread) and then
"rules it out" by quoting the code's own comment ("used from one thread at a
time") — the exact claim a careful reviewer disproves.

So for a check that opts in (``BaseCheck.candidate_first``):

- the system prompt loses its "return an empty array" exits and gains
  :data:`CANDIDATE_PROTOCOL`, which asks for 3-6 candidates, each with where,
  trigger, outcome and the quoted line that rules it out;
- :func:`parse_candidate_response` keeps the model's findings and then
  applies a deterministic backstop: a candidate with nothing quoted against
  it, or with only a COMMENT quoted against it, becomes a finding unless a
  finding already covers it. A comment is a claim about the code, not
  evidence of what the code does.

The promoted findings are deliberately low severity and go through the same
judge, calibration and tone guard as everything else (see
``run_enabled_checks``); recall comes from here, precision from there.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from franktheunicorn.review.backends.base import (
    SEVERITY_CONFIDENCE,
    ReviewFinding,
    _extract_json_blob,
    parse_llm_response,
)

CANDIDATE_PROTOCOL = """

How to answer. List the 2 to 4 most plausible ways this change could be wrong \
for THIS check, even the ones you are unsure about — a reviewer who lists \
nothing has not read the diff. For each candidate give:
- "where": file:line
- "trigger": the concrete input, state, call order or interleaving (one short \
sentence)
- "outcome": what goes wrong (one short sentence)
- "ruled_out_by": the exact line of CODE, quoted from the diff or the context \
shown, that makes the candidate impossible — or "" if you cannot quote one. \
A comment, docstring or PR description saying it cannot happen does not rule \
it out: that is the claim being checked.
- "severity": critical, important, nit or informational
- "comment": when "ruled_out_by" is "", the comment a reviewer would post (one \
or two sentences, in the voice described above); otherwise ""

Return only this JSON object, nothing else:
{"candidates": [{"where": "path:line", "trigger": "...", "outcome": "...", \
"ruled_out_by": "...", "severity": "...", "comment": "..."}]}
"""

#: The check prompt's own output contract ("Return your review as a JSON
#: object ... schema ... Set category"), replaced by the protocol: two output
#: formats in one prompt made the model write every point twice, and output
#: tokens are what a check pass spends its time on once prefill is cached.
_OUTPUT_CONTRACT_RE = re.compile(r"Return your review as a JSON object.*\Z", re.S)

#: The "nothing to say" exits the check prompts were written with. Removed for
#: candidate-first checks because the protocol replaces them: the answer to a
#: clean PR is candidates that are each ruled out, not an empty object.
_ESCAPE_PATTERNS = (
    re.compile(r"If [^.]*?, return an empty findings array\.[ \t]*"),
    re.compile(r"If you have no findings, return:\s*\{\"findings\": \[\]\}\n?"),
)

#: How close (in lines) a model finding must be to a candidate's line to count
#: as covering it.
_SAME_SPOT_LINES = 5

_WHERE_RE = re.compile(r"^\s*`?(?P<path>[^\s:`]+?)`?(?::(?P<line>\d+))?(?:[-:,]\d+)?\s*$")

#: Line prefixes that mark a comment in the languages Spark-like projects use.
_COMMENT_PREFIXES = ("//", "/*", "*", "#", '"""', "'''", "--", "<!--")


def apply_candidate_protocol(system_prompt: str) -> str:
    """Strip the empty-array exits from *system_prompt* and append the protocol."""
    for pattern in _ESCAPE_PATTERNS:
        system_prompt = pattern.sub("", system_prompt)
    system_prompt = _OUTPUT_CONTRACT_RE.sub("", system_prompt)
    return system_prompt.rstrip() + "\n" + CANDIDATE_PROTOCOL


@dataclass
class Candidate:
    """One way the change might be wrong, as the model listed it."""

    where: str = ""
    trigger: str = ""
    outcome: str = ""
    ruled_out_by: str = ""
    severity: str = ""
    comment: str = ""

    @property
    def file_path(self) -> str:
        m = _WHERE_RE.match(self.where or "")
        return m.group("path") if m else ""

    @property
    def line_number(self) -> int | None:
        m = _WHERE_RE.match(self.where or "")
        if m and m.group("line"):
            return int(m.group("line"))
        return None


@dataclass
class CandidateParse:
    """What a candidate-first response yielded."""

    findings: list[ReviewFinding] = field(default_factory=list)
    candidates: list[Candidate] = field(default_factory=list)
    #: Candidates the backstop turned into findings (also in ``findings``).
    promoted: int = 0
    #: Candidates whose only "rule-out" was a comment.
    comment_rule_outs: int = 0


def _diff_line_for(quote: str, diff: str) -> str | None:
    """The diff line (marker stripped) that *quote* was taken from, if any."""
    needle = " ".join(quote.split())[:60]
    if len(needle) < 8:
        return None
    for raw in diff.splitlines():
        if raw.startswith(("+++", "---", "@@", "diff --git")):
            continue
        body = raw[1:] if raw[:1] in ("+", "-", " ") else raw
        if needle in " ".join(body.split()):
            return body
    return None


def is_comment_rule_out(quote: str, diff: str) -> bool:
    """Whether *quote* rules a candidate out only by citing a comment or doc."""
    stripped = quote.strip().strip("`").strip()
    if not stripped:
        return False
    if stripped.startswith(_COMMENT_PREFIXES):
        return True
    line = _diff_line_for(stripped, diff)
    return line is not None and line.strip().startswith(_COMMENT_PREFIXES)


def _covered(candidate: Candidate, findings: list[ReviewFinding]) -> bool:
    path = candidate.file_path
    line = candidate.line_number
    for f in findings:
        if not path or not f.file_path:
            continue
        if not (f.file_path.endswith(path) or path.endswith(f.file_path)):
            continue
        if line is None or f.line_number is None:
            return True
        if abs(f.line_number - line) <= _SAME_SPOT_LINES:
            return True
    return False


#: An outcome that answers its own candidate: "so this is safe", "which is the
#: expected cleanup path", "matches the intent". The model writes these into
#: "outcome" instead of "ruled_out_by" often enough (measured on Spark PRs)
#: that promoting them would post the model's reassurance as a comment.
_SELF_DISMISSAL_RE = re.compile(
    r"\b(is|are|seems|looks|appears|would be|should be)\s+(likely\s+|probably\s+)?"
    r"(safe|fine|correct|consistent|intended|expected|handled|ok(ay)?)\b"
    r"|\b(the\s+)?(expected|intended|correct)\s+(behavior|behaviour|cleanup|path|result)\b"
    r"|\bwhich matches\b|\bno (issue|problem|bug)\b|\bworth noting\b"
    r"|\bso it (should|will) (run|work|be)\b"
    r"|\b(is|are) (already )?(registered|exported|covered|wired|included|mapped)\b"
    r"|\b(exported|registered|handled|wired) correctly\b",
    re.I,
)


def _promote(candidate: Candidate, check_name: str) -> tuple[ReviewFinding, bool] | None:
    """The finding a kept candidate becomes, and whether the backstop wrote it.

    The model's own ``comment`` (and severity) is used when it wrote one; that
    is a model finding. Without one — a candidate it ruled out with a comment
    quote, or left blank — the finding is composed from the outcome and
    trigger, which is a promotion and never above a nit.
    """
    outcome = " ".join(candidate.outcome.split()).rstrip(".")
    trigger = " ".join(candidate.trigger.split()).rstrip(".")
    comment = " ".join(candidate.comment.split())
    if _SELF_DISMISSAL_RE.search(outcome) or _SELF_DISMISSAL_RE.search(comment):
        return None
    severity = candidate.severity.strip().lower()
    if comment and not candidate.ruled_out_by.strip():
        if severity not in SEVERITY_CONFIDENCE:
            severity = "nit"
        finding = ReviewFinding(
            file_path=candidate.file_path,
            line_number=candidate.line_number,
            title=check_name,
            body=comment,
            severity=severity,
            confidence=SEVERITY_CONFIDENCE[severity],
        )
        return finding, False
    if not outcome:
        return None
    body = f"{outcome} — when {trigger[0].lower() + trigger[1:]}." if trigger else f"{outcome}."
    finding = ReviewFinding(
        file_path=candidate.file_path,
        line_number=candidate.line_number,
        title=check_name,
        body=body,
        # Not the model's own verdict, so never above a nit: the judge and the
        # operator decide whether it is more.
        severity="nit",
        confidence=0.35,
    )
    return finding, True


def _load_object(raw_text: str) -> dict[str, object] | None:
    text = raw_text.strip()
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.S)
    if fence:
        text = fence.group(1)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = _extract_json_blob(text)
    return data if isinstance(data, dict) else None


def parse_candidate_response(raw_text: str, check_name: str, diff: str) -> CandidateParse:
    """Parse a candidate-first response and apply the promotion backstop."""
    result = CandidateParse(findings=parse_llm_response(raw_text))
    data = _load_object(raw_text)
    if data is None:
        return result
    raw_candidates = data.get("candidates")
    if not isinstance(raw_candidates, list):
        return result
    for item in raw_candidates:
        if not isinstance(item, dict):
            continue
        result.candidates.append(
            Candidate(
                where=str(item.get("where") or ""),
                trigger=str(item.get("trigger") or ""),
                outcome=str(item.get("outcome") or ""),
                ruled_out_by=str(item.get("ruled_out_by") or ""),
                severity=str(item.get("severity") or ""),
                comment=str(item.get("comment") or ""),
            )
        )
    for candidate in result.candidates:
        quote = candidate.ruled_out_by.strip()
        if quote:
            if not is_comment_rule_out(quote, diff):
                continue
            result.comment_rule_outs += 1
        if _covered(candidate, result.findings):
            continue
        kept = _promote(candidate, check_name)
        if kept is None:
            continue
        finding, promoted = kept
        result.findings.append(finding)
        result.promoted += int(promoted)
    return result


__all__ = [
    "CANDIDATE_PROTOCOL",
    "Candidate",
    "CandidateParse",
    "apply_candidate_protocol",
    "is_comment_rule_out",
    "parse_candidate_response",
]
