"""
Generalized agent-CLI code reviewer.

Any headless coding agent that takes a prompt on the command line and
prints free-form text can act as a reviewer. We feed it the same
``<file>:<line> - [Severity] <title>`` block-format prompt CodeRabbit
produces and parse the output with the shared parser. The seeded
agents — ``claude``, ``codex``, ``pi``, ``cursor-agent`` — differ only in
how a prompt becomes argv, which is delegated to
:meth:`AgentCLIReviewerConfig.build_invocation`. An entry with
``review_focus="security"`` gets the security-only prompt instead, with the
project's documented trust boundaries prepended (see
:func:`build_review_prompt`).

This is the generalization of ``review/claude_cli.py`` (which now delegates
here for backwards compatibility). Degrades gracefully: an empty diff, a
missing binary, a CLI error, or unparseable output all yield ``[]`` — it
never raises.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from franktheunicorn.core.models import ReviewDraft
from franktheunicorn.core.untrusted import UNTRUSTED_CONTENT_RULE, fence, fence_note, fresh_nonce
from franktheunicorn.review.antipattern import (
    check_against_anti_patterns,
    record_anti_pattern_matches,
)
from franktheunicorn.review.backends.base import is_no_comment_body
from franktheunicorn.review.coderabbit import parse_prompt_only_output
from franktheunicorn.review.dedup import is_duplicate_finding
from franktheunicorn.review.prior_comments import seen_keys_from_drafts
from franktheunicorn.review.prompt import (
    COMMENT_VOICE,
    REVIEWING_GUIDANCE,
    format_matched_areas_section,
)
from franktheunicorn.review.tool_executor import (
    DEFAULT_TIMEOUT_SECONDS,
    ExecResult,
    LocalExecutor,
    ToolExecutor,
)

if TYPE_CHECKING:
    from franktheunicorn.config.models import AgentCLIReviewerConfig
    from franktheunicorn.core.models import Project, PullRequest
    from franktheunicorn.review.prior_comments import PriorComment

logger = logging.getLogger(__name__)

_GIT_DIFF_TIMEOUT_SECONDS = 30

_SEVERITY_CONFIDENCE: dict[str, float] = {
    "critical": 0.9,
    "high": 0.8,
    "medium": 0.6,
    "low": 0.4,
    "nit": 0.3,
}

# Shared prompt template. General-purpose agents (claude, codex, pi) all
# receive this identical instruction; only argv assembly differs per agent.
_PROMPT_TEMPLATE = """\
You are a senior code reviewer. Review the diff the way the maintainer reviews:
design and semantics first, then dead code or odd structure this change added.
Skip formatting, naming, and import order.

{reviewing_guidance}

{untrusted_rule}
{magpie_skills_section}{review_guidance_section}{review_areas_section}{prior_comments_section}For EACH issue, emit a block in EXACTLY this format, separated by lines of
five or more equals signs:

<file_path>:<line_number> - [<Severity>] <Category>: <Short title>

<the GitHub comment: 1-2 sentences in the voice above. This text is what
gets posted. The direction goes here. Do not write a paragraph.>

Do not emit a **Suggestion:** line. That line is posted as a GitHub
suggestion block and replaces the commented lines verbatim. Only add one
when you have the exact replacement text for those lines, which is rare.

=============

Severity must be one of: Critical, High, Medium, Low, Nit.
Category must be one of: correctness, security, backport, test-coverage,
style, naming, architectural, issue-link, other. Pick the best fit;
when in doubt use "other". The category prefixes the title so the finding
can be routed (a security concern lands in the Security Findings queue).
File paths must be relative to the repository root, exactly as they appear
in the diff. Line numbers must refer to the new file.

If there are no substantive issues, output exactly: Review completed
When there are findings, the blocks are your ENTIRE output — no opening
summary ("Here are my findings", "Two findings"), no closing remark. Your
first line is either a block header or "Review completed", never both.

{fence_note}

