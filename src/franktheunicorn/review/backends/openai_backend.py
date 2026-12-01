"""OpenAI backend for review generation."""

from __future__ import annotations

import logging
import re
import threading
import time
import uuid
from typing import TYPE_CHECKING, Any, cast

from franktheunicorn.review.backends.base import BaseLLMBackend

if TYPE_CHECKING:
    from collections.abc import Callable

    from openai.types.chat import ChatCompletion

    from franktheunicorn.config.models import LLMBackendConfig

logger = logging.getLogger(__name__)

# Reinforces the JSON-only contract when response_format enforcement isn't
# available — small/older models tend to add prose preamble otherwise.
_JSON_ONLY_REMINDER = (
    "\n\nIMPORTANT: Respond with ONLY the JSON object described above. "
    "No prose, no explanation, no markdown fences — just the raw JSON."
)


_gateway_slots: dict[tuple[str, str], threading.BoundedSemaphore] = {}
_gateway_slots_lock = threading.Lock()


def gateway_slots(config: LLMBackendConfig) -> threading.BoundedSemaphore | None:
    """The process-wide in-flight limit for *config*'s gateway, or None if unlimited.

    Keyed on (base_url, api_key_env): the limit is the gateway's, per key, so every
    model and tier behind it draws on the same slots. The first size seen wins —
    the tiers inherit the field, so they agree unless one overrides it.
    """
    limit = config.max_parallel_requests
    if limit <= 0:
        return None
    key = (config.base_url or "", config.api_key_env or "")
    with _gateway_slots_lock:
        slots = _gateway_slots.get(key)
        if slots is None:
            slots = _gateway_slots[key] = threading.BoundedSemaphore(limit)
        return slots


#: Characters per token used to estimate a request before it is sent. Measured
#: on Spark diffs against gemma4-26b: 118K chars was 40K prompt tokens (~2.95),
#: so this errs a little high. The estimate is settled to the gateway's own
#: count when the response arrives.
_CHARS_PER_TOKEN = 2.8
#: Output allowance reserved up front; settled to the real count afterwards.
_OUTPUT_RESERVE = 512
_WINDOW_SECONDS = 60.0


class TokenWindow:
    """A rolling one-minute token budget shared by every caller of one gateway key.

    ``reserve`` blocks until the estimate fits under the limit, records it and
    returns a handle; ``settle`` replaces the estimate with what the gateway
    reported. A single request larger than the whole limit is let through
    when the window is empty — it would never fit otherwise.
    """

    def __init__(self, limit: int, clock: Callable[[], float] = time.monotonic) -> None:
        self.limit = limit
        self._clock = clock
        self._entries: dict[int, tuple[float, int]] = {}
        self._next = 0
        self._cond = threading.Condition()

    def _used(self, now: float) -> int:
        for k in [k for k, (t, _n) in self._entries.items() if now - t >= _WINDOW_SECONDS]:
            del self._entries[k]
        return sum(n for _t, n in self._entries.values())

    def wait_seconds(self, tokens: int) -> float:
        """How long a reservation of *tokens* would wait now (0 if it fits)."""
        with self._cond:
            now = self._clock()
            used = self._used(now)
            if used + tokens <= self.limit or not self._entries:
                return 0.0
            # The earliest moment enough of the window has aged out.
            need = used + tokens - self.limit
            freed = 0
            for t, n in sorted(self._entries.values()):
                freed += n
                if freed >= need:
                    return max(0.0, t + _WINDOW_SECONDS - now)
            return _WINDOW_SECONDS

    def reserve(self, tokens: int, sleep: Callable[[float], None] | None = None) -> int:
        while True:
            with self._cond:
                now = self._clock()
                used = self._used(now)
                if used + tokens <= self.limit or not self._entries:
                    handle = self._next
                    self._next += 1
                    self._entries[handle] = (now, tokens)
                    return handle
            delay = min(self.wait_seconds(tokens), 5.0) or 0.05
            (sleep or time.sleep)(delay)

    def observe_remaining(self, remaining: int) -> None:
        """Account for usage this process did not make, from the gateway's count.

        The gateway reports what is left of the key's minute; whatever it has
        counted beyond our own window (another process on the key, or our own
        calls from before a restart) is booked as one entry now, so the next
        reservations wait for it instead of drawing a 60-second 429.
        """
        with self._cond:
            now = self._clock()
            used = self._used(now)
            external = (self.limit - remaining) - used
            if external > 0:
                handle = self._next
                self._next += 1
                self._entries[handle] = (now, external)

    def settle(self, handle: int, tokens: int) -> None:
        with self._cond:
            entry = self._entries.get(handle)
            if entry is not None:
                self._entries[handle] = (entry[0], tokens)


