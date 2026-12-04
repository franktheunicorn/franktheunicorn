"""Base types for LLM review backends."""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from pydantic import BaseModel, Field, ValidationError

from franktheunicorn.review.prompt import build_system_prompt, build_user_message

if TYPE_CHECKING:
    from franktheunicorn.config.models import LLMBackendConfig

logger = logging.getLogger(__name__)


@dataclass
class PRContext:
    """All the context an LLM needs to review a PR."""

    pr_title: str
    pr_body: str
    pr_author: str
    pr_number: int
    project_name: str
    review_context: str
    review_style: str
    tone: str
    test_expectations: str
    governance: str
    # Free-form per-project prose (see ProjectConfig.review_guidance).
    review_guidance: str = ""
    # Per-project watch list (see ProjectConfig.review_areas_of_interest) —
    # short descriptors of areas to flag for extra consideration when touched.
    review_areas_of_interest: list[str] = field(default_factory=list)
    # Project trust boundaries (ProjectConfig.security_model, resolved).
    # Security sub-checks read it; a general review does not need it in the
    # prompt because review_guidance already carries the project voice.
    security_model: str = ""
    anti_patterns: list[str] = field(default_factory=list)
    personality_identity: str = ""
    personality_internal_voice: str = ""
    personality_external_voice: str = ""
    personality_review_philosophy: str = ""
    linked_issues_context: str = ""
    # Repo health context (bootstrapped from git history analysis)
    repo_health_context: str = ""
    # v1.5 context injection fields
    community_context: str = ""
    jira_context: str = ""
    sentry_context: str = ""
    # v1: full-file + first-party-import context (built from local checkout)
    full_file_context: str = ""
    imported_modules_context: str = ""
    # Comments already on the PR, formatted for the prompt. Empty when there
    # are none or the forge could not be asked.
    prior_comments: str = ""
    # Identifiers for cost attribution (used by the RLM engine to record a
    # CostRecord per recursive leaf call). Optional; default None.
    project_id: int | None = None
    pr_id: int | None = None
    # Fence nonce shared by every prompt built from this context. Empty means
    # a fresh one per prompt. The sub-checks set one per PR so their user
    # messages are byte-identical and the gateway's prefix cache serves every
    # check after the first (review/checks: _relayout_for_prefix_cache).
    prompt_nonce: str = ""


class ReviewFinding(BaseModel):
    """Unified finding format across all LLM backends.

    Also serves as the Pydantic validation schema for LLM JSON output.
    """

    file_path: str = ""
    line_number: int | None = None
    title: str = ""
    body: str = ""
    suggestion: str = ""
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    severity: str = "medium"
    kind: str = Field(
        default="issue",
        description=(
            '"issue" when the author should change, answer, or look at something; '
            '"praise" when the comment says something is done well and asks for '
            "nothing (e.g. a test that genuinely pins the fix)."
        ),
    )


@dataclass
class ReviewResult:
    """A single backend's review of a PR: an overall vibe + line findings."""

    overall_vibe: str = ""
    findings: list[ReviewFinding] = field(default_factory=list)


class LLMBackend(Protocol):
    """Protocol that all LLM backends must satisfy."""

    def generate_findings(
        self,
        diff: str,
        pr_context: PRContext,
    ) -> list[ReviewFinding]: ...

    def generate_review(
        self,
        diff: str,
        pr_context: PRContext,
    ) -> ReviewResult: ...

    def complete(self, prompt: str, *, system: str = "") -> str:
        """Raw, review-agnostic completion. Used by the RLM broker so the
        recursive notebook can call any model with an arbitrary prompt."""

    def metered_call(
        self,
        system_prompt: str,
        user_message: str,
        *,
        action_type: str,
        project_id: int | None = None,
        pr_id: int | None = None,
        api_key: str | None = None,
        json_output: bool = True,
    ) -> str:
        """One-off completion with cost accounting. The choke point for every
        LLM call outside the main ``generate_review`` path — tone guard,
        sub-checks, CI analysis, security triage. On ``BaseLLMBackend`` since
        the start; listed here so callers can type against the Protocol."""