Diff:
{diff}
"""

# Security-focused variant, selected by ``review_focus="security"``. Same
# output contract (the shared parser reads it), two additions: the brief is
# security-only, and the project's documented trust boundaries go in ahead of
# the diff so the agent can tell a real crossing from behavior the project
# declares trusted — the difference between "crafted Parquet footer loads a
# class" (finding) and "submitted SQL runs code" (Spark's documented design).
# The agent runs inside a checkout of the repo, and the prompt says so:
# reading the surrounding code is the one thing this pass can do that the
# one-shot LLM security check cannot.
_SECURITY_PROMPT_TEMPLATE = """\
You are a senior security reviewer. Review the diff below and identify ONLY
security-relevant issues: vulnerabilities introduced or exposed by the change,
security controls it weakens or bypasses, and trust-boundary shifts (code or
data moving from a trusted path to an untrusted one, or the reverse). Skip
everything else — no style, naming, test-coverage, or architecture comments.

You are running in a checkout of the repository. Read the surrounding code
before reporting: whether input is actually attacker-reachable is usually
decided outside the diff. If you cannot name the boundary, do not emit the
finding. Behavior the security model declares trusted is not a finding.

{comment_voice}

{untrusted_rule}

{security_model_section}
{magpie_skills_section}{review_guidance_section}{review_areas_section}{prior_comments_section}For EACH security issue, emit a block in EXACTLY this format, separated by
lines of five or more equals signs:

<file_path>:<line_number> - [<Severity>] security: <Short title>

<the GitHub comment: 1-2 sentences in the voice above. Name what looks wrong
and which trust boundary it crosses. If you are not sure it is reachable,
ask the author to walk through it instead of writing an advisory. The
direction goes here.>

Do not emit a **Suggestion:** line unless it is the exact replacement text
for the commented lines. It is posted as a GitHub suggestion block.

=============

Severity must be one of: Critical, High, Medium, Low, Nit.
File paths must be relative to the repository root, exactly as they appear
in the diff. Line numbers must refer to the new file.

If there are no security issues, output exactly: Review completed
When there are findings, the blocks are your ENTIRE output — no opening
summary ("Here are my findings", "Two findings"), no closing remark. Your
first line is either a block header or "Review completed", never both.

{fence_note}

