"""The documented path: ``GET /api/tests/containers`` with an access key."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx
import pytest

from franktheunicorn.data_access.base import FetchError, FetchMethod, NotFoundError
from franktheunicorn.data_access.develocity import DevelocityFetcher

from .conftest import SERVER, Handler


def test_asks_for_failed_and_flaky_classes_of_the_tagged_builds(
    serve: Callable[..., DevelocityFetcher], requests_seen: list[httpx.Request]
) -> None:
    report = serve(access_key="s3cret").fetch_via_api("spark", ("master", "CI"), 14)
    (request,) = requests_seen
    assert request.url.path == "/api/tests/containers"
    assert request.headers["Authorization"] == "Bearer s3cret"
    params = request.url.params
    assert params["container"] == "*"
    assert params.get_list("testOutcomes") == ["failed", "flaky"]
    assert params["query"] == "project:spark tag:master tag:CI buildStartTime>-14d"
    assert report.fetched_via is FetchMethod.API
    assert report.build_count is None  # the API does not say
    assert [(t.simple_name, t.failed, t.passed) for t in report.tests] == [
        ("RecoverySuite", 1, 1),
        ("ArrowColumnarPythonUDFPipelinedSuite", 1, 19),
    ]


def test_without_a_key_the_api_path_is_not_tried(
    serve: Callable[..., DevelocityFetcher], requests_seen: list[httpx.Request]
) -> None:
    with pytest.raises(NotFoundError):
        serve().fetch_via_api("spark", ("master",), 14)
    assert requests_seen == []


def test_the_servers_404_for_a_key_without_permission_is_not_found(
    serve: Callable[..., DevelocityFetcher],
) -> None:
    with pytest.raises(NotFoundError):
        serve(access_key="k", api_status=404).fetch_via_api("spark", ("master",), 14)


@pytest.mark.parametrize("body", [{"content": "nope"}, {}, ["a list"]])
def test_an_answer_of_the_wrong_shape_is_an_error_not_an_empty_report(
    make_client: Callable[[Handler], httpx.Client], body: Any
) -> None:
    client = make_client(lambda request: httpx.Response(200, json=body))
    with pytest.raises(FetchError):
        DevelocityFetcher(client, SERVER, "k").fetch_via_api("spark", (), 14)


def test_classes_that_only_passed_and_malformed_entries_are_left_out(
    make_client: Callable[[Handler], httpx.Client],
) -> None:
    content = [
        {"name": "a.GreenSuite", "outcomeDistribution": {"passed": 9, "failed": 0, "flaky": 0}},
        {"name": "a.RetriedSuite", "outcomeDistribution": {"passed": 3, "failed": 0, "flaky": 2}},
        {"name": "a.NoCounts"},
        {"outcomeDistribution": {"failed": 1}},
        "junk",
        {"name": "a.BadCounts", "outcomeDistribution": {"failed": "many", "passed": True}},
    ]
    client = make_client(lambda request: httpx.Response(200, json={"content": content}))
    report = DevelocityFetcher(client, SERVER, "k").fetch_via_api("spark", (), 7)
    assert [(t.name, t.bad, t.runs) for t in report.tests] == [("a.RetriedSuite", 2, 5)]


def test_fetch_needs_a_project_and_a_window(serve: Callable[..., DevelocityFetcher]) -> None:
    with pytest.raises(ValueError, match="project"):
        serve(access_key="k").fetch("", (), 14)
    with pytest.raises(ValueError, match="window"):
        serve(access_key="k").fetch("spark", (), 0)
