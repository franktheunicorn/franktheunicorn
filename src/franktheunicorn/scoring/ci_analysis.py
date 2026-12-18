"""CI-failure analysis — why a failing check is probably a flake or probably real.

The name-prior classifier in :mod:`franktheunicorn.scoring.merge_readiness`
(``classify_ci`` / ``flake_confidence``) only sees a check's *name* and the
project's learned history for it. This module adds the two signals a reviewer
actually uses, and writes them to ``PullRequest.ci_analysis`` for the
classifier to read back:

- **Layer 1 (deterministic): base-branch comparison.** If the same check is
  failing on the base branch right now, the PR did not cause it — the single
  strongest "not your fault" signal, and free (one API call).
- **Layer 2 (opt-in LLM): read the failure.** For each failing check not
  already explained by the base branch, an LLM reads the check's failure
  output against the PR's changed files and judges: a flake, a real failure
  this PR caused, or a real pre-existing failure. One call per check, so it
  runs only on almost-ready candidates or a button press, never every poll.

Every failure degrades to "no analysis" (an empty dict), which leaves the
name-prior classifier exactly as it was.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from franktheunicorn.review.backends.base import _extract_json_blob
from franktheunicorn.scoring.merge_readiness import CICheck, current_checks

if TYPE_CHECKING:
    from franktheunicorn.backends.base import ForgeClient
    from franktheunicorn.config.models import LLMBackendConfig
    from franktheunicorn.core.models import PullRequest
    from franktheunicorn.review.backends.base import LLMBackend

logger = logging.getLogger(__name__)

#: How much of the failure output and diff the LLM sees per check. Bounds the
#: prompt. The output can carry an Actions job-log excerpt, whose end is where
#: the failure is, so it is clipped from the middle (see :func:`_clip_output`).
_MAX_OUTPUT_CHARS = 10_000
_MAX_DIFF_CHARS = 8_000

#: Job-log excerpting (:func:`excerpt_log`): the failed step's own output, cut
#: to the lines that say what failed, with context, plus its last lines.
_LOG_EXCERPT_CHARS = 8_000
_LOG_TAIL_LINES = 40
_LOG_CONTEXT = 4
#: Lines kept after a line that opens a block (a traceback, sbt's list of
#: failed suites), and before any line that opens or names a failure.
_LOG_BLOCK_AFTER = 25
_LOG_STRONG_AFTER = 8
_LOG_BEFORE = 3
#: One line's share of the budget; a minified blob must not take all of it.
_LOG_MAX_LINE = 500
_LOG_ERROR_LINE = re.compile(
    r"error|fail|exception|traceback|assert|panic|killed|out of memory|timed? ?out|\*\*\* ",
    re.IGNORECASE,
)
#: Lines that open a block whose following lines are the failure: a Python
#: traceback, a unittest failure, sbt's "Failed tests:" / "Error during tests:".
_LOG_BLOCK_START = re.compile(
    r"Traceback \(most recent call last\)|^(?:FAIL|ERROR): \S"
    r"|\[error\] (?:Failed tests|Error during tests):"
)
#: Lines that name a failure outright. Weighed before any merely error-looking
#: line, of which a Spark test log has thousands: its suites log every
#: exception they provoke on purpose, so ``SomethingException:`` is not one.
_LOG_STRONG_LINE = re.compile(
    r"\*\*\* (?:FAILED|ABORTED) \*\*\*|\*\*\* \d+ (?:TESTS?|SUITES?) (?:FAILED|ABORTED) \*\*\*"
    r"|Had test failures in|COMPILATION ERROR|compileIncremental\) Compilation failed"
    r"|^\[error\] \S+\.(?:scala|java):\d+|^##\[error\]|CalledProcessError"
)
#: Never the failure: blank lines, a JVM logger's chatter (Spark's tests print
#: WARN and INFO by the thousand, and a WARN may well say "exception"), and a
#: ScalaTest case that passed.
_LOG_NOISE = re.compile(
    r"^\s*$|^\d\d:\d\d:\d\d\.\d{3} (?:WARN|INFO|DEBUG|TRACE) "
    r"|^\[info\] - (?!.*\*\*\*).*\(\d[^)]*\)\s*$"
)
#: The runner's marker for a step that failed. What follows the last one is
#: post-run cleanup and artifact uploads: the tail of the log, never the reason.
_LOG_STEP_FAILED = re.compile(r"^##\[error\]")
_LOG_GAP = "[...]"
# Actions prefixes every log line with an ISO timestamp.
_LOG_TIMESTAMP = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z ")
_LOG_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

_VERDICTS = frozenset({"flake", "real-pr", "real-pre-existing"})

_LLM_SYSTEM = """\
You are triaging one failing CI check on a pull request. Decide which of these \
it is, using the failure output, the PR's changed files, whether the same \
check is failing on the base branch, and its past flake history:

- "flake": the failure is not about this PR's code — an infra/network error, a \
timeout, a known-flaky test, or a failure unrelated to the changed files.
- "real-pre-existing": a genuine failure, but it is already failing on the base \
branch (or is clearly unrelated to the diff), so this PR did not cause it.
- "real-pr": a genuine failure that this PR's change caused — the failing test \
or build step exercises code the diff touches.

Return ONLY a JSON object: {"verdict": "flake"|"real-pr"|"real-pre-existing", \
"reason": "<one short sentence>"}."""


def excerpt_log(log: str) -> str:
    """The part of a job log that says what failed, capped — a Spark job log is megabytes.

    Three cuts, in order. Everything after the last failed step's
    ``##[error]`` marker goes: that is the job tidying up (container removal,
    ``git config``, artifact uploads), and it was what the old tail-of-the-log
    excerpt quoted for every PySpark job. Noise goes: blank lines, JVM WARN /
    INFO chatter, passing test cases. Then the budget is spent by priority —
    the last lines of what is left; the lines that name a failure, with the
    block after them for a traceback or sbt's list of failed suites; then any
    error-looking line with a little context — nearest the end first, with
    ``[...]`` where lines were skipped.
    """
    lines = [
        _LOG_ANSI.sub("", _LOG_TIMESTAMP.sub("", line)).rstrip()[:_LOG_MAX_LINE]
        for line in log.splitlines()
    ]
    last_failed = max(
        (i for i, line in enumerate(lines) if _LOG_STEP_FAILED.match(line)), default=-1
    )
    if last_failed >= 0:
        lines = lines[: last_failed + 1]
    lines = [line for line in lines if not _LOG_NOISE.search(line)]
    count = len(lines)
    regions: list[tuple[int, int, int]] = [(0, max(0, count - _LOG_TAIL_LINES), count)]
    for i in range(count - 1, -1, -1):
        line = lines[i]
        if _LOG_BLOCK_START.search(line):
            regions.append((1, i - _LOG_BEFORE, i + _LOG_BLOCK_AFTER + 1))
        elif _LOG_STRONG_LINE.search(line):
            regions.append((1, i - _LOG_BEFORE, i + _LOG_STRONG_AFTER + 1))
        elif _LOG_ERROR_LINE.search(line):
            regions.append((2, i - _LOG_CONTEXT, i + _LOG_CONTEXT + 1))
    keep: set[int] = set()
    size = 0
    # Stable sort: within a priority, the order above — nearest the end first.
    for _priority, start, end in sorted(regions, key=lambda region: region[0]):
        new = [j for j in range(max(0, start), min(count, end)) if j not in keep]
        cost = sum(len(lines[j]) + 1 for j in new)
        if size + cost > _LOG_EXCERPT_CHARS:
            continue
        keep.update(new)
        size += cost
    if not keep and lines:
        # Not even the tail fits (very long lines): the end, cut from the front.
        return "\n".join(lines[-_LOG_TAIL_LINES:])[-_LOG_EXCERPT_CHARS:]
    out: list[str] = []
    previous = -1
    for j in sorted(keep):
        if previous >= 0 and j != previous + 1:
            out.append(_LOG_GAP)
        out.append(lines[j])
        previous = j
    # The end of a log is where the failure is; cut from the front if over.
    return "\n".join(out)[-_LOG_EXCERPT_CHARS:]


def _clip_output(text: str) -> str:
    """Bound failure output to ``_MAX_OUTPUT_CHARS``, keeping its head and its end.

    The head is the check's title/summary; the end is the last of the log
    excerpt, where a failure is reported. A plain ``[:n]`` cut the log off.
    """
    if len(text) <= _MAX_OUTPUT_CHARS:
        return text
    head = _MAX_OUTPUT_CHARS // 5
    return f"{text[:head]}\n[...]\n{text[-(_MAX_OUTPUT_CHARS - head) :]}"


def base_failing_checks(client: ForgeClient, owner: str, repo: str, base_sha: str) -> set[str]:
    """Names of checks currently failing on the base branch head, or empty.

    A check failing here too is not evidence about this PR. Any fetch failure
    returns an empty set — a missing base comparison must not invent a signal.
    """
    if not base_sha:
        return set()
    getter = getattr(client, "get_commit_checks", None)
    if not callable(getter):
        return set()
    try:
        raw = getter(owner, repo, base_sha)
    except Exception:
        logger.debug("Could not fetch base-branch checks for %s/%s@%s", owner, repo, base_sha[:12])
        return set()
    failing: set[str] = set()
    for item in raw:
        check = CICheck.from_dict(item) if isinstance(item, dict) else None
        if check is not None and check.failed:
            failing.add(check.name)
    return failing


def _failing_checks(pr: PullRequest) -> list[CICheck]:
    out: list[CICheck] = []
    for item in current_checks(pr):
        check = CICheck.from_dict(item)
        if check is not None and check.failed:
            out.append(check)
    return out


def _llm_verdict_for(
    backend: LLMBackend,
    check: CICheck,
    output_text: str,
    diff: str,
    *,
    base_failing: bool,
    history: tuple[int, int],
    project_id: int | None,
    pr_id: int | None,
) -> dict[str, str] | None:
    """One LLM verdict for one failing check, or None on any failure."""
    flaky, real = history
    user = (
        f"Check: {check.name}\n"
        f"Conclusion: {check.conclusion or 'failure'}\n"
        f"Also failing on base branch: {'yes' if base_failing else 'no'}\n"
        f"Past history: flaked {flaky}x, judged real {real}x\n\n"
        f"Failure output:\n{_clip_output(output_text) or '(none available)'}\n\n"
        f"PR changed code (diff):\n{diff[:_MAX_DIFF_CHARS] or '(unavailable)'}"
    )
    try:
        raw = backend.metered_call(
            _LLM_SYSTEM, user, action_type="ci-analysis", project_id=project_id, pr_id=pr_id
        )
    except Exception:
        logger.warning("CI-analysis LLM call failed for check %s.", check.name, exc_info=True)
        return None
    blob = _extract_json_blob(raw)
    if not isinstance(blob, dict):
        return None
    verdict = str(blob.get("verdict", "")).strip()
    if verdict not in _VERDICTS:
        return None
    return {
        "verdict": verdict,
        "reason": str(blob.get("reason", "") or ""),
        "source": "llm",
        # The run this verdict read: a re-run of the check on the same head is
        # a new run (a new url) and is asked again; the same run is not.
        "url": check.url,
    }


def _cached_llm_verdicts(pr: PullRequest, failing: list[CICheck]) -> dict[str, dict[str, str]]:
    """Verdicts from the stored analysis that still describe these failing runs.

    The analysis runs on every refresh of a merge candidate, and a refresh does
    not mean CI moved: on 2026-12-01 one Spark PR whose red run had not changed
    in four days had been asked about 808 times. A model verdict is kept while
    the head and the check run (its url) are the ones it read.
    """
    stored = pr.ci_analysis if isinstance(pr.ci_analysis, dict) else {}
    if not pr.head_sha or stored.get("sha") != pr.head_sha:
        return {}
    old = stored.get("verdicts")
    if not isinstance(old, dict):
        return {}
    kept: dict[str, dict[str, str]] = {}
    for check in failing:
        verdict = old.get(check.name)
        if (
            isinstance(verdict, dict)
            and verdict.get("source") == "llm"
            and verdict.get("url", "") == check.url
        ):
            kept[check.name] = verdict
    return kept


def analyze_pr_ci(
    pr: PullRequest,
    client: ForgeClient | None,
    *,
    backend_config: LLMBackendConfig | None = None,
    use_llm: bool = False,
    diff: str | Callable[[], str] = "",
    outputs: dict[str, str] | None = None,
    refresh: bool = False,
) -> dict[str, Any]:
    """Analyse ``pr``'s failing checks and set ``pr.ci_analysis`` (caller saves).

    Layer 1 (base comparison) always runs when a client and base SHA are
    available; Layer 2 (LLM) runs per still-unexplained check when ``use_llm``
    and a backend are given. ``outputs`` maps check name -> failure text for the
    LLM; when absent the LLM works from the name, conclusion, base status, and
    history alone. Returns the stored analysis dict (empty when nothing failed).

    A model verdict already stored for the same head and check run is reused
    rather than asked again, unless ``refresh`` (the operator's button). ``diff``
    may be a callable so a caller only fetches it when a call is actually made.
    """
    failing = _failing_checks(pr)
    if not failing:
        pr.ci_analysis = {}
        return {}

    failing_names = {c.name for c in failing}
    owner, repo = pr.project.owner, pr.project.repo

    base_failing: set[str] = set()
    if client is not None:
        base_failing = base_failing_checks(client, owner, repo, pr.base_sha) & failing_names

    verdicts: dict[str, dict[str, str]] = {}
    # Base-explained checks get a deterministic verdict without spending a call.
    for name in base_failing:
        verdicts[name] = {
            "verdict": "real-pre-existing",
            "reason": "also failing on the base branch",
            "source": "base",
        }

    cached = {} if refresh else _cached_llm_verdicts(pr, failing)
    for name, kept in cached.items():
        verdicts.setdefault(name, kept)
    to_ask = [c for c in failing if c.name not in verdicts]
    if to_ask and use_llm and backend_config is None:
        logger.debug("CI analysis for PR #%d: LLM layer on but no backend.", pr.number)

    if to_ask and use_llm and backend_config is not None:
        from franktheunicorn.review.backends import get_backend
        from franktheunicorn.scoring.merge_readiness import check_history_for

        backend = get_backend(backend_config)
        if hasattr(backend, "metered_call"):
            history = check_history_for(pr.project)
            if outputs is None and client is not None:
                fetch_outputs = getattr(client, "get_commit_check_outputs", None)
                if callable(fetch_outputs):
                    try:
                        outputs = {
                            str(k): str(v)
                            for k, v in fetch_outputs(owner, repo, pr.head_sha).items()
                        }
                    except Exception:
                        logger.debug(
                            "Could not fetch check outputs for %s/%s#%d", owner, repo, pr.number
                        )
            outputs = outputs or {}
            diff_text = diff() if callable(diff) else diff
            for check in to_ask:
                verdict = _llm_verdict_for(
                    backend,
                    check,
                    outputs.get(check.name, ""),
                    diff_text,
                    base_failing=check.name in base_failing,
                    history=history.get(check.name, (0, 0)),
                    project_id=pr.project_id,
                    pr_id=pr.pk,
                )
                if verdict is not None:
                    verdicts[check.name] = verdict

    analysis: dict[str, Any] = {
        "sha": pr.head_sha,
        "base_failing": sorted(base_failing),
        "verdicts": verdicts,
    }
    pr.ci_analysis = analysis
    logger.info(
        "CI analysis for %s/%s#%d: %d failing, %d base-explained, %d verdict(s) "
        "(%d reused from this head's earlier analysis)",
        owner,
        repo,
        pr.number,
        len(failing),
        len(base_failing),
        len(verdicts),
        len(cached),
    )
    return analysis