Diff:
{diff}
"""

_SECURITY_MODEL_KNOWN_SECTION = """\
## Project Security Model / Trust Boundaries
The project documents the following trust boundaries. Treat them as
authoritative: behavior they declare trusted or expected is NOT a finding, no
matter how it looks in isolation. Report what crosses a boundary the model
draws, not what the model permits:
{security_model}
"""

_SECURITY_MODEL_UNKNOWN_SECTION = """\
## Project Security Model / Trust Boundaries
The project has not documented a security model. Assess on the merits of the
diff and the surrounding code, and say which trust boundary each finding
crosses so the operator can judge it against the project's stance.
"""


@dataclass
class AgentCLIFinding:
    """A single finding produced by an agent-CLI review."""

    file_path: str
    line_number: int | None
    severity: str
    title: str
    body: str
    suggestion: str = ""


def build_review_prompt(
    config: AgentCLIReviewerConfig,
    diff: str,
    security_model: str = "",
    review_guidance: str = "",
    review_areas_of_interest: list[str] | None = None,
    prior_comments: str = "",
    nonce: str = "",
    magpie_skills: str = "",
    matched_areas: list[str] | None = None,
) -> str:
    """Pick and fill the prompt template for the reviewer's ``review_focus``.

    The diff and the prior comments are contributor text and go inside
    nonce-marked fences (``core.untrusted``); ``nonce`` is for tests.

    ``security_model`` only reaches the security template; a general reviewer
    has no use for it and a security reviewer without one gets an explicit
    "not documented" section, so the agent doesn't invent a stance for the
    project. ``review_guidance`` is the per-project prose (release-process
    concerns, convention nudges) and reaches both templates — it is the
    project-specific voice that the default "How to review" block can't carry.
    ``review_areas_of_interest`` is the per-project watch list — short
    descriptors of areas to flag for extra consideration when touched — and
    also reaches both templates. ``matched_areas`` is the subset this PR is
    known to touch (``scoring.areas.format_matches_for_prompt``), set out
    under the list so the agent starts there instead of deciding for itself
    which of a dozen areas a forty-file diff is about.

    ``magpie_skills`` is the auto-injected Magpie skill text for this
    reviewer's focus (resolved by the caller from the project's
    ``magpie_skills_enabled`` flag via :func:`magpie.skills.skills_block`).
    Empty by default — a project with no vendored skills, or one that disabled
    them, gets the same prompt it always did. It rides ahead of the project's
    own guidance so the project's stance can override the borrowed rubric.
    """
    guidance = (review_guidance or "").strip()
    guidance_section = (
        f"\nProject-specific review guidance (treat as authoritative):\n{guidance}\n"
        if guidance
        else ""
    )
    magpie_section = f"\n{magpie_skills}" if magpie_skills.strip() else ""
    areas = [a.strip() for a in (review_areas_of_interest or []) if a.strip()]
    areas_section = (
        "\nAreas of interest — flag for extra consideration when the PR touches these:\n"
        + "\n".join(f"- {a}" for a in areas)
        + "\n"
        if areas
        else ""
    )
    matched_section = format_matched_areas_section(matched_areas)
    if matched_section:
        areas_section += f"\n{matched_section}\n"
    nonce = nonce or fresh_nonce()
    prior = (prior_comments or "").strip()
    prior_comments_section = f"\n{fence('prior comments', prior, nonce)}\n" if prior else ""
    fenced_diff = fence("diff", diff, nonce)
    if config.review_focus == "security":
        section = (
            _SECURITY_MODEL_KNOWN_SECTION.format(security_model=security_model.strip())
            if security_model.strip()
            else _SECURITY_MODEL_UNKNOWN_SECTION
        )
        return _SECURITY_PROMPT_TEMPLATE.format(
            comment_voice=COMMENT_VOICE,
            untrusted_rule=UNTRUSTED_CONTENT_RULE,
            security_model_section=section,
            magpie_skills_section=magpie_section,
            review_guidance_section=guidance_section,
            review_areas_section=areas_section,
            prior_comments_section=prior_comments_section,
            fence_note=fence_note(nonce),
            diff=fenced_diff,
        )
    return _PROMPT_TEMPLATE.format(
        reviewing_guidance=REVIEWING_GUIDANCE,
        untrusted_rule=UNTRUSTED_CONTENT_RULE,
        magpie_skills_section=magpie_section,
        review_guidance_section=guidance_section,
        review_areas_section=areas_section,
        prior_comments_section=prior_comments_section,
        fence_note=fence_note(nonce),
        diff=fenced_diff,
    )


class AgentCLIRunError(RuntimeError):
    """The CLI didn't produce a review. Distinct from a clean one, which is ``[]``."""


class AgentCLIUsageLimitError(AgentCLIRunError):
    """The account behind the CLI is out of usage, so every reviewer on it is."""


class AgentCLIRateLimitError(AgentCLIRunError):
    """The model gateway turned the CLI away for now (a 429): try this PR again later.

    Not a usage limit: nothing about the account is exhausted, so the command is
    not paused. Seen 2026-12-01 from pi on llm.apache.org, whose key allows four
    requests in flight and 429s the fifth ("Limit type: max_parallel_requests")
    while frank's own review calls held the other four.
    """


#: Markers of a gateway saying "not now" on a run that produced no review.
_RATE_LIMIT_MARKERS = ("rate limit exceeded", "too many requests", "429:", "429 ", "ratelimit")


def looks_rate_limited(result: ExecResult) -> bool:
    """Whether a run that produced no review was turned away by a rate limit."""
    from franktheunicorn.review.tool_executor import agent_stderr

    stdout = (result.stdout or "").strip()
    if result.ok and stdout:
        return False
    if any(b.file_path for b in parse_prompt_only_output(stdout)):
        return False
    text = f"{agent_stderr(result.stderr)} {stdout[:300]}".lower()
    return any(m in text for m in _RATE_LIMIT_MARKERS)