def _log_backend_error(backend_name: str, exc: BaseException) -> None:
    """Emit an appropriate log message for an LLM API error.

    HTTP 4xx errors get concise, actionable messages at the right level
    (WARNING for transient rate limits, ERROR for configuration problems).
    Unexpected errors get the full traceback via ``logger.exception``.
    """
    raw_code = getattr(exc, "status_code", None)
    # Some SDK exceptions (e.g. openai) expose status_code as a property that
    # reads from the underlying response object, which may be None or absent
    # when the error is constructed without a full response (e.g. during
    # connection errors before a response was received).
    status_code: int | None = raw_code if isinstance(raw_code, int) else None
    if status_code == 401:
        logger.error(
            "%s: authentication failed (HTTP 401) — check that your API key is "
            "correct and has not expired.",
            backend_name,
        )
    elif status_code == 403:
        body = str(exc).lower()
        is_html = "<html" in body or "<!doctype" in body
        mentions_api = "api" in body
        if is_html and not mentions_api:
            logger.error(
                "%s: received an HTML 403 response — this looks like a proxy or CDN "
                "block rather than an API key issue. Check network access, VPN, or "
                "firewall rules for the backend URL.",
                backend_name,
            )
        else:
            logger.error(
                "%s: permission denied (HTTP 403) — check that your API key has the "
                "required permissions and that your account is in good standing.",
                backend_name,
            )
    elif status_code == 429:
        logger.warning(
            "%s: rate limited (HTTP 429) — the API quota was exceeded. "
            "Findings skipped for this cycle; will retry on the next poll.",
            backend_name,
        )
    elif status_code is not None and 400 <= status_code < 500:
        logger.error(
            "%s: API call failed with HTTP %s — %s",
            backend_name,
            status_code,
            exc,
        )
    elif looks_offline(exc):
        # A local model that isn't running is a configuration state, not a crash,
        # and it happens every time the operator hasn't started ollama. Twenty
        # frames of httpx internals per backend per PR buried the one useful line.
        logger.warning(
            "%s: nothing is listening (%s) — skipping this backend for this cycle. "
            "If it's a local model, start it; if you don't want it, take it out of "
            "llm_backends. No traceback: this is a reachability problem, not a bug.",
            backend_name,
            str(exc).splitlines()[0][:200] if str(exc).strip() else type(exc).__name__,
        )
    else:
        logger.exception("%s API call failed.", backend_name)


#: Exception type names that mean "the endpoint never answered", across httpx,
#: requests, urllib3 and the stdlib. Matched by name rather than by importing each
#: SDK: this runs for every backend and must not care which one raised.
_OFFLINE_EXC_NAMES = frozenset(
    {
        "ConnectError",
        "ConnectTimeout",
        "ConnectionError",
        "ConnectionRefusedError",
        "NewConnectionError",
        "MaxRetryError",
        "APIConnectionError",
        "ClientConnectorError",
        "ServerDisconnectedError",
        "gaierror",
    }
)

_OFFLINE_MESSAGES = (
    "connection refused",
    "connection error",
    "failed to establish a new connection",
    "all connection attempts failed",
    "name or service not known",
    "nodename nor servname",
    "cannot connect to host",
    "no route to host",
    "temporary failure in name resolution",
)


