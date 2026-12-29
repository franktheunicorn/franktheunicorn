"""The public path: the JSON the server's own Tests dashboard loads."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx
import pytest

from franktheunicorn.data_access.base import FetchError, FetchMethod, NotFoundError
from franktheunicorn.data_access.develocity import DevelocityFetcher

from .conftest import SERVER, Handler


def test_reads_the_recorded_dashboard_answer(
    serve: Callable[..., DevelocityFetcher], requests_seen: list[httpx.Request]
) -> None:
    report = serve().fetch_via_scrape("spark", ("master", "CI"), 14)
    (request,) = requests_seen
    assert request.url.path == "/tests-data/top"
    assert "Authorization" not in request.headers
    params = request.url.params
    assert params["rootProjectNames"] == "spark"
    assert params.get_list("tags") == ["master", "CI"]
    assert params["sortField"] == "FAILED"
    window_ms = int(params["startTimeMax"]) - int(params["startTimeMin"])
    assert window_ms == 14 * 24 * 3600 * 1000
    assert report.fetched_via is FetchMethod.SCRAPE
    assert report.build_count == 70
    assert [(t.name, t.failed, t.flaky, t.passed) for t in report.tests] == [
        ("org.apache.spark.deploy.master.RecoverySuite", 1, 0, 1),
        ("org.apache.spark.sql.execution.python.ArrowColumnarPythonUDFPipelinedSuite", 1, 0, 19),
    ]


def test_no_matching_builds_is_an_empty_report(
    make_client: Callable[[Handler], httpx.Client],
) -> None:
    body = {"data": {"matchesAnyBuilds": False, "totalBuildCount": 0, "topTests": None}}
    client = make_client(lambda request: httpx.Response(200, json=body))
    report = DevelocityFetcher(client, SERVER).fetch_via_scrape("spark", ("branch-4.2",), 14)
    assert report.tests == ()
    assert report.build_count == 0


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="<!DOCTYPE html><title>Error | Develocity</title>"),
        httpx.Response(200, json={"data": {"somethingElse": []}}),
        httpx.Response(200, json={"errors": ["nope"]}),
    ],
)
def test_a_changed_or_html_answer_is_an_error_not_an_empty_report(
    make_client: Callable[[Handler], httpx.Client], response: httpx.Response
) -> None:
    client = make_client(lambda request: response)
    with pytest.raises(FetchError):
        DevelocityFetcher(client, SERVER).fetch_via_scrape("spark", (), 14)


@pytest.mark.parametrize(
    ("status", "error"),
    [(404, NotFoundError), (429, httpx.HTTPStatusError), (500, httpx.HTTPStatusError)],
)
def test_http_failures_raise(
    make_client: Callable[[Handler], httpx.Client], status: int, error: type[Exception]
) -> None:
    client = make_client(lambda request: httpx.Response(status, request=request))
    with pytest.raises(error):
        DevelocityFetcher(client, SERVER).fetch_via_scrape("spark", (), 14)


def test_entries_of_the_wrong_shape_are_skipped(
    make_client: Callable[[Handler], httpx.Client], dashboard_json: dict[str, Any]
) -> None:
    dashboard_json["data"]["topTests"]["tests"] += ["junk", {"name": "x.NoTrend"}]
    client = make_client(lambda request: httpx.Response(200, json=dashboard_json))
    report = DevelocityFetcher(client, SERVER).fetch_via_scrape("spark", (), 14)
    assert len(report.tests) == 2
