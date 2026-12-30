"""Read a project's failed test classes off a Develocity server.

Two paths to the same answer:

* **API** — ``GET /api/tests/containers``, the documented one. It needs an
  access key (a bearer token) with permission to read build data, which an
  anonymous visitor of https://develocity.apache.org does not have: without
  one the server answers 404, not 401.
* **Scrape** — ``GET /tests-data/top``, the JSON the server's own public
  Tests dashboard (``/scans/tests``) loads. No key needed where the dashboard
  is public. Undocumented, so its shape can change with a server upgrade; a
  response that does not parse is an error, never an empty report.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from franktheunicorn.data_access.base import (
    DataFetcher,
    FetchError,
    FetchMethod,
    NotFoundError,
)
from franktheunicorn.data_access.develocity.types import TestOutcomeReport, TestOutcomes

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SECONDS = 30.0


def _count(raw: object, key: str) -> int:
    value = raw.get(key) if isinstance(raw, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _outcomes(name: object, distribution: object) -> TestOutcomes | None:
    if not isinstance(name, str) or not name or not isinstance(distribution, dict):
        return None
    outcomes = TestOutcomes(
        name=name,
        failed=_count(distribution, "failed"),
        flaky=_count(distribution, "flaky"),
        passed=_count(distribution, "passed"),
        skipped=_count(distribution, "skipped"),
    )
    return outcomes if outcomes.bad else None


def _ordered(tests: list[TestOutcomes]) -> tuple[TestOutcomes, ...]:
    return tuple(sorted(tests, key=lambda t: (-t.bad, t.name)))


class DevelocityFetcher(DataFetcher[TestOutcomeReport]):
    """The test classes that failed in *project*'s builds carrying *tags*."""

    def __init__(self, client: httpx.Client, server: str, access_key: str = "") -> None:
        super().__init__(client)
        self._server = server.rstrip("/")
        self._access_key = access_key

    def fetch(self, *args: object, **kwargs: object) -> TestOutcomeReport:
        """The API when there is a key for it, else straight to the dashboard's JSON."""
        if self._access_key:
            try:
                return self.fetch_via_api(*args, **kwargs)
            except (FetchError, httpx.HTTPError) as exc:
                # A key that is wrong, expired or lacks the permission (401,
                # or the server's 404) is no reason to go without: the public
                # dashboard has the same counts.
                logger.info(
                    "Develocity API at %s did not answer (%s: %s); reading the "
                    "dashboard's data instead",
                    self._server,
                    type(exc).__name__,
                    exc,
                )
        return self.fetch_via_scrape(*args, **kwargs)

    def fetch_via_api(self, *args: object, **kwargs: object) -> TestOutcomeReport:
        project, tags, window_days = _arguments(args, kwargs)
        if not self._access_key:
            raise NotFoundError(
                "Develocity's API needs an access key", method=FetchMethod.API, status_code=404
            )
        query = " ".join(
            [
                f"project:{project}",
                *(f"tag:{tag}" for tag in tags),
                f"buildStartTime>-{window_days}d",
            ]
        )
        response = self._api_get(
            f"{self._server}/api/tests/containers",
            params=[
                ("container", "*"),
                ("testOutcomes", "failed"),
                ("testOutcomes", "flaky"),
                ("query", query),
            ],
            headers={"Authorization": f"Bearer {self._access_key}", "Accept": "application/json"},
            timeout=DEFAULT_TIMEOUT_SECONDS,
        )
        content = _json(response, FetchMethod.API).get("content")
        if not isinstance(content, list):
            raise FetchError("Develocity API answer has no 'content' list", method=FetchMethod.API)
        tests = [
            found
            for entry in content
            if isinstance(entry, dict)
            and (found := _outcomes(entry.get("name"), entry.get("outcomeDistribution")))
        ]
        return TestOutcomeReport(
            fetched_via=FetchMethod.API,
            server=self._server,
            project=project,
            tags=tags,
            window_days=window_days,
            tests=_ordered(tests),
        )

    def fetch_via_scrape(self, *args: object, **kwargs: object) -> TestOutcomeReport:
        project, tags, window_days = _arguments(args, kwargs)
        now = datetime.now(UTC)
        response = self._scrape_get(
            f"{self._server}/tests-data/top",
            params=[
                ("rootProjectNames", project),
                *(("tags", tag) for tag in tags),
                ("sortField", "FAILED"),
                ("timeZoneId", "UTC"),
                ("startTimeMin", str(int((now - timedelta(days=window_days)).timestamp() * 1000))),
                ("startTimeMax", str(int(now.timestamp() * 1000))),
            ],
            headers={"Accept": "application/json"},
            timeout=DEFAULT_TIMEOUT_SECONDS,
        )
        data = _json(response, FetchMethod.SCRAPE).get("data")
        if not isinstance(data, dict) or "topTests" not in data:
            raise FetchError(
                "Develocity dashboard answer has no data.topTests (did the server change?)",
                method=FetchMethod.SCRAPE,
            )
        top = data.get("topTests")
        listed = top.get("tests") if isinstance(top, dict) else None
        tests: list[TestOutcomes] = []
        for entry in listed if isinstance(listed, list) else []:
            trend = entry.get("outcomeTrend") if isinstance(entry, dict) else None
            total = trend.get("totalDistribution") if isinstance(trend, dict) else None
            found = _outcomes(entry.get("name") if isinstance(entry, dict) else None, total)
            if found:
                tests.append(found)
        builds = data.get("totalBuildCount")
        return TestOutcomeReport(
            fetched_via=FetchMethod.SCRAPE,
            server=self._server,
            project=project,
            tags=tags,
            window_days=window_days,
            tests=_ordered(tests),
            build_count=builds
            if isinstance(builds, int) and not isinstance(builds, bool)
            else None,
        )


def _arguments(
    args: tuple[object, ...], kwargs: dict[str, object]
) -> tuple[str, tuple[str, ...], int]:
    """``(project, tags, window_days)`` from a ``fetch(project, tags, window_days)`` call."""
    names = ("project", "tags", "window_days")
    given = {**dict(zip(names, args, strict=False)), **kwargs}
    project = str(given.get("project") or "")
    raw_tags = given.get("tags") or ()
    tags = tuple(str(t) for t in raw_tags if t) if isinstance(raw_tags, (list, tuple)) else ()
    days = given.get("window_days")
    if not project or not isinstance(days, int) or days <= 0:
        msg = "DevelocityFetcher.fetch(project, tags, window_days) needs a project and a window"
        raise ValueError(msg)
    return project, tags, days


def _json(response: httpx.Response, method: FetchMethod) -> dict[str, Any]:
    """The answer as a JSON object. The server's error and sign-in pages are HTML with a 200."""
    try:
        parsed = response.json()
    except ValueError as exc:
        raise FetchError(
            f"Develocity answered {response.status_code} with something that is not JSON",
            method=method,
            status_code=response.status_code,
        ) from exc
    if not isinstance(parsed, dict):
        raise FetchError("Develocity answered with JSON that is not an object", method=method)
    return parsed