_token_windows: dict[tuple[str, str], TokenWindow] = {}


def token_window(config: LLMBackendConfig) -> TokenWindow | None:
    """The process-wide token budget for *config*'s gateway key, or None if unlimited."""
    limit = config.max_tokens_per_minute
    if limit <= 0:
        return None
    key = (config.base_url or "", config.api_key_env or "")
    with _gateway_slots_lock:
        window = _token_windows.get(key)
        if window is None:
            window = _token_windows[key] = TokenWindow(limit)
        return window


#: LiteLLM's per-key remaining-tokens header (llm.apache.org).
_REMAINING_TOKENS_HEADER = "x-ratelimit-api_key-remaining-tokens"


def _int_header(headers: object, name: str) -> int | None:
    get = getattr(headers, "get", None)
    if get is None:
        return None
    value = get(name)
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


#: Headers that carry one logical call's id. The SDK resends the same request
#: options on its own retries (429, 5xx, timeouts), so a header set here is the
#: same on every attempt: ``Idempotency-Key`` is the OpenAI-API convention for
#: "this is a retry, not a new request"; llm.apache.org's LiteLLM takes
#: ``x-litellm-call-id`` as the call's id and echoes it back (checked
#: 2026-11-30, a reused id included); vLLM reads ``X-Request-Id``. One id per
#: call means the gateway's logs show a retried call once, with its attempts.
_CALL_ID_HEADERS = ("Idempotency-Key", "x-litellm-call-id", "X-Request-Id")


def call_id_headers(call_id: str) -> dict[str, str]:
    return dict.fromkeys(_CALL_ID_HEADERS, call_id)


_CONTEXT_LIMIT_RE = re.compile(r"maximum context length is (\d+) tokens")
_PROMPT_TOKENS_RE = re.compile(r"prompt contains at least (\d+) input tokens")
_OUTPUT_TOKENS_RE = re.compile(r"requested (\d+) output tokens")
#: Tokens left free after a trim, for the estimate being off.
_CONTEXT_MARGIN = 2048
#: Most times one call is cut and resent for the context window.
_MAX_TRIMS = 4
_TRIM_MARKER = "\n[... truncated to fit the model's context window ...]"


#: Context windows learned from servers' refusals, keyed on (base_url, model),
#: so a later oversized prompt is cut before it is sent rather than spending
#: its tokens on a request the server is certain to refuse.
_context_limits: dict[tuple[str, str], int] = {}
_context_limits_lock = threading.Lock()


def trim_to_budget(system_prompt: str, user_message: str, budget_tokens: int) -> str | None:
    """*user_message* cut so the whole prompt is about *budget_tokens*; None if it fits."""
    estimated = int((len(system_prompt) + len(user_message)) / _CHARS_PER_TOKEN)
    if estimated <= budget_tokens:
        return None
    keep = len(user_message) - int((estimated - budget_tokens) * _CHARS_PER_TOKEN)
    if keep <= 0:
        return None
    cut = user_message.rfind("\n", 0, keep)
    return user_message[: cut if cut > 0 else keep] + _TRIM_MARKER


def fit_to_context(system_prompt: str, user_message: str, error: str) -> str | None:
    """*user_message* cut to fit, from a server's context-window refusal; else None.

    vLLM says how far over it is ("maximum context length is 131072 tokens ...
    you requested 4096 output tokens and your prompt contains at least 126977
    input tokens"). The main review has no prompt cap of its own, and a Spark
    PR with a large diff plus file context ran past gemma's 131K window; the
    call failed and the review came back empty.

    "At least" is a floor, not a count: vLLM stops counting at the window (an
    812K-char prompt, ~290K tokens, reported 126977), so the overrun is sized
    from whichever is larger, the reported floor or the prompt's own length.
    """
    limit = _CONTEXT_LIMIT_RE.search(error)
    prompt = _PROMPT_TOKENS_RE.search(error)
    if limit is None or prompt is None:
        return None
    output = _OUTPUT_TOKENS_RE.search(error)
    budget = int(limit.group(1)) - (int(output.group(1)) if output else 0) - _CONTEXT_MARGIN
    total_chars = len(system_prompt) + len(user_message)
    prompt_tokens = max(int(prompt.group(1)), int(total_chars / _CHARS_PER_TOKEN))
    if budget <= 0:
        return None
    chars_per_token = total_chars / prompt_tokens
    keep = len(user_message) - int((prompt_tokens - budget) * chars_per_token)
    if keep <= 0 or keep >= len(user_message):
        return None
    cut = user_message.rfind("\n", 0, keep)
    return user_message[: cut if cut > 0 else keep] + _TRIM_MARKER