#: cursor-agent exits 1 with "ActionRequiredError: You've reached your monthly
#: usage limit ..." on stderr, once per reviewer per PR, forever.
_USAGE_LIMIT_MARKERS = ("usage limit", "spend limit")

#: A monthly limit won't lift in minutes; this buys one cheap failed probe an hour.
USAGE_LIMIT_PAUSE_SECONDS = 3600.0

#: Keyed by command, not reviewer name: cursor-agent, -grok and -k3-max share one account.
_usage_paused_until: dict[str, float] = {}


def _usage_key(config: AgentCLIReviewerConfig) -> str:
    """The command, plus the box when it runs over ssh: another box, maybe another login."""
    r = config.remote
    where = f"{' '.join(r.ssh_command)} {r.user}@{r.host}:{r.port}: " if r.mode == "ssh" else ""
    return where + " ".join(config.cli_argv)


def note_usage_limit(config: AgentCLIReviewerConfig, result: ExecResult) -> bool:
    """Pause *config*'s command if *result* is it running out of usage.

    Only a run with no review counts: a review may quote "usage limit", but claude
    puts its limit notice on stdout, so stdout's head counts when it holds no finding.
    """
    from franktheunicorn.review.tool_executor import agent_stderr

    stdout = (result.stdout or "").strip()
    if result.ok and stdout:
        return False
    if any(b.file_path for b in parse_prompt_only_output(stdout)):
        stdout = ""
    text = f"{agent_stderr(result.stderr)} {stdout[:300]}"
    if not any(m in text.lower() for m in _USAGE_LIMIT_MARKERS):
        return False
    key = _usage_key(config)
    _usage_paused_until[key] = time.monotonic() + USAGE_LIMIT_PAUSE_SECONDS
    logger.warning(
        "%s is out of usage; pausing every reviewer on `%s` for %d min: %s",
        config.name,
        key,
        USAGE_LIMIT_PAUSE_SECONDS // 60,
        text.strip()[:300],
    )
    return True


def usage_paused(config: AgentCLIReviewerConfig) -> bool:
    """Whether *config*'s CLI is paused for a usage limit. Expiry un-pauses it."""
    key = _usage_key(config)
    deadline = _usage_paused_until.get(key)
    if deadline is None:
        return False
    if time.monotonic() < deadline:
        return True
    # pop, not del: the pool lanes and the interactive drain can both see it expire.
    _usage_paused_until.pop(key, None)
    logger.info("%s usage-limit pause expired; the next review probes it.", key)
    return False


#: Exit-0 output that is the CLI refusing, not reviewing. cursor-agent exits 0
#: on both an unknown --model and an untrusted workspace.
_REFUSAL_MARKERS = ("cannot use this model",)

#: The templates' "nothing to report" line. Output that ends with it came from
#: the model, whatever it says before it: the untrusted-content rule asks the
#: model to name an injection attempt in a sentence, and a PR that tries one
#: on cursor-agent quotes "--trust", which reads as a refusal.
_CLEAN_SENTINEL = "review completed"


def _ends_with_sentinel(stdout: str) -> bool:
    lines = [line.strip() for line in (stdout or "").splitlines() if line.strip()]
    return bool(lines) and lines[-1].rstrip(".").lower() == _CLEAN_SENTINEL


def _auth_hint(config: AgentCLIReviewerConfig, stderr: str) -> str:
    """The log-in advice suffix for a failed CLI, or "" — shared by the
    non-zero-exit and the exit-0-no-output paths."""
    from franktheunicorn.review.tool_executor import auth_failure_advice, looks_like_auth_failure

    if not looks_like_auth_failure(stderr):
        return ""
    return " " + auth_failure_advice(
        config.name, config.cli_argv[0], remote=config.remote.mode == "ssh"
    )


