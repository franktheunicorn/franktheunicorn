"""The per-key tokens-per-minute budget (openai_backend.TokenWindow)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from franktheunicorn.config.models import LLMBackendConfig, OperatorConfig
from franktheunicorn.review.backends.openai_backend import (
    TokenWindow,
    estimate_tokens,
    token_window,
)


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


class TestTokenWindow:
    def test_fits_without_waiting(self) -> None:
        clock = _Clock()
        w = TokenWindow(1000, clock=clock)
        w.reserve(400, sleep=clock.sleep)
        w.reserve(600, sleep=clock.sleep)
        assert clock.slept == []

    def test_over_the_limit_waits_for_the_window_to_age(self) -> None:
        clock = _Clock()
        w = TokenWindow(1000, clock=clock)
        w.reserve(800, sleep=clock.sleep)
        clock.now += 10
        w.reserve(300, sleep=clock.sleep)
        # The 800 had to age out: 60s after it was sent, 50s from the second ask.
        assert 49.9 <= sum(clock.slept) <= 50.2

    def test_settle_replaces_the_estimate(self) -> None:
        clock = _Clock()
        w = TokenWindow(1000, clock=clock)
        h = w.reserve(900, sleep=clock.sleep)
        w.settle(h, 100)  # the gateway counted less than we feared
        w.reserve(800, sleep=clock.sleep)
        assert clock.slept == []

    def test_a_request_larger_than_the_limit_goes_through_alone(self) -> None:
        clock = _Clock()
        w = TokenWindow(1000, clock=clock)
        w.reserve(5000, sleep=clock.sleep)
        assert clock.slept == []
        w.reserve(10, sleep=clock.sleep)  # but the next one waits it out
        assert sum(clock.slept) >= 59.9

    def test_wait_seconds_is_zero_when_it_fits(self) -> None:
        w = TokenWindow(1000, clock=_Clock())
        assert w.wait_seconds(999) == 0.0


class TestObserveRemaining:
    def test_usage_we_did_not_make_is_booked(self) -> None:
        clock = _Clock()
        w = TokenWindow(1000, clock=clock)
        w.observe_remaining(300)  # the gateway has counted 700 already
        w.reserve(400, sleep=clock.sleep)
        assert sum(clock.slept) >= 59.9

    def test_our_own_usage_is_not_double_counted(self) -> None:
        clock = _Clock()
        w = TokenWindow(1000, clock=clock)
        w.reserve(600, sleep=clock.sleep)
        w.observe_remaining(400)  # exactly what we used
        w.reserve(400, sleep=clock.sleep)
        assert clock.slept == []


class TestSharing:
    def test_unlimited_by_default(self) -> None:
        assert token_window(LLMBackendConfig(provider="openai")) is None

    def test_one_window_per_gateway_key(self) -> None:
        base = {"provider": "openai", "base_url": "https://tpm.test/v1", "api_key_env": "K"}
        a = token_window(LLMBackendConfig(**base, model="a", max_tokens_per_minute=500_000))
        b = token_window(LLMBackendConfig(**base, model="b", max_tokens_per_minute=500_000))
        c = token_window(
            LLMBackendConfig(**{**base, "api_key_env": "K2"}, max_tokens_per_minute=500_000)
        )
        assert a is b
        assert c is not a

    def test_tiers_inherit_it(self) -> None:
        from franktheunicorn.config.model_routing import routed_backend

        # As the YAML loader builds it: tiers inherit connection fields from
        # llm_backends[0] in a before-validator over the raw mapping.
        oc = OperatorConfig.model_validate(
            {
                "llm_backends": [
                    {
                        "provider": "openai",
                        "model": "gemma",
                        "base_url": "https://gw/v1",
                        "api_key_env": "K",
                        "max_tokens_per_minute": 500_000,
                    }
                ],
                "model_routing": {"tiers": {"fast": {"model": "qwen"}}},
            }
        )
        fast = routed_backend(oc, "judge")
        assert fast is not None
        assert fast.max_tokens_per_minute == 500_000


def test_estimate_errs_high() -> None:
    # 118K chars measured as ~40K prompt tokens on the gateway.
    assert estimate_tokens("", "x" * 118_000) >= 40_000


def test_the_call_reserves_and_settles() -> None:
    from franktheunicorn.review.backends.openai_backend import OpenAIBackend

    cfg = LLMBackendConfig(
        provider="openai",
        model="m",
        base_url="https://settle.test/v1",
        api_key_env="K",
        max_tokens_per_minute=100_000,
    )
    backend = OpenAIBackend(cfg)
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content='{"findings": []}'))],
        usage=SimpleNamespace(prompt_tokens=90, completion_tokens=10, total_tokens=100),
    )
    client = MagicMock()
    raw = MagicMock()
    raw.parse.return_value = response
    raw.headers = {"x-ratelimit-api_key-remaining-tokens": "99900"}
    client.chat.completions.with_raw_response.create.return_value = raw
    window = token_window(cfg)
    assert window is not None
    with patch("openai.OpenAI", return_value=client):
        backend._call_api("system", "user", "key")
    assert sum(n for _t, n in window._entries.values()) == 100


def test_one_call_id_across_the_sdks_retries() -> None:
    """A 429 the SDK retries goes out again with the same call id."""
    import httpx
    import openai

    from franktheunicorn.review.backends.openai_backend import OpenAIBackend

    seen: list[dict[str, str]] = []
    body = {
        "id": "x",
        "object": "chat.completion",
        "created": 0,
        "model": "m",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": '{"findings": []}'},
            }
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.headers))
        if len(seen) == 1:
            return httpx.Response(429, headers={"retry-after-ms": "1"}, json={"error": {}})
        return httpx.Response(200, json=body)

    real = openai.OpenAI

    def client(**kwargs: object) -> openai.OpenAI:
        return real(**kwargs, http_client=httpx.Client(transport=httpx.MockTransport(handler)))  # type: ignore[arg-type]

    backend = OpenAIBackend(LLMBackendConfig(provider="openai", model="m", base_url="https://r/v1"))
    with patch("openai.OpenAI", side_effect=client):
        backend._call_api("system", "user", "key")
        backend._call_api("system", "user", "key")
    assert len(seen) == 3
    first, retry, next_call = seen
    assert first["idempotency-key"] == retry["idempotency-key"]
    assert first["x-litellm-call-id"] == retry["x-request-id"] == first["idempotency-key"]
    assert next_call["idempotency-key"] != first["idempotency-key"]


_OVER = (
    "Error code: 400 - litellm.ContextWindowExceededError: This model's maximum context "
    "length is 131072 tokens. However, you requested 4096 output tokens and your prompt "
    "contains at least 126977 input tokens, for a total of at least 131073 tokens."
)


def test_fit_to_context_cuts_by_the_overrun() -> None:
    from franktheunicorn.review.backends.openai_backend import _CHARS_PER_TOKEN, fit_to_context

    # 812K chars: far past the window, though vLLM reports only the floor.
    user = "line of diff\n" * 62_500
    shorter = fit_to_context("system", user, _OVER)
    assert shorter is not None
    assert len(shorter) / _CHARS_PER_TOKEN <= 131_072 - 4096 - 1024
    assert shorter.endswith("context window ...]")
    assert fit_to_context("s", user, "some other 400") is None


def test_a_context_overrun_is_retried_shorter() -> None:
    import httpx
    import openai

    from franktheunicorn.review.backends.openai_backend import OpenAIBackend

    sizes: list[int] = []
    ok = {
        "id": "x",
        "object": "chat.completion",
        "created": 0,
        "model": "m",
        "choices": [
            {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "{}"}}
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        sizes.append(len(request.content))
        if len(sizes) == 1:
            return httpx.Response(400, json={"error": {"message": _OVER}})
        return httpx.Response(200, json=ok)

    real = openai.OpenAI

    def client(**kwargs: object) -> openai.OpenAI:
        return real(**kwargs, http_client=httpx.Client(transport=httpx.MockTransport(handler)))  # type: ignore[arg-type]

    backend = OpenAIBackend(LLMBackendConfig(provider="openai", model="m", base_url="https://c/v1"))
    with patch("openai.OpenAI", side_effect=client):
        backend._call_api("system", "line of diff\n" * 30_000, "key")
    assert len(sizes) == 2 and sizes[1] < sizes[0]


def test_a_learned_window_trims_before_sending() -> None:
    import httpx
    import openai

    from franktheunicorn.review.backends.openai_backend import OpenAIBackend, _context_limits

    sizes: list[int] = []
    ok = {
        "id": "x",
        "object": "chat.completion",
        "created": 0,
        "model": "m",
        "choices": [
            {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "{}"}}
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        sizes.append(len(request.content))
        return httpx.Response(200, json=ok)

    real = openai.OpenAI

    def client(**kwargs: object) -> openai.OpenAI:
        return real(**kwargs, http_client=httpx.Client(transport=httpx.MockTransport(handler)))  # type: ignore[arg-type]

    cfg = LLMBackendConfig(provider="openai", model="learned", base_url="https://learn/v1")
    _context_limits[("https://learn/v1", "learned")] = 131_072
    try:
        with patch("openai.OpenAI", side_effect=client):
            OpenAIBackend(cfg)._call_api("system", "line of diff\n" * 62_500, "key")
    finally:
        _context_limits.pop(("https://learn/v1", "learned"), None)
    assert len(sizes) == 1 and sizes[0] < 500_000


def test_a_gateway_outage_is_waited_out_with_the_same_call_id() -> None:
    import httpx
    import openai

    from franktheunicorn.review.backends.openai_backend import OpenAIBackend

    ids: list[str] = []
    ok = {
        "id": "x",
        "object": "chat.completion",
        "created": 0,
        "model": "m",
        "choices": [
            {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "{}"}}
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        ids.append(request.headers["x-litellm-call-id"])
        if len(ids) <= 4:  # first call and the SDK's retries: the proxy's 503 page
            return httpx.Response(503, text="<!DOCTYPE HTML><title>503</title>")
        return httpx.Response(200, json=ok)

    real = openai.OpenAI

    def client(**kwargs: object) -> openai.OpenAI:
        return real(
            **kwargs,  # type: ignore[arg-type]
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
            max_retries=0,
        )

    slept: list[float] = []
    backend = OpenAIBackend(LLMBackendConfig(provider="openai", model="m", base_url="https://o/v1"))
    with (
        patch("openai.OpenAI", side_effect=client),
        patch.object(OpenAIBackend, "_sleep", side_effect=slept.append),
    ):
        backend._call_api("system", "user", "key")
    assert len(set(ids)) == 1
    assert slept == [15, 30, 60, 60]


def test_a_dense_prompt_is_cut_harder_after_a_failed_trim() -> None:
    import httpx
    import openai

    from franktheunicorn.review.backends.openai_backend import OpenAIBackend

    sizes: list[int] = []
    ok = {
        "id": "x",
        "object": "chat.completion",
        "created": 0,
        "model": "m",
        "choices": [
            {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "{}"}}
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        sizes.append(len(request.content))
        # Tokenizes at ~1.5 chars/token: the server keeps reporting the floor.
        if len(request.content) > 190_000:
            return httpx.Response(400, json={"error": {"message": _OVER}})
        return httpx.Response(200, json=ok)

    real = openai.OpenAI

    def client(**kwargs: object) -> openai.OpenAI:
        return real(**kwargs, http_client=httpx.Client(transport=httpx.MockTransport(handler)))  # type: ignore[arg-type]

    backend = OpenAIBackend(
        LLMBackendConfig(provider="openai", model="dense", base_url="https://d/v1")
    )
    with patch("openai.OpenAI", side_effect=client):
        backend._call_api("system", "x = y\n" * 50_000, "key")  # 300K chars
    assert sizes[-1] <= 190_000
    assert len(sizes) <= 5