def learn_context_limit(config: LLMBackendConfig, error: str) -> None:
    m = _CONTEXT_LIMIT_RE.search(error)
    if m is not None:
        with _context_limits_lock:
            _context_limits[(config.base_url or "", config.model or "")] = int(m.group(1))


def known_context_limit(config: LLMBackendConfig) -> int | None:
    with _context_limits_lock:
        return _context_limits.get((config.base_url or "", config.model or ""))


#: Waits between resends of one call while the gateway answers 5xx or cannot
#: be reached: about 2.75 minutes in all, after the SDK's own quick retries.
_OUTAGE_WAITS: tuple[int, ...] = (15, 30, 60, 60)


def estimate_tokens(system_prompt: str, user_message: str) -> int:
    return int((len(system_prompt) + len(user_message)) / _CHARS_PER_TOKEN) + _OUTPUT_RESERVE


class OpenAIBackend(BaseLLMBackend):
    """Review backend using the OpenAI Python SDK."""

    _sdk_module = "openai"
    _default_key_env = "OPENAI_API_KEY"
    _default_model = "gpt-4o"

    # Modern OpenAI-compatible servers require `max_completion_tokens`; some
    # legacy vLLM builds only accept `max_tokens`. Start modern, fall back
    # on the first BadRequestError, then cache the survivor.
    _token_param: str = "max_completion_tokens"

    # Some OpenAI-compatible servers (older vLLM, llama.cpp, certain proxies)
    # don't accept `response_format={"type": "json_object"}`. Start optimistic,
    # fall back to a plain prompt-only JSON request and cache the result.
    _supports_json_object: bool = True

    def __init__(self, config: LLMBackendConfig) -> None:
        super().__init__(config)
        self._load_fallback_state()

    @staticmethod
    def _sleep(seconds: float) -> None:
        time.sleep(seconds)

    def _load_fallback_state(self) -> None:
        """Load persisted compatibility flags from DB into instance attributes."""
        try:
            from franktheunicorn.core.models import LLMBackendFallback

            row = LLMBackendFallback.objects.filter(
                provider="openai",
                model=self._model,
                base_url=self._config.base_url or "",
            ).first()
            if row is not None:
                self._token_param = row.token_param
                self._supports_json_object = row.supports_json_object
        except Exception:
            logger.debug("Could not load LLM fallback state from DB.", exc_info=True)

    def _persist_fallback_state(self) -> None:
        """Upsert current compatibility flags to DB."""
        try:
            from franktheunicorn.core.models import LLMBackendFallback

            LLMBackendFallback.objects.update_or_create(
                provider="openai",
                model=self._model,
                base_url=self._config.base_url or "",
                defaults={
                    "token_param": self._token_param,
                    "supports_json_object": self._supports_json_object,
                },
            )
        except Exception:
            logger.debug("Could not persist LLM fallback state to DB.", exc_info=True)

    def _call_api(self, system_prompt: str, user_message: str, api_key: str) -> str:
        import openai

        kwargs: dict[str, object] = {"api_key": api_key}
        if self._config.base_url:
            kwargs["base_url"] = self._config.base_url

        client = openai.OpenAI(**kwargs)  # type: ignore[arg-type]
        call_id = str(uuid.uuid4())
        compat_attempt = 0

        def _create() -> ChatCompletion:
            effective_system = (
                system_prompt
                if self._supports_json_object or not self._json_output
                else system_prompt + _JSON_ONLY_REMINDER
            )
            request_kwargs: dict[str, Any] = {
                "model": self._model,
                "temperature": self._config.temperature,
                "messages": [
                    {"role": "system", "content": effective_system},
                    {"role": "user", "content": user_message},
                ],
                self._token_param: self._config.max_tokens,
            }
            if self._config.extra_body:
                # Gateway-specific request fields (e.g. disabling a thinking
                # mode whose reasoning eats the output budget).
                request_kwargs["extra_body"] = dict(self._config.extra_body)
            if self._supports_json_object and self._json_output:
                request_kwargs["response_format"] = {"type": "json_object"}
            # Same id on the SDK's retries of this request. A compatibility
            # retry below sends a different body, so it is a different request
            # and gets its own id (the call's, suffixed) — an idempotency key
            # reused on another body is a conflict, not a retry.
            request_id = call_id if compat_attempt == 0 else f"{call_id}.{compat_attempt}"
            request_kwargs["extra_headers"] = call_id_headers(request_id)
            # The ``**request_kwargs`` (dict[str, Any]) splat defeats overload
            # resolution, so mypy sees the return as Any; the SDK returns
            # ChatCompletion and the caller reads .choices/.usage off it.
            # String forward-ref so ChatCompletion stays a TYPE_CHECKING import
            # (openai is lazy-loaded inside _call_api, not at module import).
            window = token_window(self._config)
            handle = (
                window.reserve(estimate_tokens(effective_system, user_message))
                if window is not None
                else None
            )
            slots = gateway_slots(self._config)

            def send() -> ChatCompletion:
                if window is None:
                    return cast("ChatCompletion", client.chat.completions.create(**request_kwargs))
                # The raw response carries the gateway's rate-limit headers.
                raw = client.chat.completions.with_raw_response.create(**request_kwargs)
                remaining = _int_header(raw.headers, _REMAINING_TOKENS_HEADER)
                if remaining is not None:
                    window.observe_remaining(remaining)
                return cast("ChatCompletion", raw.parse())

            if slots is None:
                result = send()
            else:
                with slots:
                    result = send()
            if window is not None and handle is not None:
                usage = getattr(result, "usage", None)
                total = getattr(usage, "total_tokens", None) if usage is not None else None
                if isinstance(total, int) and total > 0:
                    window.settle(handle, total)
            return result

        # Retry once per known compatibility quirk (token-param name and
        # response_format support). Cap attempts so an unrelated 400 can't loop.
        limit = known_context_limit(self._config)
        if limit is not None:
            shorter = trim_to_budget(
                system_prompt, user_message, limit - self._config.max_tokens - _CONTEXT_MARGIN
            )
            if shorter is not None:
                logger.info(
                    "LLM call %s to %s: prompt over the %d-token window; "
                    "user message cut from %d to %d chars before sending.",
                    call_id,
                    self._model,
                    limit,
                    len(user_message),
                    len(shorter),
                )
                user_message = shorter

        def _create_through_outages() -> ChatCompletion:
            # The SDK's own retries span a few seconds; a gateway restart or a
            # proxy 503 lasts minutes (two, on 2026-12-01, which failed every
            # check of every PR in flight). Same request, same call id.
            for wait in _OUTAGE_WAITS:
                try:
                    return _create()
                except (openai.InternalServerError, openai.APIConnectionError) as exc:
                    logger.info(
                        "LLM call %s to %s: %s; retrying in %ds.",
                        call_id,
                        self._model,
                        type(exc).__name__,
                        wait,
                    )
                    self._sleep(wait)
            return _create()

        last_exc: openai.BadRequestError | None = None
        trims = 0
        for attempt in range(_MAX_TRIMS + 3):
            compat_attempt = attempt
            try:
                response = _create_through_outages()
                break
            except openai.APIError as exc:
                if not isinstance(exc, openai.BadRequestError):
                    logger.debug("LLM call %s to %s failed: %s", call_id, self._model, exc)
                    raise
                learn_context_limit(self._config, str(exc))
                if trims < _MAX_TRIMS:
                    shorter = fit_to_context(system_prompt, user_message, str(exc))
                    if trims and shorter is not None:
                        # Refused again after a trim: the prompt tokenizes
                        # denser than either estimate (a 298K-char prompt was
                        # cut 5K at a time and gave up), so cut a quarter more.
                        floor = int(len(user_message) * 0.75)
                        if len(shorter) > floor:
                            cut = user_message.rfind("\n", 0, floor)
                            shorter = user_message[: cut if cut > 0 else floor] + _TRIM_MARKER
                    if shorter is not None:
                        logger.info(
                            "LLM call %s to %s: prompt over the context window; "
                            "retrying with the user message cut from %d to %d chars.",
                            call_id,
                            self._model,
                            len(user_message),
                            len(shorter),
                        )
                        user_message = shorter
                        trims += 1
                        last_exc = exc
                        continue
                msg = str(exc).lower()
                if self._supports_json_object and (
                    "response_format" in msg
                    or "response format" in msg
                    or "json_object" in msg
                    or "json object" in msg
                ):
                    logger.debug(
                        "Server rejected response_format=json_object; "
                        "falling back to plain JSON prompting for %s.",
                        self._model,
                    )
                    self._supports_json_object = False
                    self._persist_fallback_state()
                    last_exc = exc
                    continue
                alt = (
                    "max_tokens"
                    if self._token_param == "max_completion_tokens"
                    else "max_completion_tokens"
                )
                if self._token_param in msg or alt in msg:
                    logger.debug(
                        "Server rejected %s; falling back to %s for %s.",
                        self._token_param,
                        alt,
                        self._model,
                    )
                    self._token_param = alt
                    self._persist_fallback_state()
                    last_exc = exc
                    continue
                raise
        else:
            assert last_exc is not None
            raise last_exc

        if hasattr(response, "usage") and response.usage:
            self._last_tokens_in = getattr(response.usage, "prompt_tokens", 0)
            self._last_tokens_out = getattr(response.usage, "completion_tokens", 0)
        return response.choices[0].message.content or "" if response.choices else ""