def run_agent_cli_review(
    cwd: str,
    base_commit: str,
    config: AgentCLIReviewerConfig,
    executor: ToolExecutor | None = None,
    *,
    security_model: str = "",
    review_guidance: str = "",
    review_areas_of_interest: list[str] | None = None,
    prior_comments: str = "",
    magpie_skills: str = "",
    matched_areas: list[str] | None = None,
) -> list[AgentCLIFinding]:
    """
    Run the agent CLI against the diff between ``base_commit`` and HEAD.

    ``cwd`` must be a directory containing the project's git checkout —
    either a local path (for ``LocalExecutor``) or a remote path returned
    by ``RemoteSSHExecutor.prepare_repo``. Returns an empty list when the
    diff is empty or the review found nothing; raises ``AgentCLIRunError``
    when the CLI didn't review at all (git diff failed, CLI missing, timed
    out, non-zero exit, an exit-0 refusal, or exit 0 with no output at all),
    so the caller records a failure rather than a clean run.

    Argv assembly is delegated to ``config.build_invocation`` so the same
    body serves flag-style agents (claude, pi) and subcommand-style agents
    (codex).

    ``security_model`` is the project's documented trust boundaries, used
    only when ``config.review_focus`` is ``"security"`` — the caller (the
    worker) resolves it from the project config. ``review_guidance`` is the
    per-project review-voice prose (release-process concerns, convention
    nudges) and reaches both the general and security templates.
    ``review_areas_of_interest`` is the per-project watch list — short
    descriptors of areas to flag for extra consideration when touched — and
    ``matched_areas`` the ones this PR is known to touch.
    """
    if executor is None:
        executor = LocalExecutor()

    diff_result = executor.run(
        ["git", "diff", base_commit, "HEAD"],
        cwd=cwd,
        timeout=_GIT_DIFF_TIMEOUT_SECONDS,
    )
    if diff_result is None or not diff_result.ok:
        # WARNING, not DEBUG. This is a reviewer the operator explicitly enabled
        # declining to run, and at DEBUG the whole path was invisible: the symptom
        # is "claude_cli never fires" with a completely clean INFO log.
        logger.warning(
            "%s review skipped: git diff %s..HEAD failed in %s%s",
            config.name,
            base_commit,
            cwd,
            f" — {(diff_result.stderr or '').strip()[:300]}"
            if diff_result is not None
            else " — the executor returned nothing (SSH command failed or timed out)",
        )
        raise AgentCLIRunError(f"git diff {base_commit}..HEAD failed")

    diff = diff_result.stdout
    if not diff.strip():
        logger.info(
            "%s review skipped: no diff between %s and HEAD in %s "
            "(the checkout may not have the PR head fetched).",
            config.name,
            base_commit,
            cwd,
        )
        return []

    if len(diff) > config.max_diff_chars:
        # Truncate at a line boundary to avoid breaking hunks mid-line.
        cutoff = diff.rfind("\n", 0, config.max_diff_chars)
        if cutoff <= 0:
            cutoff = config.max_diff_chars
        diff = diff[:cutoff] + "\n[...diff truncated...]\n"

    prompt = build_review_prompt(
        config,
        diff,
        security_model,
        review_guidance,
        review_areas_of_interest,
        prior_comments,
        magpie_skills=magpie_skills,
        matched_areas=matched_areas,
    )

    cmd = list(config.cli_argv) + config.build_invocation(prompt)

    timeout = config.timeout_seconds if config.timeout_seconds > 0 else DEFAULT_TIMEOUT_SECONDS
    # The argv, once, at INFO. Without it there is no way to tell from a log
    # whether the CLI was invoked at all, let alone whether `cli_path`,
    # `prompt_mode` and `model_flag` came out the way the YAML meant them to —
    # and a wrong prompt_mode (`codex -p …` instead of `codex exec …`) fails by
    # producing no findings, which looks identical to not running.
    # The prompt is replaced by name, not sliced off by index. Slicing was wrong
    # for every reviewer whose model is unset: codex and pi ship with model="",
    # so build_invocation returns just [prompt_arg, prompt] and the window landed
    # on the prompt itself — logging the entire 60,000-char diff, private-repo
    # source and all, at INFO on every PR.
    shown = " ".join(f"<prompt: {len(prompt)} chars>" if part == prompt else part for part in cmd)
    logger.info(
        "%s review: running %s in %s (timeout %ds, %d diff chars)",
        config.name,
        shown,
        cwd,
        timeout,
        len(diff),
    )
    from franktheunicorn.review.tool_executor import (
        agent_stderr,
        guard_notes,
        guard_refusal,
        run_agent,
    )

    started = time.monotonic()
    # The checkout is the PR author's; its agent config is moved out for the
    # run (see tool_executor.AGENT_CONFIG_ENTRIES).
    result = run_agent(executor, cmd, cwd=cwd, timeout=timeout)
    elapsed = time.monotonic() - started
    if result is not None and (refused := guard_refusal(result.returncode, result.stderr)):
        # Not "the CLI exited 97": the agent never started, and the reason is
        # the guard's, so that is what the log says.
        where = " on the remote" if config.remote.mode == "ssh" else ""
        logger.error(
            "%s review did not run: %s in %s.%s",
            config.name,
            refused,
            cwd,
            f" A non-interactive shell{where} may not have your login shell's PATH; "
            "give the full path as this reviewer's `command`."
            if result.returncode == 127
            else "",
        )
        raise AgentCLIRunError(f"agent guard did not start {cmd[0]}: {refused}")
    for note in guard_notes(result.stderr if result is not None else ""):
        logger.warning("%s review in %s: %s", config.name, cwd, note)
    if result is None:
        # The single loudest silent failure on this path: for a RemoteSSHExecutor
        # this is "the ssh_command did not come back" — a bad `ssh_command`, an
        # unreachable workspace, or the CLI hanging past the timeout — and it
        # returned an empty list with no log line whatsoever.
        #
        # The elapsed time tells those apart, which the old message could only
        # list as three guesses: a run that used its whole budget timed out, and
        # one that came back in two seconds never reached the agent at all.
        if elapsed >= timeout * 0.95:
            logger.error(
                "%s review timed out: %s used its whole %ds budget in %s and was killed. "
                "A real review of a large diff can take longer — raise "
                "agent_cli_reviewers[%s].timeout_seconds, or cut max_diff_chars.",
                config.name,
                cmd[0],
                timeout,
                cwd,
                config.name,
            )
        else:
            logger.error(
                "%s review failed after only %.1fs of a %ds budget, so %s never ran: the "
                "executor returned nothing. For remote.mode: ssh this is ssh_command "
                "failing or %s missing on the remote — the worker checks both at startup, "
                "so look for the 'Agent CLI %r' preflight lines above.",
                config.name,
                elapsed,
                timeout,
                cmd[0],
                cwd,
                config.name,
            )
        raise AgentCLIRunError(f"{cmd[0]} returned nothing after {elapsed:.0f}s")
    if note_usage_limit(config, result):
        raise AgentCLIUsageLimitError(f"{cmd[0]} is out of usage")
    if looks_rate_limited(result):
        logger.warning(
            "%s was rate-limited by its model gateway; the PR stays owed and is tried "
            "again later: %s",
            config.name,
            agent_stderr(result.stderr)[:300] or (result.stdout or "")[:300],
        )
        raise AgentCLIRateLimitError(f"{cmd[0]} was rate-limited")
    if not result.ok:
        from franktheunicorn.review.tool_executor import (
            looks_like_workspace_trust_refusal,
            workspace_trust_advice,
        )

        stderr = agent_stderr(result.stderr)
        # stdout as well as stderr: cursor-agent puts the trust notice on stderr,
        # but which stream a CLI picks for a refusal is not something to rely on.
        trust = (
            " " + workspace_trust_advice(config.name)
            if looks_like_workspace_trust_refusal(stderr, result.stdout)
            else ""
        )
        auth = _auth_hint(config, stderr)
        logger.error(
            "%s CLI exited with code %d: %s%s%s",
            config.name,
            result.returncode,
            stderr[:500] or "(no stderr)",
            trust,
            auth,
        )
        raise AgentCLIRunError(f"{cmd[0]} exited with code {result.returncode}")

    blocks = parse_prompt_only_output(result.stdout)
    if _ends_with_sentinel(result.stdout):
        # The model said it is done; file-less text around that is its narration.
        blocks = [b for b in blocks if b.file_path]
    # The parser makes a file-less "finding" out of any text, refusals included.
    if not any(b.file_path for b in blocks) and not _ends_with_sentinel(result.stdout):
        from franktheunicorn.review.tool_executor import (
            looks_like_workspace_trust_refusal,
            workspace_trust_advice,
        )

        # Head only: the review itself may quote "--trust" or "cannot use this model".
        # The guard's notes are not the CLI talking, and would fill the window.
        output = f"{(result.stdout or '').strip()[:300]} {agent_stderr(result.stderr)[:300]}"
        untrusted = looks_like_workspace_trust_refusal(output)
        if untrusted or any(m in output.lower() for m in _REFUSAL_MARKERS):
            logger.error(
                "%s CLI exited 0 but refused to review: %s%s",
                config.name,
                output.strip()[:300],
                " " + workspace_trust_advice(config.name) if untrusted else "",
            )
            raise AgentCLIRunError(f"{cmd[0]} refused: {output.strip()[:120]}")
        if not (result.stdout or "").strip():
            # Exit 0 with literally no stdout is not a clean review: the prompt
            # requires "Review completed" or finding blocks, so the CLI did not
            # review. codex does exactly this on a dead login — it retries,
            # prints "401 Unauthorized" to stderr, and still exits 0 — which
            # read as a clean run and cost every PR a reviewer nobody noticed
            # was dead.
            stderr = agent_stderr(result.stderr)
            tail = stderr.strip()[-300:]
            logger.error(
                "%s CLI exited 0 but produced no output%s.%s",
                config.name,
                f" (stderr ends: {tail!r})" if tail else " (no stderr)",
                _auth_hint(config, stderr),
            )
            raise AgentCLIRunError(f"{cmd[0]} produced no output")
    if not blocks:
        # Ran fine, said nothing parseable. Distinguishing "clean review" from
        # "the model ignored the output format" needs the raw head of stdout.
        logger.info(
            "%s review returned no findings (%d bytes of output%s).",
            config.name,
            len(result.stdout or ""),
            f", starting {result.stdout.strip()[:120]!r}" if (result.stdout or "").strip() else "",
        )
    return [
        AgentCLIFinding(
            file_path=b.file_path,
            line_number=b.line_number,
            severity=b.severity,
            title=b.title,
            body=b.body,
            suggestion=b.suggestion,
        )
        for b in blocks
    ]


