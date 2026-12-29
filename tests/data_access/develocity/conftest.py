"""Shared fixtures for the Develocity tests.

``tests_data_top_spark.json`` is a recorded answer of the public dashboard;
``api_tests_containers_spark.json`` is written from the published API schema
(the API needs an access key). Each file's ``_recorded`` key says so.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from franktheunicorn.data_access.develocity import DevelocityFetcher, clear_cache

FIXTURES_DIR = Path(__file__).parent / "fixtures"
SERVER = "https://develocity.apache.org"

Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture(autouse=True)
def _fresh_cache() -> Iterator[None]:
    clear_cache()
    yield
    clear_cache()


@pytest.fixture
def dashboard_json() -> dict[str, Any]:
    return json.loads((FIXTURES_DIR / "tests_data_top_spark.json").read_text())


@pytest.fixture
def api_json() -> dict[str, Any]:
    return json.loads((FIXTURES_DIR / "api_tests_containers_spark.json").read_text())


@pytest.fixture
def requests_seen() -> list[httpx.Request]:
    return []


@pytest.fixture
def make_client(requests_seen: list[httpx.Request]) -> Callable[[Handler], httpx.Client]:
    def build(handler: Handler) -> httpx.Client:
        def recording(request: httpx.Request) -> httpx.Response:
            requests_seen.append(request)
            return handler(request)

        return httpx.Client(transport=httpx.MockTransport(recording))

    return build


@pytest.fixture
def serve(
    make_client: Callable[[Handler], httpx.Client],
    dashboard_json: dict[str, Any],
    api_json: dict[str, Any],
) -> Callable[..., DevelocityFetcher]:
    """A fetcher against a server that answers both paths from the fixtures."""

    def build(access_key: str = "", api_status: int = 200) -> DevelocityFetcher:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/tests/containers":
                if api_status != 200:
                    return httpx.Response(api_status, json={"status": api_status})
                return httpx.Response(200, json=api_json)
            if request.url.path == "/tests-data/top":
                return httpx.Response(200, json=dashboard_json)
            return httpx.Response(404)

        return DevelocityFetcher(make_client(handler), SERVER, access_key)

    return build
