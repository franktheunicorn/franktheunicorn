"""Both paths behind ``fetch``, the report they share, and the gated, cached read."""

from __future__ import annotations

import logging
from collections.abc import Callable

import httpx
import pytest

from franktheunicorn.config.models import DevelocityConfig, ProjectConfig
from franktheunicorn.data_access.base import FetchMethod
from franktheunicorn.data_access.develocity import (
    DevelocityFetcher,
    TestOutcomeReport,
    TestOutcomes,
    branch_history,
)
from franktheunicorn.data_access.develocity.history import branch_tags

from .conftest import Handler


@pytest.fixture(params=["api", "scrape"])
def report(
    request: pytest.FixtureRequest, serve: Callable[..., DevelocityFetcher]
) -> TestOutcomeReport:
    fetcher = serve(access_key="k")
    if request.param == "api":
        return fetcher.fetch_via_api("spark", ("master", "CI"), 14)
    return fetcher.fetch_via_scrape("spark", ("master", "CI"), 14)


class TestContract:
    def test_both_paths_name_the_same_classes_with_the_same_counts(
        self, report: TestOutcomeReport
    ) -> None:
        assert [(t.name, t.failed, t.flaky, t.passed, t.skipped) for t in report.tests] == [
            ("org.apache.spark.deploy.master.RecoverySuite", 1, 0, 1, 0),
            (
                "org.apache.spark.sql.execution.python.ArrowColumnarPythonUDFPipelinedSuite",
                1,
                0,
                19,
                0,
            ),
        ]
        assert (report.project, report.tags, report.window_days) == ("spark", ("master", "CI"), 14)

    def test_a_bare_suite_name_finds_its_class(self, report: TestOutcomeReport) -> None:
        found = report.lookup("RecoverySuite")
        assert found is not None
        assert (found.bad, found.runs, found.never_passed) == (1, 2, False)
        assert report.lookup("org.apache.spark.deploy.master.RecoverySuite") == found
        assert report.lookup("JoinSuite") is None
        assert report.lookup("some.other.RecoverySuite") is None
        assert report.lookup("can use a custom recovery mode factory") is None
        assert report.lookup("") is None

    def test_the_link_opens_that_class_on_the_dashboard(self, report: TestOutcomeReport) -> None:
        url = httpx.URL(report.url_for(report.tests[0]))
        assert (url.host, url.path) == ("develocity.apache.org", "/scans/tests")
        assert url.params["search.rootProjectNames"] == "spark"
        assert url.params.get_list("search.tags") == ["master", "CI"]
        assert url.params["search.relativeStartTime"] == "P14D"
        assert url.params["tests.container"] == "org.apache.spark.deploy.master.RecoverySuite"


def test_two_classes_with_one_simple_name_are_evidence_about_neither() -> None:
    report = TestOutcomeReport(
        tests=(TestOutcomes("a.JoinSuite", failed=1), TestOutcomes("b.JoinSuite", failed=2))
    )
    assert report.lookup("JoinSuite") is None
    assert report.lookup("b.JoinSuite") == report.tests[1]


class TestFetch:
    def test_with_a_key_the_api_answers(
        self, serve: Callable[..., DevelocityFetcher], requests_seen: list[httpx.Request]
    ) -> None:
        report = serve(access_key="k").fetch("spark", ("master",), 14)
        assert report.fetched_via is FetchMethod.API
        assert [r.url.path for r in requests_seen] == ["/api/tests/containers"]

    def test_without_a_key_only_the_dashboard_is_asked(
        self, serve: Callable[..., DevelocityFetcher], requests_seen: list[httpx.Request]
    ) -> None:
        report = serve().fetch("spark", ("master",), 14)
        assert report.fetched_via is FetchMethod.SCRAPE
        assert [r.url.path for r in requests_seen] == ["/tests-data/top"]

    @pytest.mark.parametrize("status", [401, 403, 404, 429, 500])
    def test_an_api_that_refuses_falls_back_to_the_dashboard(
        self,
        serve: Callable[..., DevelocityFetcher],
        requests_seen: list[httpx.Request],
        status: int,
    ) -> None:
        report = serve(access_key="expired", api_status=status).fetch("spark", ("master",), 14)
        assert report.fetched_via is FetchMethod.SCRAPE
        assert [r.url.path for r in requests_seen] == ["/api/tests/containers", "/tests-data/top"]


def _spark(**develocity: object) -> ProjectConfig:
    return ProjectConfig(
        owner="apache", repo="spark", develocity=DevelocityConfig(enabled=True, **develocity)
    )