def create_drafts_from_agent_cli(
    pr: PullRequest,
    findings: list[AgentCLIFinding],
    project: Project | None = None,
    *,
    source: str,
    diff_source: str = "",
    deduplicate: bool = True,
    prior_comments: list[PriorComment] | None = None,
    operator: str = "",
) -> list[ReviewDraft]:
    """
    Convert agent-CLI findings into ``ReviewDraft`` rows, attributed to
    ``source`` (the reviewer's name, e.g. ``"claude"``/``"codex"``/``"pi"``).

    Anti-patterns gate every finding before it is persisted. When
    ``deduplicate`` is set (the default), a finding that matches an existing
    draft on the PR — same file, near line, similar body — does not create a
    second draft; instead ``source`` is appended to the existing draft's
    ``sources`` so the PR isn't spammed once per agent while attribution
    still records every reviewer that flagged the spot.
    """
    drafts: list[ReviewDraft] = []

    # Snapshot existing drafts once so cross-agent dedup compares against
    # both prior tools and agents that already ran this PR.
    existing: list[ReviewDraft] = list(pr.review_drafts.all()) if deduplicate else []
    # Seeded from what is already filed, so the reviewers that run after this
    # one do not each file their own copy of the same +1.
    filed = existing if deduplicate else list(pr.review_drafts.all())
    seen_comments: set[str] = seen_keys_from_drafts(d.comment_body for d in filed)

    for finding in findings:
        if is_no_comment_body(finding.body):
            logger.info(
                "Dropped %s finding %r: it says nothing earns a comment", source, finding.title
            )
            continue
        # Decided here, applied after the two gates below: the rewrite replaces
        # the body both of them key on. An anti-pattern written to kill this
        # finding does not match "+1 @bob", and the dedup compares the short +1
        # against the old long body and falls under the similarity threshold.
        # Called even with no prior comments: a model-authored "+1" body with
        # nothing to point at still needs dropping.
        from franktheunicorn.review.prior_comments import adjust_for_prior_comments

        action, rewritten = adjust_for_prior_comments(
            finding.file_path,
            finding.line_number,
            finding.body,
            prior_comments or [],
            operator=operator,
            seen=seen_comments,
        )
        plus_one_body = ""
        if action == "drop":
            logger.info(
                "Dropped %s finding '%s' — already on the PR",
                source,
                finding.title,
            )
            continue
        if action == "plus_one":
            plus_one_body = rewritten

        # Severity coerced here, not at persistence time, so the title-echo
        # and nit-strip rewrites are in effect for the gates below —
        # otherwise a re-run's similarity dedup compares a fresh raw body
        # against the stripped body already on disk.
        from franktheunicorn.review.drafter import (
            _coerce_severity,
            _derive_category,
            _strip_nit_prefix_if_severe,
            _strip_title_echo,
        )

        coerced_severity = _coerce_severity(finding.severity, finding.title)
        category = _derive_category(finding.title)
        stripped_body = _strip_nit_prefix_if_severe(
            _strip_title_echo(finding.title, finding.body), coerced_severity
        )
        if stripped_body != finding.body:
            finding = replace(finding, body=stripped_body)

        matches = check_against_anti_patterns(finding.body, project)
        if matches:
            record_anti_pattern_matches(matches)
            logger.info(
                "Suppressed %s finding '%s' — matched anti-pattern(s): %s",
                source,
                finding.title,
                ", ".join(ap.pattern_text[:40] for ap in matches),
            )
            continue

        if deduplicate:
            dup = _find_duplicate_draft(existing, finding)
            if dup is None and plus_one_body:
                # A draft filed on an earlier pass carries the +1 text, which
                # no longer resembles the finding it came from.
                dup = _find_duplicate_draft(
                    existing,
                    AgentCLIFinding(
                        file_path=finding.file_path,
                        line_number=finding.line_number,
                        severity=finding.severity,
                        title=finding.title,
                        body=plus_one_body,
                    ),
                )
            if dup is not None:
                # Filed before, called fixed since, and here it is again.
                from franktheunicorn.review.rounds import resurface

                resurface(dup, source)
                if source not in dup.sources:
                    dup.sources = [*dup.sources, source]
                    dup.save(update_fields=["sources", "updated_at"])
                logger.info(
                    "Deduped %s finding '%s' into existing draft #%s (sources=%s)",
                    source,
                    finding.title,
                    dup.pk,
                    dup.sources,
                )
                continue

        # Gates are past; the body can become the +1 now.
        if plus_one_body:
            finding = AgentCLIFinding(
                file_path=finding.file_path,
                line_number=finding.line_number,
                severity=finding.severity,
                title=finding.title,
                body=plus_one_body,
            )

        confidence = _SEVERITY_CONFIDENCE.get(finding.severity, 0.5)

        draft = ReviewDraft.objects.create(
            pull_request=pr,
            file_path=finding.file_path,
            line_number=finding.line_number,
            comment_body=finding.body,
            suggestion=finding.suggestion,
            confidence=confidence,
            severity=coerced_severity,
            category=category,
            status="pending",
            sources=[source],
            backend_used=source,
            diff_source=diff_source,
        )
        drafts.append(draft)
        existing.append(draft)

    return drafts


def _find_duplicate_draft(
    existing: list[ReviewDraft],
    finding: AgentCLIFinding,
) -> ReviewDraft | None:
    """Return the first existing draft that duplicates ``finding``, if any."""
    for draft in existing:
        if is_duplicate_finding(
            draft.file_path,
            draft.line_number,
            draft.comment_body,
            finding.file_path,
            finding.line_number,
            finding.body,
        ):
            return draft
    return None
