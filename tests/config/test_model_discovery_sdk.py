"""Model discovery through a provider's own SDK, answered with a recorded response.

``test_model_discovery.py`` swaps the SDK clients for mocks, so it cannot say
what an SDK does with a real answer. The answer the setup wizard meets most is
a key the provider does not know, and the wizard must then fall back to asking
for a model name, not stop. The wizard's end-to-end tests used to cover that by
sending a made-up key to api.anthropic.com on every run; this is the same
exchange, replayed.
"""

from __future__ import annotations

from unittest.mock import patch

from pytest_httpx import HTTPXMock

from franktheunicorn.config.model_discovery import discover_models_verbose

#: What ``GET https://api.anthropic.com/v1/models?limit=100`` answered on
#: 2026-12-20 to the made-up key below: HTTP 401, ``x-should-retry: false``, and
#: this body. Only ``request_id`` is not as recorded.
ANTHROPIC_UNKNOWN_KEY = {
    "type": "error",
    "error": {"type": "authentication_error", "message": "invalid x-api-key"},
    "request_id": "req_011CRecordedExample00000",
}


def test_a_key_anthropic_does_not_know_is_a_diagnostic_not_a_crash(
    httpx_mock: HTTPXMock,
) -> None:
    httpx_mock.add_response(
        method="GET",
        url="https://api.anthropic.com/v1/models?limit=100",
        status_code=401,
        headers={"x-should-retry": "false"},
        json=ANTHROPIC_UNKNOWN_KEY,
    )

    with (
        # Nothing but the key: ANTHROPIC_BASE_URL or ANTHROPIC_AUTH_TOKEN in the
        # developer's own environment would change the request the SDK makes.
        patch.dict("os.environ", {"ANTHROPIC_API_KEY": "sk-test"}, clear=True),
        # The diagnostic also says whether the host resolves, a DNS lookup.
        patch(
            "franktheunicorn.config.model_discovery.check_endpoint_reachability",
            return_value="",
        ),
    ):
        models, diagnostic = discover_models_verbose("claude", api_key_env="ANTHROPIC_API_KEY")

    assert models == []
    assert "Attempted: GET https://api.anthropic.com/v1/models" in diagnostic
    assert "check your API key" in diagnostic
    # Asked once, with the key it was given: a 401 is not retried.
    (request,) = httpx_mock.get_requests()
    assert request.headers["x-api-key"] == "sk-test"