class TestBranchHistory:
    def test_off_by_default_and_asks_nothing(
        self, make_client: Callable[[Handler], httpx.Client], requests_seen: list[httpx.Request]
    ) -> None:
        client = make_client(lambda request: httpx.Response(500))
        pc = ProjectConfig(owner="apache", repo="spark")
        assert branch_history(pc, "master", client=client) is None
        assert branch_history(_spark(), "", client=client) is None
        assert requests_seen == []

    def test_reads_the_base_branchs_ci_builds_once_per_cache_window(
        self,
        serve: Callable[..., DevelocityFetcher],
        requests_seen: list[httpx.Request],
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.delenv("DEVELOCITY_ACCESS_KEY", raising=False)
        client = serve()._client
        with caplog.at_level(logging.INFO):
            first = branch_history(_spark(), "master", client=client)
            second = branch_history(_spark(), "master", client=client)
        assert first is not None and first is second
        (request,) = requests_seen
        assert request.url.params["rootProjectNames"] == "spark"  # the repo name
        assert request.url.params.get_list("tags") == ["master", "CI"]
        assert "2 test class(es) with a failure in 70 build(s)" in caplog.text
        branch_history(_spark(), "branch-4.2", client=client)
        assert len(requests_seen) == 2  # another branch is another read

    def test_the_access_key_comes_from_the_configured_variable(
        self,
        serve: Callable[..., DevelocityFetcher],
        requests_seen: list[httpx.Request],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("MY_DV_KEY", "from-env")
        client = serve(access_key="unused")._client
        report = branch_history(_spark(access_key_env="MY_DV_KEY"), "master", client=client)
        assert report is not None and report.fetched_via is FetchMethod.API
        assert requests_seen[0].headers["Authorization"] == "Bearer from-env"

    def test_cache_minutes_zero_reads_every_time(
        self, serve: Callable[..., DevelocityFetcher], requests_seen: list[httpx.Request]
    ) -> None:
        client = serve()._client
        pc = _spark(cache_minutes=0)
        branch_history(pc, "master", client=client)
        branch_history(pc, "master", client=client)
        assert len(requests_seen) == 2

    def test_an_outage_is_none_warned_once_and_not_retried_at_once(
        self,
        make_client: Callable[[Handler], httpx.Client],
        requests_seen: list[httpx.Request],
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("DEVELOCITY_ACCESS_KEY", raising=False)
        answers = [httpx.Response(503)]

        def handler(request: httpx.Request) -> httpx.Response:
            answer = answers[0]
            return httpx.Response(answer.status_code, content=answer.content, request=request)

        client = make_client(handler)
        with caplog.at_level(logging.INFO):
            assert branch_history(_spark(), "master", client=client) is None
            assert branch_history(_spark(), "master", client=client) is None
        assert len(requests_seen) == 1
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "develocity.enabled: false" in warnings[0].getMessage()

        # Once the failure's short memory lapses and the server is back, say so.
        from franktheunicorn.data_access.develocity import history

        monkeypatch.setattr(history, "_FAILURE_TTL_SECONDS", 0.0)
        history._cache.clear()
        answers[0] = httpx.Response(200, json={"data": {"topTests": None, "totalBuildCount": 3}})
        with caplog.at_level(logging.INFO):
            report = branch_history(_spark(), "master", client=client)
        assert report is not None and report.tests == ()
        assert "answering again" in caplog.text

    def test_classes_under_min_failures_are_not_handed_to_any_reader(
        self, make_client: Callable[[Handler], httpx.Client], requests_seen: list[httpx.Request]
    ) -> None:
        def entry(name: str, failed: int) -> dict[str, object]:
            total = {"failed": failed, "flaky": 0, "passed": 10}
            return {"name": name, "outcomeTrend": {"totalDistribution": total}}

        body = {
            "data": {"topTests": {"tests": [entry("a.OnceSuite", 1), entry("a.OftenSuite", 3)]}}
        }
        client = make_client(lambda request: httpx.Response(200, json=body))
        strict = branch_history(_spark(min_failures=2), "master", client=client)
        assert strict is not None
        assert [t.name for t in strict.tests] == ["a.OftenSuite"]
        # Same cached read, a project with the default threshold sees both.
        lenient = branch_history(_spark(), "master", client=client)
        assert lenient is not None
        assert [t.name for t in lenient.tests] == ["a.OftenSuite", "a.OnceSuite"]
        assert len(requests_seen) == 1

    def test_tags_and_project_are_configurable(self) -> None:
        pc = _spark(branch_tag="branch:{branch}", tags=["CI", "Linux", "CI", " "])
        assert branch_tags(pc, "master") == ("branch:master", "CI", "Linux")
        assert branch_tags(_spark(branch_tag="", tags=[]), "master") == ()


class TestConfig:
    def test_defaults(self) -> None:
        cfg = ProjectConfig(owner="apache", repo="spark").develocity
        assert (cfg.enabled, cfg.server) == (False, "https://develocity.apache.org")
        assert (cfg.window_days, cfg.min_failures, cfg.tags) == (14, 1, ["CI"])

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"window_days": 0},
            {"min_failures": 0},
            {"cache_minutes": -1},
            {"server": "develocity.apache.org"},
            {"enabled": True, "server": ""},
        ],
    )
    def test_bounds(self, kwargs: dict[str, object]) -> None:
        with pytest.raises(ValueError, match="develocity"):
            DevelocityConfig(**kwargs)  # type: ignore[arg-type]

    def test_a_trailing_slash_is_dropped(self) -> None:
        assert DevelocityConfig(server="https://dv.example.org/").server == "https://dv.example.org"