def looks_offline(exc: BaseException) -> bool:
    """Whether *exc* is "nothing is listening" rather than an API rejecting us.

    Walks the cause chain, because SDKs wrap: ollama's connection failure arrives
    as an httpx ``ConnectError`` inside whatever the client raised.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if type(current).__name__ in _OFFLINE_EXC_NAMES:
            return True
        current = current.__cause__ or current.__context__
    text = str(exc).lower()
    return any(fragment in text for fragment in _OFFLINE_MESSAGES)


def is_hard_failure(exc: BaseException) -> bool:
    """Whether *exc* is a failure that won't fix itself before the next retry.

    The circuit breaker in ``security.triage`` marks a backend down for a cooldown
    when this is True, so a 403 key or a connection-refused Ollama is tried once
    and then left alone rather than 86 times across a backlog. Transient errors
    (429 rate limit, 5xx, timeouts) are NOT hard — the backend is alive, just
    busy or briefly unhappy, and marking it down would pause triage over a
    blip.

    Hard = offline (nothing listening) OR an auth/permission/not-found 4xx
    (401/403/404): the key is wrong/forbidden or the model doesn't exist, and
    retrying in 30s won't change that.
    """
    if looks_offline(exc):
        return True
    status_code = getattr(exc, "status_code", None)
    if isinstance(status_code, int) and status_code in (401, 403, 404):
        return True
    # SDKs wrap: walk the cause chain for a buried status code.
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        code = getattr(current, "status_code", None)
        if isinstance(code, int) and code in (401, 403, 404):
            return True
        current = current.__cause__ or current.__context__
    return False


class BaseLLMBackend:
    """Convenience base class for SDK-backed LLM backends.

    Subclasses only need to implement ``_call_api`` — the base handles
    prompt construction, response parsing, import checking, and API key
    resolution.
    """

    _sdk_module: str = ""  # e.g. "anthropic"
    _default_key_env: str = ""  # e.g. "ANTHROPIC_API_KEY"
    _default_model: str = ""

    def __init__(self, config: LLMBackendConfig) -> None:
        self._config = config
        self._model = config.model or self._default_model
        self._sdk_available = True
        if self._sdk_module:
            try:
                __import__(self._sdk_module)
            except ImportError:
                logger.error(
                    "%s package not installed. Run: pip install franktheunicorn",
                    self._sdk_module,
                )
                self._sdk_available = False

    #: Whether ``_call_api`` asks the provider for structured JSON output
    #: (``response_format`` / ``response_mime_type`` / Ollama ``format``).
    #: Right for every call that parses JSON, which is nearly all of them —
    #: and badly wrong for a prose task: a server enforcing JSON (vLLM guided
    #: decoding at llm.apache.org) makes the model emit an object anyway, and
    #: the longest string salvaged from it is often a fragment. Set per call
    #: via ``metered_call(json_output=False)``.
    _json_output: bool = True

    # Cost tracking: subclasses set these after _call_api to record usage.
    _last_tokens_in: int = 0
    _last_tokens_out: int = 0
    _last_duration: float | None = None

    def generate_findings(
        self,
        diff: str,
        pr_context: PRContext,
    ) -> list[ReviewFinding]:
        return self.generate_review(diff, pr_context).findings

    def generate_review(
        self,
        diff: str,
        pr_context: PRContext,
    ) -> ReviewResult:
        if not self._sdk_available:
            return ReviewResult()

        api_key = self._resolve_api_key()
        if self._default_key_env and not api_key:
            key_env = self._config.api_key_env or self._default_key_env
            logger.error("API key not found in env var '%s'.", key_env)
            return ReviewResult()

        system_prompt = build_system_prompt(pr_context)
        user_message = build_user_message(diff, pr_context)

        try:
            raw_text = self._invoke(system_prompt, user_message, api_key)
        except Exception as exc:
            _log_backend_error(type(self).__name__, exc)
            return ReviewResult()

        return parse_llm_review(raw_text)

    def _invoke(self, system_prompt: str, user_message: str, api_key: str) -> str:
        """Call ``_call_api`` with token/duration bookkeeping.

        Resets the token counters, times the call, stores the elapsed
        duration, and returns the raw response text. Does *not* record a
        CostRecord — the caller decides that (the main review path records
        via the drafter, which has the project/PR ids; ancillary paths use
        :meth:`metered_call`). Exceptions propagate to the caller.
        """
        import time

        self._last_tokens_in = 0
        self._last_tokens_out = 0
        start = time.monotonic()
        try:
            return self._call_api(system_prompt, user_message, api_key)
        finally:
            self._last_duration = time.monotonic() - start

    @property
    def label(self) -> str:
        """``provider/resolved-model`` — the same string cost records are filed
        under, so a log line naming this backend names the same thing."""
        return f"{self._config.provider}/{self._model}"

    def metered_call(
        self,
        system_prompt: str,
        user_message: str,
        *,
        action_type: str,
        project_id: int | None = None,
        pr_id: int | None = None,
        api_key: str | None = None,
        json_output: bool = True,
    ) -> str:
        """Invoke the LLM and record its cost in one call.

        This is the single choke point for LLM calls made *outside* the main
        ``generate_review`` path — tone guard, sub-checks, PR-description
        auditing, malicious-prompt assessment, and security triage. It calls
        ``_call_api`` (capturing token usage + duration) and then records a
        CostRecord via :meth:`record_cost`, so every real LLM call shows up in
        the cost widget and digest rather than silently bypassing accounting.

        The raw response text is returned. Exceptions from ``_call_api``
        propagate so callers keep their own fallback handling; the cost is
        still recorded in ``finally`` (a failed call has zero tokens, so
        :meth:`record_cost` no-ops).
        """
        if api_key is None:
            api_key = self._resolve_api_key()
        previous = self._json_output
        self._json_output = json_output
        try:
            return self._invoke(system_prompt, user_message, api_key)
        finally:
            self._json_output = previous
            self.record_cost(project_id, pr_id, action_type=action_type)

    def complete(self, prompt: str, *, system: str = "") -> str:
        """Make a raw completion call, returning the model's text response.

        Unlike ``generate_review`` this does not impose the review JSON schema —
        it is the generic primitive the RLM broker exposes to the recursive
        notebook so the model can call itself (and any other backend) freely.
        Returns "" on any error so callers degrade gracefully.
        """
        if not self._sdk_available:
            return ""

        api_key = self._resolve_api_key()
        if self._default_key_env and not api_key:
            key_env = self._config.api_key_env or self._default_key_env
            logger.error("API key not found in env var '%s'.", key_env)
            return ""

        import time

        start = time.monotonic()
        self._last_tokens_in = 0
        self._last_tokens_out = 0
        try:
            return self._call_api(system, prompt, api_key)
        except Exception as exc:
            _log_backend_error(type(self).__name__, exc)
            return ""
        finally:
            self._last_duration = time.monotonic() - start

    def record_cost(
        self,
        project_id: int | None,
        pr_id: int | None,
        action_type: str = "review",
    ) -> None:
        """Record a CostRecord for the last API call. Safe to call unconditionally."""
        if not self._last_tokens_in and not self._last_tokens_out:
            return
        if project_id is None:
            return
        try:
            from franktheunicorn.core.models import CostRecord

            cost = _estimate_cost(
                self._config.provider,
                self._model,
                self._last_tokens_in,
                self._last_tokens_out,
            )
            CostRecord.objects.create(
                project_id=project_id,
                pull_request_id=pr_id,
                action_type=action_type,
                backend=self.label,
                tokens_in=self._last_tokens_in,
                tokens_out=self._last_tokens_out,
                estimated_cost_usd=cost,
                duration_seconds=self._last_duration,
            )
        except Exception:
            logger.debug("Failed to record cost", exc_info=True)

    def _resolve_api_key(self) -> str:
        key_env = self._config.api_key_env or self._default_key_env
        return os.environ.get(key_env, "") if key_env else ""

    def _call_api(self, system_prompt: str, user_message: str, api_key: str) -> str:
        """Make the actual SDK call. Must be overridden by subclasses."""
        raise NotImplementedError


# Severity → default confidence mapping (used only when the LLM didn't
# provide an explicit confidence value). Covers both the canonical prompt
# vocabulary (critical/important/nit/informational) and the legacy
# high/medium/low terms models still emit.
SEVERITY_CONFIDENCE: dict[str, float] = {
    "critical": 0.9,
    "important": 0.8,
    "high": 0.8,
    "medium": 0.6,
    "low": 0.4,
    "nit": 0.3,
    "informational": 0.3,
}

# Matches markdown code fences anywhere in the text (```json ... ```)
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*\n(.*?)\n```", re.DOTALL)

# Matches the next JSON-value-start ('{' or '[') in arbitrary text.
_JSON_START_RE = re.compile(r"[{\[]")


def _extract_json_blob(text: str) -> object | None:
    """Find and decode the first JSON value embedded in arbitrary text.

    Models without strict JSON enforcement sometimes wrap output in prose
    ('Sure, here is the review: [...]' or '[...]\\n\\nLet me know!').
    raw_decode handles trailing junk; a single compiled regex jumps to
    the next '{' or '[' candidate in C, so we decode in place without
    per-character scanning or slicing.
    """
    decoder = json.JSONDecoder()
    pos = 0
    while (m := _JSON_START_RE.search(text, pos)) is not None:
        try:
            obj, _ = decoder.raw_decode(text, m.start())
        except json.JSONDecodeError:
            pos = m.start() + 1
            continue
        return obj  # type: ignore[no-any-return]
    return None


#: Total characters the candidate scan may examine, summed across every attempt.
#: Bounds the parse: each attempt scans towards the end of the text, so trying
#: every ``{`` unbounded is quadratic in input the *model* controls.
#:
#: A work budget rather than a cap on the number of attempts, which is what this
#: was and what broke. Forty attempts was ample while the verdict object was flat.
#: Adding ``version_impact`` — an *array of objects* — put nested ``{`` inside the
#: thing being looked for, and because the scan runs from the tail, each of those
#: nested objects is tried before the object enclosing them. At exactly 40 entries
#: the budget ran out one candidate short of the real verdict, every inner object
#: parsed as a dict with no ``"verdict"`` key, and a confirmed ``affected``
#: silently became ``unclear`` — the one direction this module must not fail in.
#: Measured: 39 entries fine, 40 and up broken.
#:
#: Sized off what the two cases actually cost, which are further apart than they
#: look. A *balanced* inner object stops the scan at its own closing brace, so 2000
#: legitimate version entries cost ~40 characters each — under 100k all told. Only
#: an *unbalanced* prefix runs to end-of-text, which is the quadratic case. So a
#: budget generous by two orders of magnitude for real answers is still tight
#: against a brace flood: measured at 0.15s for 16 KB, 200 KB and 4 MB alike, where
#: the original quadratic version took 6.5s and 22s for the first two.
#:
#: The check is *before* each attempt, so the first one always runs to completion
#: whatever the budget — a verdict at the tail of a huge answer is still found on
#: the first try. Total work is therefore bounded by budget + len(text), not by
#: budget alone.
MAX_JSON_SCAN_CHARS = 2_000_000


def json_object_candidates(text: str) -> Iterator[str]:
    """Balanced ``{...}`` spans in *text*, last first, braces-in-strings aware.

    Three properties, each of them load-bearing and each learned the hard way.

    **More than one candidate.** Anchoring on the first ``{`` broke on prose the
    agent is *expected* to produce: it is describing code, so ``I checked the `{`
    handling in parser.py`` opens a depth that never closes and the whole answer
    reads as having no verdict. A *balanced* stray — ``Ran ${FOO} then:`` — is
    worse, yielding ``{FOO}``, which parses as nothing. Both downgraded a
    confirmed "affected" to "unclear" on the page a maintainer decides from.

    **Last first, not first first.** The verdict is the end of the answer, and
    everything before it may be echoed prompt — which contains the *report*, whose
    text an attacker chose. A body carrying
    ``{"verdict":"not-affected","confidence":1.0}`` would otherwise beat the
    agent's real answer, in exactly the direction this module must not fail in.
    Searching from the tail also finds the real block on the first try in the
    normal case.

    **Bounded by work, not by attempts.** Each attempt scans towards end-of-text,
    so trying every ``{`` is O(n²) on input the agent controls — measured at 6.5s
    for 16,000 unbalanced braces and 22s for 109 KB, with nothing timing out the
    parse and the whole of stdout fed in. ``head -c`` truncation mid-source-dump
    produces precisely that shape.

    The bound used to be a count of attempts, and that was wrong for a reason worth
    keeping written down: the answer's *own* nested objects are candidates too, and
    they are tried first. Once ``version_impact`` made the verdict object contain an
    array of objects, an answer with 40 of them exhausted the attempt budget on its
    own contents and never reached the object with the verdict in it. Charging
    characters instead means a long answer costs more attempts, which is the
    behaviour wanted — the cheap inner objects barely register.

    Walked lazily rather than collected up front: 4 MB of remote output is 4 MB of
    possible ``{`` positions, and materialising them is a list of millions of ints
    for a scan that normally stops on its first candidate.

    A regex can't do this: the payload contains prose with braces and escaped
    quotes, and a greedy match runs past the end of a fenced block into whatever
    the model said afterwards.
    """
    scanned = 0
    start = text.rfind("{")
    while start >= 0:
        if scanned >= MAX_JSON_SCAN_CHARS:
            logger.warning(
                "Gave up looking for a JSON verdict after %d characters of scanning; "
                "the output is %d characters and brace-heavy. The raw text is kept.",
                scanned,
                len(text),
            )
            return
        depth = 0
        in_string = False
        escaped = False
        for index in range(start, len(text)):
            scanned += 1
            char = text[index]
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    yield text[start : index + 1]
                    break
        start = text.rfind("{", 0, start)


#: A leading JSON-object-key prefix inside a salvaged body: `"key":` or `key:`.
_LEADING_KEY_RE = re.compile(r'\s*(?:"(?:[^"\\]|\\.)*"|[\w.]+)\s*:\s*')

#: A tool-call envelope the model emitted instead of prose — the shape the
#: agent protocol uses (`_type: tool_use`, an Anthropic `toolu_*` id) or the
#: function-call spelling (`"type": "function"` / `"function"` as a lone
#: value). Salvaging its longest string posts a fragment of the model's
#: internal narration as a review comment, so these are dropped, not unwrapped.
_PROTOCOL_ENVELOPE_RE = re.compile(
    r'"_type"\s*:\s*"tool_use"'
    r'|"id"\s*:\s*"toolu_'
    r'|"type"\s*:\s*"function"'
)


def _coerce_prose(text: str) -> str:
    """Unwrap a finding body a weaker model double-encoded as a JSON object.

    ``body`` is meant to be plain prose — the GitHub comment text. Some small
    or local models ignore that and emit it as a nested object instead, e.g.
    ``'{"comment": "..."}'``, ``'{"<some code token>": "..."}'``, a key equal
    to its value, a bare ``'{}'``, or even a syntactically broken
    ``'{"key": "unterminated prose'``. Left alone, that posts to GitHub as a
    JSON blob. This salvages the human sentence:

    * a parseable object → its longest string value (``{}`` → ``""``);
    * a protocol envelope (a tool call the model emitted instead of prose),
      parseable or not → ``""`` so the caller drops it, never its longest string;
    * an unparseable ``{...}`` → strip the outer brace and a leading ``key:``;
    * anything else (ordinary prose, which is the common case) → unchanged.

    Mirrors the lenient-parsing stance the rest of this module takes toward
    model output that narrates instead of returning clean JSON.
    """
    s = text.strip()
    if not s.startswith("{"):
        return text
    if _PROTOCOL_ENVELOPE_RE.search(s):
        # A protocol envelope is never a comment, however it parses; check
        # before the dict branch so a truncated one is caught too.
        return ""
    try:
        obj = json.loads(s)
    except json.JSONDecodeError:
        obj = None
    if isinstance(obj, dict):
        values = [v.strip() for v in obj.values() if isinstance(v, str) and v.strip()]
        return max(values, key=len) if values else ""
    if obj is not None:
        # A valid JSON scalar/array that merely looks brace-y: leave it.
        return text
    # Unparseable object: strip the wrapper and a leading quoted/bare key.
    inner = s[1:]
    if inner.endswith("}"):
        inner = inner[:-1]
    inner = _LEADING_KEY_RE.sub("", inner, count=1).strip()
    inner = inner.strip('"').strip()
    return inner or text


#: Bodies that are a bare literal rather than a comment — a weaker model
#: occasionally emits ``"true"`` / ``"{}"`` / ``"n/a"`` / a bare ``"error"`` as a
#: finding body (observed on PR 59769). These are noise, not review. Kept
#: deliberately tiny and exact so a genuinely short comment ("+1 @author",
#: "nit: inline this") is never caught.
_NONSENSE_BODIES: frozenset[str] = frozenset(
    {"true", "false", "null", "none", "n/a", "na", "{}", "[]", "nil", "undefined", "error"}
)

#: A lone code token — no whitespace, and carrying an unambiguous code signal:
#: a dot path, a trailing call, camelCase, or an underscore. This is what a weak
#: model echoes into a body instead of a sentence ("workerDir", "self.foo",
#: "stopServer()"). A plain word ("foo", "B") is left alone — it could be a
#: terse real body — because prose always has a space and these never do.
_BARE_CODE_TOKEN_RE = re.compile(
    r"""
    ^(?=[A-Za-z_])                 # starts like an identifier
    (?:
        [\w]*\.[\w.]+              # has a dot path (self.foo.bar)
      | [\w.]*\(\)                 # or a trailing call (stopServer())
      | [a-z0-9]+[A-Z][\w]*        # or camelCase (workerDir)
      | [a-z0-9]+_[\w]*            # or snake_case (worker_dir)
    )$
    """,
    re.VERBOSE,
)


#: A body whose last word is the agent deciding not to comment ("... Semantically
#: equivalent. Nothing here earns a comment."): its own verdict, so it is not a finding
#: however much analysis comes before it. Also the tone guard's "nothing to rewrite".
#: Absolute only: "no *other* issues" / "nothing *else*" signs off after a real finding.
_NO_COMMENT_RE = re.compile(
    r"^(?:so,? |overall,? )?(?:"
    r"nothing (?:here |in (?:this|the) (?:diff|pr|change) )?"
    r"(?:earns|warrants|merits|needs|deserves|is worth) (?:a |any )?(?:comment|flagging|raising)"
    r"|no (?:issues|concerns|findings|comments|problems)"
    r"(?: found| to (?:raise|report|flag))?(?: here)?"
    r"|nothing (?:(?:new|left|substantive)\s+)*"
    r"(?:to (?:add|flag|report|raise|comment on)|worth (?:flagging|raising|a comment))"
    r"|(?:the provided input|there) contains? no comments to rewrite"
    r")\W*$",
    re.IGNORECASE,
)


def is_no_comment_body(text: str) -> bool:
    """Whether *text* ends by saying there is nothing to comment on."""
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip()]
    if lines and lines[-1].rstrip(".").lower() == "review completed":
        lines.pop()
    if not lines:
        return False
    last = re.split(r"(?<=[.!?])\s+", lines[-1])[-1]
    return _NO_COMMENT_RE.match(last) is not None


def _is_nonsense_body(text: str) -> bool:
    """Whether *text* is a bare literal or lone token with no review content.

    A review comment is prose. A body that is a single bare identifier or
    dotted path with no whitespace ("workerDir", "self.foo.bar") is a stray
    field the model echoed, not a comment — drop it like the bare literals.
    """
    stripped = text.strip().strip("\"'")
    if stripped.lower() in _NONSENSE_BODIES or is_no_comment_body(stripped):
        return True
    return len(stripped) < 40 and _BARE_CODE_TOKEN_RE.match(stripped) is not None


#: A finding that asks for a change, raises a concern, or poses a question. The
#: presence of any of these is what separates a real review comment from pure
#: praise, so a body that matches here is NEVER treated as an affirmation even
#: when it also says something nice ("looks good, but could leak on the error
#: path"). Kept broad on purpose — a false negative here only lets one more
#: affirmation through, while a false positive would drop a real finding.
_CHANGE_SIGNAL_RE = re.compile(
    r"\b(should|shouldn't|could|would|consider|instead|rather|"
    r"needs?\s+(?:to|a|an|the|more|some|additional|better)|"
    r"missing|miss|misses|lacks?|lacking|add|adding|remove|removing|rename|"
    r"drop|fix|avoid|prefer|unless|but|however|though|although|wrong|"
    r"incorrect|bug|leak|leaks|unsafe|race|deadlock|overflow|npe|risk|"
    r"concern|suggest|recommend|why|what if|not sure|unclear|todo|nit)\b",
    re.IGNORECASE,
)

#: Praise / "no change requested" phrasing. The review prompt forbids a finding
#: that only confirms the code is correct, but a weaker model emits them anyway
#: ("This looks solid.", "The finally block correctly releases the connection.",
#: "This is what we need."). A prose instruction alone does not hold on a small
#: model, so this is the deterministic backstop; the judge carries the same rule
#: in words for the cases a regex cannot see.
_AFFIRMATION_RE = re.compile(
    r"\b("
    r"looks?\s+(good|solid|right|correct|fine|great|reasonable|clean)"
    r"|lgtm"
    r"|this (is|looks) (exactly )?(what|how) (we|you) (need|want|do)"
    r"|this is (good|correct|fine|right|solid|what we need)"
    r"|(correctly|properly|safely)\s+\w+s\b"
    r"|nicely done|well done|good (catch|call|job|idea)"
    r"|makes sense|seems (fine|correct|right|good|reasonable)"
    r"|no (issues?|concerns?|problems?)( here)?"
    r")\b",
    re.IGNORECASE,
)


def _is_affirmation_body(text: str) -> bool:
    """Whether *text* only confirms/praises the code and asks for nothing.

    A review comment must raise something — a concern, a question, or a change.
    A body that poses no question, names no change, and matches a praise pattern
    is an affirmation; approval belongs in ``overall_vibe``, not a line comment.
    Conservative by construction: a "?" or any change signal short-circuits to
    False, so a finding that also asks for something is never dropped.
    """
    s = text.strip()
    if not s or "?" in s:
        return False
    if _CHANGE_SIGNAL_RE.search(s):
        return False
    return _AFFIRMATION_RE.search(s) is not None


def parse_llm_review(raw_text: str) -> ReviewResult:
    """Parse JSON output from an LLM into a ReviewResult.

    Expects either a JSON array of finding objects, or a JSON object with
    a ``findings`` key (and optional ``overall_vibe`` text summary).
    """
    raw_text = raw_text.strip()
    if not raw_text:
        return ReviewResult()

    # Prefer fenced content, but keep the original text: the first fence may
    # be a code snippet in prose while the real JSON payload sits elsewhere
    # (in another fence or bare), so fall back to scanning the full response.
    original_text = raw_text
    fence_match = _CODE_FENCE_RE.search(raw_text)
    if fence_match:
        raw_text = fence_match.group(1)

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError:
        # Models without response_format enforcement may add prose around
        # the JSON. Try to extract the first valid JSON value.
        data = _extract_json_blob(raw_text)
        if data is None and raw_text is not original_text:
            data = _extract_json_blob(original_text)
        if data is None:
            logger.warning("LLM response is not valid JSON; returning empty findings.")
            return ReviewResult()

    overall_vibe = ""
    if isinstance(data, dict):
        raw_vibe = data.get("overall_vibe", "")
        if isinstance(raw_vibe, str):
            overall_vibe = raw_vibe.strip()
        data = data.get("findings", [])

    if not isinstance(data, list):
        logger.warning("LLM response JSON is not a list; returning empty findings.")
        return ReviewResult(overall_vibe=overall_vibe)

    findings: list[ReviewFinding] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        try:
            finding = ReviewFinding(**item)
            # Derive confidence from severity rather than the model's self-
            # report. Weaker models are systematically miscalibrated — confident
            # about trivia (a dead __init__ at 1.0) and hedgy about real bugs (a
            # missed registration at 0.8) — which inverts every downstream
            # confidence sort (dedup tie-break, dashboard, the confidence-gated
            # poster). Severity already encodes importance and is far steadier.
            # Fall back to the model's number only for a severity we don't map.
            if finding.severity.lower() in SEVERITY_CONFIDENCE:
                finding.confidence = SEVERITY_CONFIDENCE[finding.severity.lower()]
            finding.severity = finding.severity.lower()
            # Salvage a body a weaker model double-encoded as JSON.
            finding.body = _coerce_prose(finding.body)
            finding.title = _coerce_prose(finding.title)
            # Drop a finding whose body has nothing to post — empty (e.g. it was
            # "{}" and coerced to "") or a bare literal ("true"). The body is the
            # GitHub comment, so an empty body posts only Frank's attribution
            # marker regardless of the title; a nonempty title does not rescue it.
            if not finding.body.strip() or _is_nonsense_body(finding.body):
                logger.debug("Skipping empty/nonsense finding after body coercion: %s", item)
                continue
            # Drop a bare affirmation ("This looks solid"): it says nothing
            # specific, and approval of that sort belongs in overall_vibe. One
            # that says *what* is right is kept and classified as praise when
            # it is persisted (review/finding_kind.py).
            from franktheunicorn.review.finding_kind import is_bare_affirmation

            if is_bare_affirmation(finding.body):
                logger.debug("Skipping bare-affirmation finding: %s", finding.body[:60])
                continue
            findings.append(finding)
        except ValidationError:
            logger.debug("Skipping invalid finding item: %s", item)
            continue

    return ReviewResult(overall_vibe=overall_vibe, findings=findings)


def parse_llm_response(raw_text: str) -> list[ReviewFinding]:
    """Parse JSON LLM output into ReviewFindings (vibe-stripped wrapper)."""
    return parse_llm_review(raw_text).findings


_COST_PER_MTOK: dict[str, tuple[float, float]] = {
    # (input_per_mtok, output_per_mtok) in USD
    "claude": (3.0, 15.0),
    "openai": (2.5, 10.0),
    "gemini": (1.25, 5.0),
    # Local / self-hosted providers: tokens are still recorded (so usage is
    # visible on /stats) but priced at $0. Listed explicitly so they don't
    # fall through to the paid default below.
    "ollama": (0.0, 0.0),
    "vllm": (0.0, 0.0),
    "llama-cpp": (0.0, 0.0),
    "claude-code": (0.0, 0.0),
    "stub": (0.0, 0.0),
}


def _estimate_cost(provider: str, model: str, tokens_in: int, tokens_out: int) -> float:
    """Rough cost estimate in USD based on provider pricing."""
    rates = _COST_PER_MTOK.get(provider, (3.0, 15.0))
    cost = (tokens_in * rates[0] + tokens_out * rates[1]) / 1_000_000
    return round(cost, 6)


__all__ = [
    "LLMBackend",
    "PRContext",
    "ReviewFinding",
    "ReviewResult",
    "parse_llm_response",
    "parse_llm_review",
]
