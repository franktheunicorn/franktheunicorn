"""Tests for the GitHub API client (httpx wrapper)."""

from __future__ import annotations

import logging
import re
from pathlib import Path

import httpx
import pytest
from pytest_httpx import HTTPXMock

from franktheunicorn.backends.base import ReviewBody, ReviewComment
from franktheunicorn.backends.github import (
    GitHubClient,
    _list_pull_requests_via_scrape,
    infer_github_username,
)

_FIXTURES = Path(__file__).parent / "data_access" / "github" / "fixtures"


class TestGitHubClient:
    @pytest.fixture
    def mock_base_url(self) -> str:
        return "https://api.github.test"

    @pytest.fixture
    def client(self, mock_base_url: str) -> GitHubClient:
        c = GitHubClient(token="test-token", base_url=mock_base_url)
        yield c
        c.close()

    def test_get_pull_request(self, httpx_mock: HTTPXMock, client: GitHubClient) -> None:
        httpx_mock.add_response(json={"number": 42, "mergeable": True})
        result = client.get_pull_request("org", "repo", 42)
        assert result["number"] == 42
        assert result["mergeable"] is True

    def test_create_review(self, httpx_mock: HTTPXMock, client: GitHubClient) -> None:
        httpx_mock.add_response(json={"id": 99})
        result = client.create_review("org", "repo", 42, ReviewBody(event="COMMENT"))
        assert result["id"] == 99
        # No inline comments → no follow-up GET, mapping is empty.
        assert result["comment_ids_by_key"] == {}

    def test_create_review_translates_inline_comments(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        # POST review.
        httpx_mock.add_response(
            url="https://api.github.test/repos/org/repo/pulls/42/reviews",
            method="POST",
            json={"id": 1},
        )
        # Follow-up GET for comment IDs.
        httpx_mock.add_response(
            url="https://api.github.test/repos/org/repo/pulls/42/reviews/1/comments?per_page=100",
            method="GET",
            json=[{"id": 1001}, {"id": 1002}],
        )
        review = ReviewBody(
            event="COMMENT",
            body="overall",
            comments=[
                ReviewComment(path="a.py", body="single", correlation_key="c1", line=5),
                ReviewComment(
                    path="b.py", body="range", correlation_key="c2", line=10, line_end=15
                ),
            ],
        )
        result = client.create_review("org", "repo", 42, review)
        assert result["comment_ids_by_key"] == {"c1": 1001, "c2": 1002}

        post_req = next(r for r in httpx_mock.get_requests() if r.method == "POST")
        import json as _json

        sent = _json.loads(post_req.content)
        assert sent["event"] == "COMMENT"
        assert sent["body"] == "overall"
        assert sent["comments"][0] == {"path": "a.py", "body": "single", "line": 5, "side": "RIGHT"}
        assert sent["comments"][1] == {
            "path": "b.py",
            "body": "range",
            "line": 15,
            "side": "RIGHT",
            "start_line": 10,
        }

    def test_get_review_comments(self, httpx_mock: HTTPXMock, client: GitHubClient) -> None:
        httpx_mock.add_response(json=[{"id": 1, "body": "nit"}])
        result = client.get_review_comments("org", "repo", 42, 99)
        assert len(result) == 1
        assert result[0]["body"] == "nit"

    def test_get_issue_comments(self, httpx_mock: HTTPXMock, client: GitHubClient) -> None:
        httpx_mock.add_response(json=[{"id": 10, "body": "thanks"}])
        result = client.get_issue_comments("org", "repo", 42)
        assert len(result) == 1

    def test_get_issue_comments_with_since(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        httpx_mock.add_response(json=[])
        result = client.get_issue_comments("org", "repo", 42, since="2026-01-01T00:00:00Z")
        assert result == []

    def test_list_pull_review_comments(self, httpx_mock: HTTPXMock, client: GitHubClient) -> None:
        httpx_mock.add_response(json=[{"id": 1, "body": "nit", "path": "a.py"}])
        result = client.list_pull_review_comments("org", "repo", 42)
        assert len(result) == 1
        assert result[0]["path"] == "a.py"

    def test_list_pull_review_comments_pages(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        # GitHub sends a Link: rel="next" on every non-final page.
        httpx_mock.add_response(
            json=[{"id": i} for i in range(100)],
            headers={"link": '<https://api.github.test/x?page=2>; rel="next"'},
        )
        httpx_mock.add_response(json=[{"id": 100}])
        result = client.list_pull_review_comments("org", "repo", 42)
        assert len(result) == 101

    def test_a_short_last_page_after_a_linked_page_is_not_truncation(
        self,
        httpx_mock: HTTPXMock,
        client: GitHubClient,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The common multi-page case: 150 comments, fully read, no warning.

        The break on a short page must not inherit the previous page's
        rel="next" — every PR between 101 and 499 comments looks like that.
        """
        httpx_mock.add_response(
            json=[{"id": i} for i in range(100)],
            headers={"link": '<https://api.github.test/x?page=2>; rel="next"'},
        )
        httpx_mock.add_response(json=[{"id": i} for i in range(50)])
        with caplog.at_level(logging.WARNING):
            result = client.list_pull_review_comments("org", "repo", 42)
        assert len(result) == 150
        assert "may restate one past that" not in caplog.text

    def test_a_thread_past_the_page_cap_says_so(
        self,
        httpx_mock: HTTPXMock,
        client: GitHubClient,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Silence here reads as "that was all the comments"."""
        next_link = '<https://api.github.test/x?page=6>; rel="next"'
        for _ in range(5):
            httpx_mock.add_response(
                json=[{"id": i} for i in range(100)], headers={"link": next_link}
            )
        with caplog.at_level(logging.WARNING):
            result = client.list_pull_review_comments("org", "repo", 42)
        assert len(result) == 500
        assert "may restate one past that" in caplog.text

    def test_exactly_five_full_pages_is_not_truncation(
        self,
        httpx_mock: HTTPXMock,
        client: GitHubClient,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """500 comments and nothing after them. Warning would be the same
        confusion inverted, on every poll of that PR."""
        for page in range(1, 6):
            headers = (
                {"link": f'<https://api.github.test/x?page={page + 1}>; rel="next"'}
                if page < 5
                else {}
            )
            httpx_mock.add_response(json=[{"id": i} for i in range(100)], headers=headers)
        with caplog.at_level(logging.WARNING):
            result = client.list_pull_review_comments("org", "repo", 42)
        assert len(result) == 500
        assert "may restate one past that" not in caplog.text

    def test_delete_review_comment(self, httpx_mock: HTTPXMock, client: GitHubClient) -> None:
        httpx_mock.add_response(status_code=204)
        # pr_number is unused on GitHub but required by the abstract signature.
        client.delete_review_comment("org", "repo", 42, 123)

    def test_get_authenticated_user(self, httpx_mock: HTTPXMock, client: GitHubClient) -> None:
        httpx_mock.add_response(json={"login": "holdenk"})
        result = client.get_authenticated_user()
        assert result["login"] == "holdenk"

    def test_get_pull_request_diff(self, httpx_mock: HTTPXMock, client: GitHubClient) -> None:
        httpx_mock.add_response(text="diff --git a/file.py b/file.py\n")
        result = client.get_pull_request_diff("org", "repo", 42)
        assert "diff --git" in result

    def test_a_diff_too_large_to_render_comes_from_the_files_listing(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        httpx_mock.add_response(
            url="https://api.github.test/repos/org/repo/pulls/42", status_code=406
        )
        httpx_mock.add_response(
            url="https://api.github.test/repos/org/repo/pulls/42/files?per_page=100&page=1",
            json=[{"filename": "a.py", "status": "modified", "patch": "@@ -1 +1 @@\n-a\n+b"}],
        )
        result = client.get_pull_request_diff("org", "repo", 42)
        assert "diff --git a/a.py b/a.py" in result and "+b" in result

    def test_get_commit_diff(self, httpx_mock: HTTPXMock, client: GitHubClient) -> None:
        httpx_mock.add_response(
            url="https://api.github.test/repos/org/repo/commits/abc1234",
            method="GET",
            text="diff --git a/file.py b/file.py\n",
        )
        result = client.get_commit_diff("org", "repo", "abc1234")
        assert "diff --git" in result
        req = httpx_mock.get_requests()[0]
        assert req.headers["Accept"] == "application/vnd.github.v3.diff"

    def test_list_contributors_raises_on_api_failure(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        httpx_mock.add_response(
            url="https://api.github.test/repos/org/repo/contributors?per_page=100&page=1&anon=false",
            status_code=500,
        )

        with pytest.raises(httpx.HTTPStatusError):
            client.list_contributors("org", "repo")


class TestListRepoCollaborators:
    @pytest.fixture
    def client(self) -> GitHubClient:
        c = GitHubClient(token="test-token", base_url="https://api.github.test")
        yield c
        c.close()

    def _url(self, page: int) -> str:
        return (
            "https://api.github.test/repos/apache/spark/collaborators"
            f"?affiliation=all&permission=push&per_page=100&page={page}"
        )

    def test_paginates_until_a_short_page(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        httpx_mock.add_response(url=self._url(1), json=[{"login": f"user{i}"} for i in range(100)])
        httpx_mock.add_response(url=self._url(2), json=[{"login": "holdenk"}, {"id": 3}])
        logins = client.list_repo_collaborators("apache", "spark")
        assert len(logins) == 101
        assert logins[-1] == "holdenk"

    def test_403_propagates(self, httpx_mock: HTTPXMock, client: GitHubClient) -> None:
        httpx_mock.add_response(url=self._url(1), status_code=403)
        with pytest.raises(httpx.HTTPStatusError):
            client.list_repo_collaborators("apache", "spark")

    def test_team_members(self, httpx_mock: HTTPXMock, client: GitHubClient) -> None:
        httpx_mock.add_response(
            url="https://api.github.test/orgs/apache/teams/spark-committers/members?per_page=100&page=1",
            json=[{"login": "holdenk"}, {"login": "cloud-fan"}],
        )
        assert client.list_team_members("apache", "spark-committers") == ["holdenk", "cloud-fan"]


class TestListPullRequestsAuthFallback:
    """list_pull_requests falls back to scrape on 401/403 and logs suggestions."""

    @pytest.fixture
    def client(self) -> GitHubClient:
        c = GitHubClient(token="bad-token", base_url="https://api.github.test")
        yield c
        c.close()

    def test_401_logs_suggestions(
        self, httpx_mock: HTTPXMock, client: GitHubClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        html = (_FIXTURES / "pulls_listing_scrape.html").read_text()
        httpx_mock.add_response(
            url="https://api.github.test/repos/apache/spark/pulls?state=open&per_page=100&page=1",
            status_code=401,
        )
        httpx_mock.add_response(
            url="https://github.com/apache/spark/issues?q=is%3Aopen+is%3Apr",
            text=html,
        )
        import logging

        with caplog.at_level(logging.ERROR, logger="franktheunicorn.backends.github"):
            client.list_pull_requests("apache", "spark")

        combined = " ".join(caplog.messages)
        assert "401" in combined
        assert "GITHUB_TOKEN" in combined
        assert "repo" in combined.lower()

    def test_401_hints_at_frank_github_token_when_neither_set(
        self,
        httpx_mock: HTTPXMock,
        client: GitHubClient,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("FRANK_GITHUB_TOKEN", raising=False)
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        html = (_FIXTURES / "pulls_listing_scrape.html").read_text()
        httpx_mock.add_response(
            url="https://api.github.test/repos/apache/spark/pulls?state=open&per_page=100&page=1",
            status_code=401,
        )
        httpx_mock.add_response(
            url="https://github.com/apache/spark/issues?q=is%3Aopen+is%3Apr",
            text=html,
        )
        import logging

        with caplog.at_level(logging.ERROR, logger="franktheunicorn.backends.github"):
            client.list_pull_requests("apache", "spark")

        combined = " ".join(caplog.messages)
        assert "FRANK_GITHUB_TOKEN is not set or is empty" in combined

    def test_401_hints_at_mismatch_when_only_generic_token_set(
        self,
        httpx_mock: HTTPXMock,
        client: GitHubClient,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("FRANK_GITHUB_TOKEN", raising=False)
        monkeypatch.setenv("GITHUB_TOKEN", "ghp_something")
        html = (_FIXTURES / "pulls_listing_scrape.html").read_text()
        httpx_mock.add_response(
            url="https://api.github.test/repos/apache/spark/pulls?state=open&per_page=100&page=1",
            status_code=401,
        )
        httpx_mock.add_response(
            url="https://github.com/apache/spark/issues?q=is%3Aopen+is%3Apr",
            text=html,
        )
        import logging

        with caplog.at_level(logging.ERROR, logger="franktheunicorn.backends.github"):
            client.list_pull_requests("apache", "spark")

        combined = " ".join(caplog.messages)
        assert "FRANK_GITHUB_TOKEN is not set, but GITHUB_TOKEN is" in combined
        assert "GITHUB_TOKEN is ignored" in combined

    def test_401_says_rejected_when_frank_token_set(
        self,
        httpx_mock: HTTPXMock,
        client: GitHubClient,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("FRANK_GITHUB_TOKEN", "bad-token")
        html = (_FIXTURES / "pulls_listing_scrape.html").read_text()
        httpx_mock.add_response(
            url="https://api.github.test/repos/apache/spark/pulls?state=open&per_page=100&page=1",
            status_code=401,
        )
        httpx_mock.add_response(
            url="https://github.com/apache/spark/issues?q=is%3Aopen+is%3Apr",
            text=html,
        )
        import logging

        with caplog.at_level(logging.ERROR, logger="franktheunicorn.backends.github"):
            client.list_pull_requests("apache", "spark")

        combined = " ".join(caplog.messages)
        assert "FRANK_GITHUB_TOKEN is set but was rejected by GitHub" in combined

    def test_401_returns_scraped_prs(self, httpx_mock: HTTPXMock, client: GitHubClient) -> None:
        html = (_FIXTURES / "pulls_listing_scrape.html").read_text()
        httpx_mock.add_response(
            url="https://api.github.test/repos/apache/spark/pulls?state=open&per_page=100&page=1",
            status_code=401,
        )
        httpx_mock.add_response(
            url="https://github.com/apache/spark/issues?q=is%3Aopen+is%3Apr",
            text=html,
        )
        results = client.list_pull_requests("apache", "spark")
        assert len(results) == 2
        numbers = {r["number"] for r in results}
        assert numbers == {42, 99}
        for r in results:
            assert "title" in r
            assert "user" in r
            assert "html_url" in r

    def test_401_scrape_also_fails_returns_empty(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        httpx_mock.add_response(
            url="https://api.github.test/repos/apache/spark/pulls?state=open&per_page=100&page=1",
            status_code=401,
        )
        httpx_mock.add_response(
            url="https://github.com/apache/spark/issues?q=is%3Aopen+is%3Apr",
            status_code=503,
        )
        results = client.list_pull_requests("apache", "spark")
        assert results == []

    def test_403_logs_forbidden_and_falls_back(
        self, httpx_mock: HTTPXMock, client: GitHubClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        html = (_FIXTURES / "pulls_listing_scrape.html").read_text()
        httpx_mock.add_response(
            url="https://api.github.test/repos/apache/spark/pulls?state=open&per_page=100&page=1",
            status_code=403,
            headers={"X-OAuth-Scopes": "read:user"},
        )
        httpx_mock.add_response(
            url="https://github.com/apache/spark/issues?q=is%3Aopen+is%3Apr",
            text=html,
        )
        import logging

        with caplog.at_level(logging.ERROR, logger="franktheunicorn.backends.github"):
            results = client.list_pull_requests("apache", "spark")

        combined = " ".join(caplog.messages)
        assert "403" in combined
        assert "public_repo" in combined or "repo" in combined
        # Should include the granted scopes in the hint
        assert "read:user" in combined
        assert len(results) == 2

    def test_403_no_scope_header_still_logs(
        self, httpx_mock: HTTPXMock, client: GitHubClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        html = (_FIXTURES / "pulls_listing_scrape.html").read_text()
        httpx_mock.add_response(
            url="https://api.github.test/repos/apache/spark/pulls?state=open&per_page=100&page=1",
            status_code=403,
        )
        httpx_mock.add_response(
            url="https://github.com/apache/spark/issues?q=is%3Aopen+is%3Apr",
            text=html,
        )
        import logging

        with caplog.at_level(logging.ERROR, logger="franktheunicorn.backends.github"):
            results = client.list_pull_requests("apache", "spark")

        combined = " ".join(caplog.messages)
        assert "403" in combined
        # Fine-grained PAT note should appear
        assert "Pull requests" in combined
        assert len(results) == 2


class _RecordingLimiter:
    """Stand-in for GitHubRateLimiter that records the calls the client makes."""

    def __init__(self) -> None:
        self.acquires = 0
        self.header_updates: list[str | None] = []

    def acquire(self) -> None:
        self.acquires += 1

    def update_from_headers(self, headers: httpx.Headers) -> None:
        self.header_updates.append(headers.get("x-ratelimit-remaining"))

    def is_rate_limited(self) -> bool:
        return False


class TestRateLimiterWiring:
    """Reads pace through the limiter and feed quota headers back into it."""

    def test_get_acquires_and_reports_headers(self, httpx_mock: HTTPXMock) -> None:
        limiter = _RecordingLimiter()
        client = GitHubClient(
            token="t",
            base_url="https://api.github.test",
            rate_limiter=limiter,  # type: ignore[arg-type]
        )
        httpx_mock.add_response(
            json={"number": 42},
            headers={"x-ratelimit-remaining": "4321"},
        )
        client.get_pull_request("org", "repo", 42)
        client.close()

        assert limiter.acquires == 1
        assert limiter.header_updates == ["4321"]

    def test_paginated_listing_acquires_per_page(self, httpx_mock: HTTPXMock) -> None:
        limiter = _RecordingLimiter()
        client = GitHubClient(
            token="t",
            base_url="https://api.github.test",
            rate_limiter=limiter,  # type: ignore[arg-type]
        )
        httpx_mock.add_response(
            url="https://api.github.test/repos/apache/spark/pulls?state=open&per_page=100&page=1",
            json=[{"number": n} for n in range(100)],
            headers={"x-ratelimit-remaining": "900"},
        )
        httpx_mock.add_response(
            url="https://api.github.test/repos/apache/spark/pulls?state=open&per_page=100&page=2",
            json=[{"number": 100}],
            headers={"x-ratelimit-remaining": "899"},
        )
        client.list_pull_requests("apache", "spark")
        client.close()

        assert limiter.acquires == 2
        assert limiter.header_updates == ["900", "899"]

    def test_no_limiter_still_works(self, httpx_mock: HTTPXMock, client: GitHubClient) -> None:
        httpx_mock.add_response(json={"number": 42})
        assert client.get_pull_request("org", "repo", 42)["number"] == 42

    @pytest.fixture
    def client(self) -> GitHubClient:
        c = GitHubClient(token="t", base_url="https://api.github.test")
        yield c
        c.close()


class TestRateLimitDiagnosis:
    """An exhausted quota must not be reported as a broken token."""

    @pytest.fixture
    def client(self) -> GitHubClient:
        c = GitHubClient(token="good-token", base_url="https://api.github.test")
        yield c
        c.close()

    def _arrange_403(self, httpx_mock: HTTPXMock, headers: dict[str, str]) -> None:
        html = (_FIXTURES / "pulls_listing_scrape.html").read_text()
        httpx_mock.add_response(
            url="https://api.github.test/repos/apache/spark/pulls?state=open&per_page=100&page=1",
            status_code=403,
            headers=headers,
        )
        httpx_mock.add_response(
            url="https://github.com/apache/spark/issues?q=is%3Aopen+is%3Apr",
            text=html,
        )

    def test_exhausted_quota_says_rate_limit(
        self, httpx_mock: HTTPXMock, client: GitHubClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        import logging

        self._arrange_403(
            httpx_mock,
            {
                "x-ratelimit-remaining": "0",
                "x-ratelimit-limit": "5000",
                "x-ratelimit-reset": "1800000000",
            },
        )
        with caplog.at_level(logging.ERROR, logger="franktheunicorn.backends.github"):
            client.list_pull_requests("apache", "spark")

        combined = " ".join(caplog.messages)
        assert "throttling" in combined
        assert "not an auth failure" in combined
        # The token advice must not appear — that's the misdiagnosis.
        assert "public_repo" not in combined

    def test_secondary_rate_limit_is_not_reported_as_auth(
        self, httpx_mock: HTTPXMock, client: GitHubClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Secondary limits keep the quota headers non-zero and say so in the body.

        Trusting x-ratelimit-remaining alone reports every secondary throttle
        as a broken token.
        """
        import logging

        html = (_FIXTURES / "pulls_listing_scrape.html").read_text()
        httpx_mock.add_response(
            url="https://api.github.test/repos/apache/spark/pulls?state=open&per_page=100&page=1",
            status_code=403,
            headers={
                "x-ratelimit-remaining": "4998",
                "x-ratelimit-limit": "5000",
                "retry-after": "60",
            },
            json={"message": "You have exceeded a secondary rate limit."},
        )
        httpx_mock.add_response(
            url="https://github.com/apache/spark/issues?q=is%3Aopen+is%3Apr", text=html
        )
        with caplog.at_level(logging.ERROR, logger="franktheunicorn.backends.github"):
            client.list_pull_requests("apache", "spark")

        combined = " ".join(caplog.messages)
        assert "throttling" in combined
        assert "retry after 60s" in combined
        assert "public_repo" not in combined

    def test_secondary_rate_limit_detected_from_body_alone(self) -> None:
        from franktheunicorn.backends.github import _is_rate_limit_response

        response = httpx.Response(
            403,
            headers={"x-ratelimit-remaining": "4998"},
            json={"message": "You have exceeded a secondary rate limit."},
        )
        assert _is_rate_limit_response(response) is True

    def test_quota_remaining_still_says_auth(
        self, httpx_mock: HTTPXMock, client: GitHubClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        import logging

        self._arrange_403(
            httpx_mock, {"x-ratelimit-remaining": "4999", "X-OAuth-Scopes": "read:user"}
        )
        with caplog.at_level(logging.ERROR, logger="franktheunicorn.backends.github"):
            client.list_pull_requests("apache", "spark")

        combined = " ".join(caplog.messages)
        assert "throttling" not in combined
        assert "403" in combined
        assert "read:user" in combined


class TestListPullRequestsViaScrape:
    """Unit tests for the standalone scrape helper."""

    def test_parses_pr_list_from_fixture(self, httpx_mock: HTTPXMock) -> None:
        html = (_FIXTURES / "pulls_listing_scrape.html").read_text()
        httpx_mock.add_response(
            url="https://github.com/apache/spark/issues?q=is%3Aopen+is%3Apr",
            text=html,
        )
        results = _list_pull_requests_via_scrape("apache", "spark")
        assert len(results) == 2
        pr42 = next(r for r in results if r["number"] == 42)
        assert pr42["title"] == "Fix flaky test in scheduler module"
        assert pr42["user"]["login"] == "alice-dev"
        assert pr42["state"] == "open"
        assert pr42["html_url"] == "https://github.com/apache/spark/pull/42"
        assert pr42["diff_url"] == "https://github.com/apache/spark/pull/42.diff"

    def test_empty_html_returns_empty_list(self, httpx_mock: HTTPXMock) -> None:
        httpx_mock.add_response(
            url="https://github.com/apache/spark/issues?q=is%3Aopen+is%3Apr",
            text="<html><body><p>No results</p></body></html>",
        )
        results = _list_pull_requests_via_scrape("apache", "spark")
        assert results == []

    def test_http_error_returns_empty_list(self, httpx_mock: HTTPXMock) -> None:
        httpx_mock.add_response(
            url="https://github.com/apache/spark/issues?q=is%3Aopen+is%3Apr",
            status_code=503,
        )
        results = _list_pull_requests_via_scrape("apache", "spark")
        assert results == []


class TestInferGitHubUsername:
    def test_returns_login_on_success(self, httpx_mock: HTTPXMock) -> None:
        httpx_mock.add_response(json={"login": "holdenk"})
        result = infer_github_username("test-token", base_url="https://api.github.test")
        assert result == "holdenk"

    def test_returns_empty_on_no_token(self) -> None:
        assert infer_github_username("") == ""

    def test_returns_empty_on_failure(self, httpx_mock: HTTPXMock) -> None:
        httpx_mock.add_response(status_code=401)
        result = infer_github_username("bad-token", base_url="https://api.github.test")
        assert result == ""


class TestPacing:
    """The limiter's brake is a blocking sleep: right for the worker, wrong for a view."""

    def test_worker_clients_pace(self, httpx_mock: HTTPXMock) -> None:
        limiter = _RecordingLimiter()
        client = GitHubClient(
            token="t",
            base_url="https://api.github.test",
            rate_limiter=limiter,  # type: ignore[arg-type]
        )
        httpx_mock.add_response(json={"number": 1})
        client.get_pull_request("o", "r", 1)
        client.close()

        assert limiter.acquires == 1

    def test_request_path_clients_track_but_do_not_wait(self, httpx_mock: HTTPXMock) -> None:
        limiter = _RecordingLimiter()
        client = GitHubClient(
            token="t",
            base_url="https://api.github.test",
            rate_limiter=limiter,  # type: ignore[arg-type]
            pace_requests=False,
        )
        httpx_mock.add_response(json={"number": 1}, headers={"x-ratelimit-remaining": "17"})
        client.get_pull_request("o", "r", 1)
        client.close()

        assert limiter.acquires == 0, "a view must not block on the rate-limit sleep"
        assert limiter.header_updates == ["17"], "quota tracking still happens"


class TestLimiterCaching:
    def test_same_path_returns_one_limiter(self, tmp_path: Path) -> None:
        from franktheunicorn.backends import _rate_limiter_for

        path = str(tmp_path / "buckets.sqlite")
        assert _rate_limiter_for(path) is _rate_limiter_for(path)

    def test_transient_failure_is_not_cached(self, tmp_path: Path) -> None:
        """An lru_cache here would leave the process unpaced until restart."""
        from unittest.mock import patch

        from franktheunicorn.backends import _rate_limiter_for

        path = str(tmp_path / "flaky.sqlite")
        with patch(
            "franktheunicorn.data_access.rate_limiter.GitHubRateLimiter",
            side_effect=RuntimeError("database is locked"),
        ):
            assert _rate_limiter_for(path) is None

        # The next call must try again rather than serve the remembered None.
        assert _rate_limiter_for(path) is not None


class TestMergeReadinessEndpoints:
    """Reviews, check runs + statuses, and conversation comments."""

    @pytest.fixture
    def client(self) -> GitHubClient:
        c = GitHubClient(token="test-token", base_url="https://api.github.test")
        yield c
        c.close()

    def test_list_pull_request_reviews_paginates(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        base = "https://api.github.test/repos/org/repo/pulls/7/reviews"
        httpx_mock.add_response(
            url=f"{base}?per_page=100&page=1",
            json=[{"id": i, "state": "COMMENTED"} for i in range(100)],
        )
        httpx_mock.add_response(
            url=f"{base}?per_page=100&page=2",
            json=[{"id": 100, "state": "APPROVED", "user": {"login": "bob"}}],
        )
        reviews = client.list_pull_request_reviews("org", "repo", 7)
        assert len(reviews) == 101
        assert reviews[-1]["user"]["login"] == "bob"

    def test_get_commit_checks_merges_runs_and_statuses(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        httpx_mock.add_response(
            url="https://api.github.test/repos/org/repo/commits/abc/check-runs?per_page=100&page=1",
            json={
                "check_runs": [
                    {
                        "name": "build",
                        "status": "completed",
                        "conclusion": "success",
                        "html_url": "https://gh/build",
                    },
                    {"name": "slow", "status": "in_progress", "conclusion": None},
                    {"status": "completed"},
                ]
            },
        )
        httpx_mock.add_response(
            url="https://api.github.test/repos/org/repo/commits/abc/status",
            json={
                "state": "failure",
                "statuses": [
                    {"context": "jenkins", "state": "error", "target_url": "https://j/1"},
                    {"context": "lint", "state": "pending"},
                    {"state": "success"},
                ],
            },
        )
        checks = client.get_commit_checks("org", "repo", "abc")
        assert checks == [
            {
                "name": "build",
                "status": "completed",
                "conclusion": "success",
                "url": "https://gh/build",
            },
            {"name": "slow", "status": "in_progress", "conclusion": "", "url": ""},
            {
                "name": "jenkins",
                "status": "completed",
                "conclusion": "failure",
                "url": "https://j/1",
            },
            {"name": "lint", "status": "queued", "conclusion": "", "url": ""},
        ]

    def test_get_commit_checks_paginates_runs(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        base = "https://api.github.test/repos/org/repo/commits/abc/check-runs"
        httpx_mock.add_response(
            url=f"{base}?per_page=100&page=1",
            json={
                "check_runs": [
                    {"name": f"c{i}", "status": "completed", "conclusion": "success"}
                    for i in range(100)
                ]
            },
        )
        httpx_mock.add_response(
            url=f"{base}?per_page=100&page=2",
            json={"check_runs": [{"name": "last", "status": "completed", "conclusion": "success"}]},
        )
        httpx_mock.add_response(
            url="https://api.github.test/repos/org/repo/commits/abc/status", json={"statuses": []}
        )
        checks = client.get_commit_checks("org", "repo", "abc")
        assert len(checks) == 101
        assert checks[-1]["name"] == "last"

    def test_get_commit_checks_past_the_cap_raises(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        """A failure on an unread page is still a failure: no partial green."""
        base = "https://api.github.test/repos/org/repo/commits/abc/check-runs"
        full_page = {
            "check_runs": [
                {"name": f"c{i}", "status": "completed", "conclusion": "success"}
                for i in range(100)
            ]
        }
        for page in range(1, 11):
            httpx_mock.add_response(url=f"{base}?per_page=100&page={page}", json=full_page)
        with pytest.raises(RuntimeError, match="more than 1000 check runs"):
            client.get_commit_checks("org", "repo", "abc")

    def test_check_outputs_add_an_actions_log_excerpt(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        """An Actions run's summary says nothing; the job log's error lines do."""
        httpx_mock.add_response(
            url="https://api.github.test/repos/org/repo/commits/abc/check-runs?per_page=100&page=1",
            json={
                "check_runs": [
                    {
                        "id": 11,
                        "name": "pyspark",
                        "conclusion": "failure",
                        "app": {"slug": "github-actions"},
                        "output": {"title": "Process completed with exit code 1"},
                    },
                    {
                        "id": 12,
                        "name": "other-app",
                        "conclusion": "failure",
                        "app": {"slug": "some-app"},
                        "output": {"summary": "lint failed"},
                    },
                    {"id": 13, "name": "ok", "conclusion": "success"},
                ]
            },
        )
        log = "\n".join(
            [f"2026-11-01T00:00:00.0000000Z setup line {i}" for i in range(200)]
            + ["2026-11-01T00:00:01.0000000Z AssertionError: 1 != 2"]
            + [f"filler {i}" for i in range(200)]
        )
        httpx_mock.add_response(
            url="https://api.github.test/repos/org/repo/actions/jobs/11/logs", text=log
        )
        outputs = client.get_commit_check_outputs("org", "repo", "abc")
        assert set(outputs) == {"pyspark", "other-app"}
        assert outputs["pyspark"].startswith("Process completed with exit code 1")
        assert "Log excerpt:" in outputs["pyspark"]
        assert "AssertionError: 1 != 2" in outputs["pyspark"]
        assert "2026-11-01T" not in outputs["pyspark"]  # timestamps stripped
        assert "setup line 3\n" not in outputs["pyspark"]  # far from any error
        assert outputs["other-app"] == "lint failed"  # not Actions: no log fetch

    def test_check_outputs_survive_a_missing_actions_log(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        httpx_mock.add_response(
            url="https://api.github.test/repos/org/repo/commits/abc/check-runs?per_page=100&page=1",
            json={
                "check_runs": [
                    {
                        "id": 11,
                        "name": "pyspark",
                        "conclusion": "failure",
                        "app": {"slug": "github-actions"},
                        "output": {"title": "exit code 1"},
                    }
                ]
            },
        )
        httpx_mock.add_response(
            url="https://api.github.test/repos/org/repo/actions/jobs/11/logs", status_code=410
        )
        assert client.get_commit_check_outputs("org", "repo", "abc") == {"pyspark": "exit code 1"}

    def test_create_issue_comment(self, httpx_mock: HTTPXMock, client: GitHubClient) -> None:
        httpx_mock.add_response(
            url="https://api.github.test/repos/org/repo/issues/7/comments",
            method="POST",
            json={"id": 55, "body": "please rebase"},
        )
        result = client.create_issue_comment("org", "repo", 7, "please rebase")
        assert result["id"] == 55
        import json as _json

        sent = _json.loads(httpx_mock.get_requests()[-1].content)
        assert sent == {"body": "please rebase"}

    def test_delete_issue_comment(self, httpx_mock: HTTPXMock, client: GitHubClient) -> None:
        httpx_mock.add_response(
            url="https://api.github.test/repos/org/repo/issues/comments/55",
            method="DELETE",
            status_code=204,
        )
        client.delete_issue_comment("org", "repo", 7, 55)


class TestCommitCheckFailures:
    """``get_commit_check_failures``: which job and step failed, and what its log said.

    The Spark shape is the one that matters: apache/spark carries a single
    ``Build`` check per PR that stands for a workflow run in the contributor's
    fork (``.github/workflows/update_build_status.js``), so the jobs and logs
    live in a different repository from the check.
    """

    API = "https://api.github.test"
    RUNS = f"{API}/repos/apache/spark/commits/abc/check-runs?per_page=100&page=1"
    STATUS = f"{API}/repos/apache/spark/commits/abc/status"
    FORK_JOBS = f"{API}/repos/newbie/spark/actions/runs/4242/jobs?filter=latest&per_page=100&page=1"

    @pytest.fixture
    def client(self, httpx_mock: HTTPXMock) -> GitHubClient:
        # Every failed job's annotations are read; these tests are about the
        # rest, so an empty list answers unless a test registers its own.
        httpx_mock.add_response(
            url=re.compile(r".*/check-runs/\d+/annotations\?per_page=50$"),
            json=[],
            is_optional=True,
            is_reusable=True,
        )
        c = GitHubClient(token="test-token", base_url=self.API)
        yield c
        c.close()

    def _annotations(self, owner: str, job_id: int) -> str:
        return f"{self.API}/repos/{owner}/spark/check-runs/{job_id}/annotations?per_page=30"

    def _build_check(self, conclusion: str = "failure", **output: str) -> dict[str, object]:
        return {
            "id": 900,
            "name": "Build",
            "conclusion": conclusion,
            "app": {"slug": "github-actions"},
            "html_url": "https://github.com/apache/spark/runs/900",
            "details_url": "https://github.com/newbie/spark/actions/runs/4242",
            "output": {
                "title": "Test results",
                "summary": "[See test results](https://github.com/newbie/spark/actions/runs/4242)",
                "text": '{"owner":"newbie","repo":"spark","run_id":4242}',
                **output,
            },
        }

    def test_a_mirrored_build_check_is_expanded_into_the_fork_runs_failed_jobs(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        httpx_mock.add_response(url=self.RUNS, json={"check_runs": [self._build_check()]})
        httpx_mock.add_response(
            url=self.FORK_JOBS,
            json={
                "jobs": [
                    {"id": 1, "name": "Run / Check changes", "conclusion": "success"},
                    {
                        "id": 2,
                        "name": "Run / Linters, licenses, and dependencies",
                        "conclusion": "failure",
                        "html_url": "https://github.com/newbie/spark/actions/runs/4242/job/2",
                        "steps": [
                            {"name": "License test", "conclusion": "success"},
                            {"name": "Scala linter", "conclusion": "failure"},
                            {"name": "Java linter", "conclusion": "skipped"},
                        ],
                    },
                    {"id": 3, "name": "Run / Build modules: sql", "conclusion": "cancelled"},
                ]
            },
        )
        httpx_mock.add_response(
            url=f"{self.API}/repos/newbie/spark/actions/jobs/2/logs",
            text="2026-11-01T00:00:00.0000000Z [error] Foo.scala:9: line is too long",
        )
        httpx_mock.add_response(url=self._annotations("newbie", 2), json=[])
        httpx_mock.add_response(url=self.STATUS, json={"statuses": []})

        failures = client.get_commit_check_failures("apache", "spark", "abc")
        assert failures == [
            {
                "check": "Build",
                "job": "Run / Linters, licenses, and dependencies",
                "step": "Scala linter",
                "conclusion": "failure",
                "url": "https://github.com/newbie/spark/actions/runs/4242/job/2",
                "title": "Test results",
                "summary": "[See test results](https://github.com/newbie/spark/actions/runs/4242)",
                "log": "[error] Foo.scala:9: line is too long",
                "linked_run": "newbie/spark#4242",
                "annotations": "",
                "tests": [],
                "reporter": False,
            }
        ]
        # The check run's own id is not a job id in apache/spark: no log is
        # asked for there (httpx_mock would fail the test on an unmocked URL).

    def test_setup_guidance_has_no_run_behind_it_to_read(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        check = {
            "id": 901,
            "name": "Build",
            "conclusion": "action_required",
            "app": {"slug": "github-actions"},
            "html_url": "https://github.com/apache/spark/runs/901",
            "output": {"title": "PR build setup requires attention", "summary": "Enable Actions"},
        }
        httpx_mock.add_response(url=self.RUNS, json={"check_runs": [check]})
        httpx_mock.add_response(url=self.STATUS, json={"statuses": []})
        failures = client.get_commit_check_failures("apache", "spark", "abc")
        assert len(failures) == 1
        assert failures[0]["conclusion"] == "action_required"
        assert failures[0]["title"] == "PR build setup requires attention"
        assert failures[0]["job"] == "" and failures[0]["log"] == ""

    def test_an_unreadable_fork_run_falls_back_to_the_check_by_name(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        httpx_mock.add_response(url=self.RUNS, json={"check_runs": [self._build_check()]})
        httpx_mock.add_response(url=self.FORK_JOBS, status_code=404)
        httpx_mock.add_response(url=self.STATUS, json={"statuses": []})
        failures = client.get_commit_check_failures("apache", "spark", "abc")
        assert [(f["check"], f["job"], f["linked_run"]) for f in failures] == [
            ("Build", "", "newbie/spark#4242")
        ]

    def test_a_run_that_was_only_cancelled_reports_its_cancelled_jobs(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        httpx_mock.add_response(
            url=self.RUNS, json={"check_runs": [self._build_check("cancelled")]}
        )
        httpx_mock.add_response(
            url=self.FORK_JOBS,
            json={
                "jobs": [{"id": 3, "name": "Run / Build modules: sql", "conclusion": "cancelled"}]
            },
        )
        # A cancelled job's log only says it was cancelled: no request for it.
        httpx_mock.add_response(url=self._annotations("newbie", 3), json=[])
        httpx_mock.add_response(url=self.STATUS, json={"statuses": []})
        failures = client.get_commit_check_failures("apache", "spark", "abc")
        assert [(f["job"], f["conclusion"], f["log"]) for f in failures] == [
            ("Run / Build modules: sql", "cancelled", "")
        ]

    def test_an_ordinary_actions_check_is_its_own_job(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        """Same-repo checks: the check run id is the job id; no fork to follow."""
        httpx_mock.add_response(
            url=f"{self.API}/repos/org/repo/commits/abc/check-runs?per_page=100&page=1",
            json={
                "check_runs": [
                    {
                        "id": 11,
                        "name": "lint",
                        "conclusion": "failure",
                        "app": {"slug": "github-actions"},
                        "html_url": "https://github.com/org/repo/actions/runs/5/job/11",
                        "details_url": "https://github.com/org/repo/actions/runs/5/job/11",
                        "output": {"title": "Process completed with exit code 1"},
                    },
                    {"id": 12, "name": "tests", "conclusion": "success"},
                    {
                        "id": 13,
                        "name": "coverage-bot",
                        "conclusion": "failure",
                        "app": {"slug": "codecov"},
                        "output": {"summary": "coverage dropped"},
                    },
                ]
            },
        )
        httpx_mock.add_response(
            url=f"{self.API}/repos/org/repo/actions/jobs/11/logs", text="E501 line too long"
        )
        httpx_mock.add_response(
            url=f"{self.API}/repos/org/repo/actions/runs/5/jobs?filter=latest&per_page=100&page=1",
            json={
                "jobs": [
                    {
                        "id": 11,
                        "name": "lint",
                        "conclusion": "failure",
                        "html_url": "https://github.com/org/repo/actions/runs/5/job/11",
                        "steps": [{"name": "Run ruff", "conclusion": "failure"}],
                    }
                ]
            },
        )
        httpx_mock.add_response(
            url=f"{self.API}/repos/org/repo/check-runs/11/annotations?per_page=30", json=[]
        )
        httpx_mock.add_response(
            url=f"{self.API}/repos/org/repo/commits/abc/status",
            json={
                "statuses": [
                    {
                        "context": "jenkins/pr",
                        "state": "failure",
                        "description": "Build failed",
                        "target_url": "https://ci.example/9",
                    },
                    {"context": "cla", "state": "success"},
                ]
            },
        )
        failures = client.get_commit_check_failures("org", "repo", "abc")
        assert [(f["check"], f["step"], f["log"], f["linked_run"]) for f in failures] == [
            ("lint", "Run ruff", "E501 line too long", "org/repo#5"),
            ("coverage-bot", "", "", ""),
            ("jenkins/pr", "", "", ""),
        ]
        assert failures[2]["summary"] == "Build failed"
        assert failures[2]["url"] == "https://ci.example/9"

    def test_unlistable_check_runs_raise_rather_than_read_as_nothing_failed(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        httpx_mock.add_response(url=self.RUNS, status_code=502)
        with pytest.raises(httpx.HTTPStatusError):
            client.get_commit_check_failures("apache", "spark", "abc")

    def test_unreadable_statuses_keep_the_check_runs(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        httpx_mock.add_response(
            url=self.RUNS,
            json={"check_runs": [{"id": 5, "name": "app-check", "conclusion": "timed_out"}]},
        )
        httpx_mock.add_response(url=self.STATUS, status_code=500)
        failures = client.get_commit_check_failures("apache", "spark", "abc")
        assert [(f["check"], f["conclusion"]) for f in failures] == [("app-check", "timed_out")]

    def _fork_job(self, job_id: int, name: str, step: str = "Run tests") -> dict[str, object]:
        return {
            "id": job_id,
            "name": name,
            "conclusion": "failure",
            "html_url": f"https://github.com/newbie/spark/actions/runs/4242/job/{job_id}",
            "steps": [{"name": step, "conclusion": "failure"}] if step else [],
        }

    def test_a_test_reporters_check_run_gives_the_failed_tests_and_costs_no_log(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        """Spark's ``Report test results`` lists among the run's jobs with no
        steps and no log; its annotations name every failed test of the run."""
        reporter = {
            "id": 77,
            "name": "Report test results",
            "conclusion": "failure",
            "html_url": "https://github.com/newbie/spark/runs/77",
            "steps": [],
        }
        older_attempt = {
            **reporter,
            "id": 70,
            "html_url": "https://github.com/newbie/spark/runs/70",
        }
        httpx_mock.add_response(url=self.RUNS, json={"check_runs": [self._build_check()]})
        httpx_mock.add_response(
            url=self.FORK_JOBS,
            json={
                "jobs": [older_attempt, self._fork_job(5, "Run / Build modules: core"), reporter]
            },
        )
        httpx_mock.add_response(url=f"{self.API}/repos/newbie/spark/actions/jobs/5/logs", text="")
        httpx_mock.add_response(url=self._annotations("newbie", 5), json=[])
        httpx_mock.add_response(
            url=self._annotations("newbie", 77),
            json=[
                {
                    "annotation_level": "failure",
                    "path": "org/apache/spark/storage/BlockManagerDecommissionUnitSuite",
                    "title": "BlockManagerDecommissionUnitSuite.SPARK-44126: handles it",
                    "message": "ArgumentsAreDifferent:\nArgument(s) are different! Wanted:\n...",
                },
                {
                    "annotation_level": "failure",
                    "path": "pyspark/ml/tests/connect/test_connect_tuning/CrossValidatorTestsOnConnect",
                    "title": "python/pyspark/ml/tests/connect/test_connect_tuning.py.test_copy",
                    "message": "module 'torch.jit' has no attribute 'script'",
                },
                {
                    # EnricoMi's shape: a warning, a dotted class path, and the
                    # message only names the report file; the reason is raw_details.
                    "annotation_level": "warning",
                    "path": "org.apache.spark.sql.RocksDBStateStoreIntegrationSuite",
                    "title": "bounded memory (org.apache.spark.sql.RocksDBStateStoreIntegrationSuite) failed",
                    "message": "test-results-sql/target/test-reports/TEST-x.xml [took 10s]",
                    "raw_details": "TestFailedDueToTimeoutException: 1 did not equal 0.\n"
                    "\tat org.scalatest.Retrying.retry(Retrying.scala:226)",
                },
                {"annotation_level": "notice", "path": ".github", "message": "6 tests failed"},
            ],
        )
        httpx_mock.add_response(url=self.STATUS, json={"statuses": []})

        failures = client.get_commit_check_failures("apache", "spark", "abc")
        assert [(f["job"], f["reporter"]) for f in failures] == [
            ("Run / Build modules: core", False),
            ("Report test results", True),
        ]
        report = failures[1]
        assert report["tests"] == [
            "BlockManagerDecommissionUnitSuite",
            "CrossValidatorTestsOnConnect",
            "RocksDBStateStoreIntegrationSuite",
        ]
        assert "1 did not equal 0" in report["annotations"]
        assert "test-reports" not in report["annotations"]
        assert "Retrying.scala" not in report["annotations"]  # stack frames left out
        assert "FAILED: BlockManagerDecommissionUnitSuite.SPARK-44126" in report["annotations"]
        assert "torch.jit" in report["annotations"]
        assert "6 tests failed" not in report["annotations"]  # a notice, not a failure
        assert report["log"] == ""  # never asked for: httpx_mock fails unmocked URLs

    def test_a_report_with_no_annotations_still_says_what_it_counted(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        reporter = {
            "id": 78,
            "name": "Report test results",
            "conclusion": "failure",
            "html_url": "https://github.com/newbie/spark/runs/78",
            "steps": [],
        }
        httpx_mock.add_response(url=self.RUNS, json={"check_runs": [self._build_check()]})
        httpx_mock.add_response(url=self.FORK_JOBS, json={"jobs": [reporter]})
        httpx_mock.add_response(url=self._annotations("newbie", 78), json=[])
        httpx_mock.add_response(
            url=f"{self.API}/repos/newbie/spark/check-runs/78",
            json={"output": {"title": "4 errors, 1 fail, 80 328 pass in 14h"}},
        )
        httpx_mock.add_response(url=self.STATUS, json={"statuses": []})
        (report,) = client.get_commit_check_failures("apache", "spark", "abc")
        assert report["reporter"] is True
        assert report["title"] == "4 errors, 1 fail, 80 328 pass in 14h"

    def test_a_dead_runners_reason_comes_from_the_jobs_annotations(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        httpx_mock.add_response(url=self.RUNS, json={"check_runs": [self._build_check()]})
        httpx_mock.add_response(
            url=self.FORK_JOBS, json={"jobs": [self._fork_job(6, "Run / Build modules: sql", "")]}
        )
        httpx_mock.add_response(
            url=f"{self.API}/repos/newbie/spark/actions/jobs/6/logs",
            text="[info] - some test (12 milliseconds)",
        )
        httpx_mock.add_response(
            url=self._annotations("newbie", 6),
            json=[
                {"annotation_level": "failure", "message": "Process completed with exit code 1."},
                {
                    "annotation_level": "failure",
                    "message": "The hosted runner lost communication with the server.",
                },
            ],
        )
        httpx_mock.add_response(url=self.STATUS, json={"statuses": []})
        (failure,) = client.get_commit_check_failures("apache", "spark", "abc")
        assert failure["annotations"] == "The hosted runner lost communication with the server."

    def test_a_job_that_is_also_its_own_check_run_is_reported_once(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        """A branch pushed to apache/spark itself: ``Build`` links to a run in
        apache/spark, and every job of that run is a check run on the commit too."""
        build = self._build_check(text='{"owner":"apache","repo":"spark","run_id":9}')
        job_check = {
            "id": 31,
            "name": "Run / Build modules: yarn",
            "conclusion": "failure",
            "app": {"slug": "github-actions"},
            "html_url": "https://github.com/apache/spark/actions/runs/9/job/31",
            "details_url": "https://github.com/apache/spark/actions/runs/9/job/31",
        }
        httpx_mock.add_response(url=self.RUNS, json={"check_runs": [job_check, build]})
        httpx_mock.add_response(
            url=f"{self.API}/repos/apache/spark/actions/runs/9/jobs?filter=latest&per_page=100&page=1",
            json={
                "jobs": [
                    {
                        "id": 31,
                        "name": "Run / Build modules: yarn",
                        "conclusion": "failure",
                        "html_url": "https://github.com/apache/spark/actions/runs/9/job/31",
                        "steps": [{"name": "Run tests", "conclusion": "failure"}],
                    },
                    # The mirror check itself, filed in its own run's suite.
                    {
                        "id": 900,
                        "name": "Build",
                        "conclusion": "failure",
                        "html_url": "https://github.com/apache/spark/runs/900",
                        "steps": [],
                    },
                ]
            },
        )
        httpx_mock.add_response(url=f"{self.API}/repos/apache/spark/actions/jobs/31/logs", text="")
        httpx_mock.add_response(
            url=f"{self.API}/repos/apache/spark/check-runs/31/annotations?per_page=30", json=[]
        )
        httpx_mock.add_response(url=self.STATUS, json={"statuses": []})
        failures = client.get_commit_check_failures("apache", "spark", "abc")
        assert [(f["job"], f["step"]) for f in failures] == [
            ("Run / Build modules: yarn", "Run tests")
        ]

    def test_the_log_budget_reaches_every_distinct_failed_step(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        """Eleven jobs dead at *Run tests* and one at *Scala linter*: the linter
        is a different story, and the first eight jobs alone would not tell it."""
        lint = "Run / Linters, licenses, and dependencies"
        jobs = [self._fork_job(100 + i, f"Run / Build modules: m{i}") for i in range(11)]
        jobs.append(self._fork_job(200, lint, "Scala linter"))
        httpx_mock.add_response(url=self.RUNS, json={"check_runs": [self._build_check()]})
        httpx_mock.add_response(url=self.FORK_JOBS, json={"jobs": jobs})
        for job in jobs:
            httpx_mock.add_response(url=self._annotations("newbie", int(job["id"])), json=[])
        logged = [100, 101, 102, 103, 104, 105, 106, 200]
        for job_id in logged:
            httpx_mock.add_response(
                url=f"{self.API}/repos/newbie/spark/actions/jobs/{job_id}/logs",
                text=f"[error] job {job_id}",
            )
        httpx_mock.add_response(url=self.STATUS, json={"statuses": []})
        failures = client.get_commit_check_failures("apache", "spark", "abc")
        assert len(failures) == 12
        by_job = {f["job"]: f["log"] for f in failures}
        assert by_job[lint] == "[error] job 200"
        assert sum(1 for log in by_job.values() if log) == 8

    def test_check_outputs_follow_the_fork_run_too(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        """The flake/real analysis read "Test results" for every Spark PR."""
        httpx_mock.add_response(url=self.RUNS, json={"check_runs": [self._build_check()]})
        httpx_mock.add_response(
            url=self.FORK_JOBS,
            json={"jobs": [{"id": 2, "name": "Run / Build modules: sql", "conclusion": "failure"}]},
        )
        httpx_mock.add_response(
            url=f"{self.API}/repos/newbie/spark/actions/jobs/2/logs",
            text="[info] - join *** FAILED ***",
        )
        outputs = client.get_commit_check_outputs("apache", "spark", "abc")
        assert set(outputs) == {"Build"}
        assert "Log excerpt (Run / Build modules: sql):" in outputs["Build"]
        assert "- join *** FAILED ***" in outputs["Build"]

    def test_a_stale_pending_mirror_reads_the_run_it_stands_for(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        pending = {**self._build_check(), "status": "in_progress", "conclusion": None}
        httpx_mock.add_response(url=self.RUNS, json={"check_runs": [pending]}, is_reusable=True)
        httpx_mock.add_response(
            url=f"{self.API}/repos/newbie/spark/actions/runs/4242",
            json={"status": "completed", "conclusion": "failure"},
            is_reusable=True,
        )
        httpx_mock.add_response(
            url=self.FORK_JOBS,
            json={"jobs": [{"id": 2, "name": "Run / Build modules: sql", "conclusion": "failure"}]},
        )
        httpx_mock.add_response(url=f"{self.API}/repos/newbie/spark/actions/jobs/2/logs", text="")
        httpx_mock.add_response(
            url=f"{self.API}/repos/newbie/spark/check-runs/2/annotations?per_page=30", json=[]
        )
        httpx_mock.add_response(url=self.STATUS, json={"statuses": []}, is_reusable=True)
        checks = client.get_commit_checks("apache", "spark", "abc")
        assert (checks[0]["status"], checks[0]["conclusion"]) == ("completed", "failure")
        failures = client.get_commit_check_failures("apache", "spark", "abc")
        assert [f["job"] for f in failures] == ["Run / Build modules: sql"]

    def test_a_pending_mirror_whose_run_is_still_going_stays_pending(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        pending = {**self._build_check(), "status": "in_progress", "conclusion": None}
        httpx_mock.add_response(url=self.RUNS, json={"check_runs": [pending]})
        httpx_mock.add_response(
            url=f"{self.API}/repos/newbie/spark/actions/runs/4242",
            json={"status": "in_progress", "conclusion": None},
        )
        httpx_mock.add_response(url=self.STATUS, json={"statuses": []})
        checks = client.get_commit_checks("apache", "spark", "abc")
        assert checks[0]["status"] == "in_progress"

    def test_update_branch(self, httpx_mock: HTTPXMock, client: GitHubClient) -> None:
        from franktheunicorn.backends.github import UpdateBranchError

        url = f"{self.API}/repos/apache/spark/pulls/7/update-branch"
        httpx_mock.add_response(
            url=url,
            method="PUT",
            status_code=202,
            json={"message": "Updating pull request branch."},
        )
        assert client.update_pull_request_branch("apache", "spark", 7, "abc") == (
            "Updating pull request branch."
        )
        sent = httpx_mock.get_requests()[-1]
        assert sent.read() == b'{"expected_head_sha":"abc"}'
        httpx_mock.add_response(
            url=url, method="PUT", status_code=422, json={"message": "merge conflict"}
        )
        with pytest.raises(UpdateBranchError, match="422: merge conflict"):
            client.update_pull_request_branch("apache", "spark", 7, "abc")

    def test_a_run_in_the_same_repo_is_not_a_linked_run(self) -> None:
        from franktheunicorn.backends.github import _first_failed_step, _linked_run

        same = {"details_url": "https://github.com/Apache/Spark/actions/runs/7/job/8"}
        assert _linked_run(same, "apache", "spark") is None
        fork = {"details_url": "https://github.com/newbie/spark/actions/runs/7"}
        assert _linked_run(fork, "apache", "spark") == ("newbie", "spark", 7)
        garbled = {"output": {"text": "{not json"}, "details_url": ""}
        assert _linked_run(garbled, "apache", "spark") is None
        assert _linked_run({"output": {"text": '{"run_id": "x"}'}}, "apache", "spark") is None
        assert _first_failed_step(None) == ""
        assert _first_failed_step([{"name": "a", "conclusion": "cancelled"}]) == "a"


class TestListPullRequestsPage:
    @pytest.fixture
    def client(self) -> GitHubClient:
        c = GitHubClient(token="test-token", base_url="https://api.github.test")
        yield c
        c.close()

    def test_asks_for_one_page_newest_created_first(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        httpx_mock.add_response(
            url=(
                "https://api.github.test/repos/apache/spark/pulls"
                "?state=closed&sort=created&direction=desc&per_page=100&page=3"
            ),
            json=[{"number": 7, "merged_at": None}],
        )
        result = client.list_pull_requests_page("apache", "spark", page=3)
        assert result == [{"number": 7, "merged_at": None}]

    def test_updated_sort_and_page_size_cap(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        httpx_mock.add_response(
            url=(
                "https://api.github.test/repos/apache/spark/pulls"
                "?state=closed&sort=updated&direction=desc&per_page=100&page=1"
            ),
            json=[],
        )
        assert client.list_pull_requests_page("apache", "spark", per_page=500, sort="updated") == []

    def test_auth_failure_raises_rather_than_scraping(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        httpx_mock.add_response(status_code=401, json={"message": "Bad credentials"})
        with pytest.raises(httpx.HTTPStatusError):
            client.list_pull_requests_page("apache", "spark")

    def test_base_default_is_not_implemented(self) -> None:
        from franktheunicorn.backends.mock import MockForgeClient

        with pytest.raises(NotImplementedError):
            MockForgeClient("/nonexistent").list_pull_requests_page("a", "b")


class TestForkSetupReads:
    """The reads (and the one write) behind the Fork Setup tab (review/fork_setup.py)."""

    API = "https://api.github.test"

    @pytest.fixture
    def client(self) -> GitHubClient:
        c = GitHubClient(token="test-token", base_url=self.API)
        yield c
        c.close()

    def test_runs_awaiting_approval_keeps_only_fork_runs(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        httpx_mock.add_response(
            url=(
                f"{self.API}/repos/apache/spark/actions/runs"
                "?status=action_required&per_page=100&head_sha=abc&page=1"
            ),
            json={
                "workflow_runs": [
                    {
                        "id": 11,
                        "name": "Labeler",
                        "path": ".github/workflows/labeler.yml@refs/pull/1/merge",
                        "event": "pull_request",
                        "head_sha": "abc",
                        "head_branch": "fix",
                        "conclusion": "action_required",
                        "head_repository": {"full_name": "newbie/spark"},
                        "html_url": "https://github.com/apache/spark/actions/runs/11",
                        "created_at": "2026-11-20T00:00:00Z",
                    },
                    # Upstream's own run: approval is a fork thing.
                    {
                        "id": 12,
                        "conclusion": "action_required",
                        "head_repository": {"full_name": "Apache/Spark"},
                    },
                    {"id": 13, "conclusion": "success", "head_repository": {"full_name": "x/y"}},
                    "junk",
                ]
            },
        )
        runs = client.list_runs_awaiting_approval("apache", "spark", head_sha="abc")
        assert runs == [
            {
                "id": 11,
                "name": "Labeler",
                "path": ".github/workflows/labeler.yml",
                "event": "pull_request",
                "head_sha": "abc",
                "head_branch": "fix",
                "head_repo": "newbie/spark",
                "url": "https://github.com/apache/spark/actions/runs/11",
                "created_at": "2026-11-20T00:00:00Z",
            }
        ]

    def test_runs_awaiting_approval_raises_when_unlisted(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        httpx_mock.add_response(status_code=500)
        with pytest.raises(httpx.HTTPStatusError):
            client.list_runs_awaiting_approval("apache", "spark")

    def test_approve_workflow_run(self, httpx_mock: HTTPXMock, client: GitHubClient) -> None:
        httpx_mock.add_response(
            method="POST",
            url=f"{self.API}/repos/apache/spark/actions/runs/11/approve",
            status_code=201,
        )
        client.approve_workflow_run("apache", "spark", 11)
        httpx_mock.add_response(
            method="POST",
            url=f"{self.API}/repos/apache/spark/actions/runs/12/approve",
            status_code=403,
        )
        with pytest.raises(httpx.HTTPStatusError):
            client.approve_workflow_run("apache", "spark", 12)

    def test_repo_workflows(self, httpx_mock: HTTPXMock, client: GitHubClient) -> None:
        httpx_mock.add_response(
            url=f"{self.API}/repos/newbie/spark/actions/workflows?per_page=100&page=1",
            json={
                "workflows": [
                    {
                        "path": ".github/workflows/build_main.yml",
                        "name": "Build",
                        "state": "disabled_fork",
                        "html_url": "https://github.com/newbie/spark/actions/workflows/build_main.yml",
                    },
                    {"name": "no path"},
                ]
            },
        )
        assert client.list_repo_workflows("newbie", "spark") == [
            {
                "path": ".github/workflows/build_main.yml",
                "name": "Build",
                "state": "disabled_fork",
                "url": "https://github.com/newbie/spark/actions/workflows/build_main.yml",
            }
        ]

    def test_repo_workflows_refused_is_none(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        httpx_mock.add_response(status_code=404)
        assert client.list_repo_workflows("newbie", "spark") is None

    def test_runs_for_commit(self, httpx_mock: HTTPXMock, client: GitHubClient) -> None:
        httpx_mock.add_response(
            url=f"{self.API}/repos/newbie/spark/actions/runs?head_sha=abc&per_page=100",
            json={
                "workflow_runs": [
                    {
                        "id": 7,
                        "name": "Build",
                        "path": ".github/workflows/build_main.yml",
                        "event": "push",
                        "status": "completed",
                        "conclusion": "skipped",
                        "head_branch": "fix",
                        "html_url": "https://github.com/newbie/spark/actions/runs/7",
                    },
                    {"name": "no id"},
                ]
            },
        )
        [run] = client.list_workflow_runs_for_commit("newbie", "spark", "abc")
        assert (run["id"], run["conclusion"], run["branch"]) == (7, "skipped", "fix")
        httpx_mock.add_response(
            url=f"{self.API}/repos/newbie/gone/actions/runs?head_sha=abc&per_page=100",
            status_code=404,
        )
        assert client.list_workflow_runs_for_commit("newbie", "gone", "abc") == []

    def test_file_exists(self, httpx_mock: HTTPXMock, client: GitHubClient) -> None:
        url = f"{self.API}/repos/newbie/spark/contents/.github/workflows/build_main.yml"
        httpx_mock.add_response(url=f"{url}?ref=abc", json={"name": "build_main.yml"})
        httpx_mock.add_response(url=f"{url}?ref=old", status_code=404)
        httpx_mock.add_response(url=f"{url}?ref=err", status_code=500)
        path = ".github/workflows/build_main.yml"
        assert client.file_exists("newbie", "spark", path, "abc") is True
        assert client.file_exists("newbie", "spark", path, "old") is False
        with pytest.raises(httpx.HTTPStatusError):
            client.file_exists("newbie", "spark", path, "err")

    def test_base_defaults_are_not_implemented(self) -> None:
        from franktheunicorn.backends.mock import MockForgeClient

        forge = MockForgeClient("/nonexistent")
        for call in (
            lambda: forge.list_runs_awaiting_approval("a", "b"),
            lambda: forge.approve_workflow_run("a", "b", 1),
            lambda: forge.list_repo_workflows("a", "b"),
            lambda: forge.list_workflow_runs_for_commit("a", "b", "s"),
            lambda: forge.file_exists("a", "b", "p", "r"),
            lambda: forge.list_branches("a", "b"),
            lambda: forge.list_branch_workflow_runs("a", "b", "master"),
            lambda: forge.get_workflow_run_failures("a", "b", 1),
            lambda: forge.compare_commits("a", "b", "x", "y"),
            lambda: forge.list_branch_commits("a", "b", "master"),
            lambda: forge.get_commit_files("a", "b", "s"),
        ):
            with pytest.raises(NotImplementedError):
                call()


class TestBranchCIReads:
    """The reads behind review/branch_ci.py: branches, their runs, a run's jobs, commits."""

    API = "https://api.github.test"

    @pytest.fixture
    def client(self) -> GitHubClient:
        c = GitHubClient(token="test-token", base_url=self.API)
        yield c
        c.close()

    def test_list_branches_pages_until_a_short_page(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        url = f"{self.API}/repos/apache/spark/branches?per_page=100"
        httpx_mock.add_response(
            url=f"{url}&page=1",
            json=[{"name": f"b{i}", "commit": {"sha": f"s{i}"}} for i in range(100)],
        )
        httpx_mock.add_response(
            url=f"{url}&page=2",
            json=[{"name": "branch-3.5", "commit": {"sha": "abc"}}, {"bogus": True}, "x"],
        )
        branches = client.list_branches("apache", "spark")
        assert len(branches) == 101
        assert branches[-1] == {"name": "branch-3.5", "sha": "abc"}

    def test_list_branch_workflow_runs_keeps_only_that_branch(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        httpx_mock.add_response(
            url=(
                f"{self.API}/repos/apache/spark/actions/runs?branch=master&status=completed"
                "&exclude_pull_requests=true&per_page=50"
            ),
            json={
                "workflow_runs": [
                    {
                        "id": 7,
                        "workflow_id": 11,
                        "name": "Build (branch-3.5, Scala 2.13, Hadoop 3, JDK 8)",
                        "path": ".github/workflows/build_branch35.yml@refs/heads/master",
                        "event": "schedule",
                        "conclusion": "failure",
                        "head_sha": "abc",
                        "head_branch": "master",
                        "html_url": "https://github.com/apache/spark/actions/runs/7",
                        "created_at": "2026-12-01T00:00:00Z",
                        "run_attempt": 2,
                    },
                    {"id": 8, "head_branch": "SPARK-1-fix"},
                    {"id": "not-an-int", "head_branch": "master"},
                ]
            },
        )
        runs = client.list_branch_workflow_runs("apache", "spark", "master", limit=50)
        assert runs == [
            {
                "id": 7,
                "workflow_id": 11,
                "name": "Build (branch-3.5, Scala 2.13, Hadoop 3, JDK 8)",
                "path": ".github/workflows/build_branch35.yml",
                "event": "schedule",
                "conclusion": "failure",
                "head_sha": "abc",
                "head_branch": "master",
                "url": "https://github.com/apache/spark/actions/runs/7",
                "created_at": "2026-12-01T00:00:00Z",
                "run_attempt": 2,
            }
        ]

    def test_get_workflow_run_failures_reads_jobs_and_logs_in_the_repo_itself(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        httpx_mock.add_response(
            url=f"{self.API}/repos/apache/spark/actions/runs/7",
            json={"name": "Build", "html_url": "https://github.com/apache/spark/actions/runs/7"},
        )
        httpx_mock.add_response(
            url=f"{self.API}/repos/apache/spark/actions/runs/7/jobs?filter=latest&per_page=100&page=1",
            json={
                "jobs": [
                    {"id": 1, "name": "Run / Check changes", "conclusion": "success"},
                    {
                        "id": 2,
                        "name": "Run / Build modules: sql - slow tests",
                        "conclusion": "failure",
                        "html_url": "https://github.com/apache/spark/actions/runs/7/job/2",
                        "steps": [{"name": "Run tests", "conclusion": "failure"}],
                    },
                ]
            },
        )
        httpx_mock.add_response(
            url=f"{self.API}/repos/apache/spark/actions/jobs/2/logs",
            text="2026-12-01T00:00:00.0000000Z [info] - FooSuite *** FAILED ***",
        )
        httpx_mock.add_response(
            url=f"{self.API}/repos/apache/spark/check-runs/2/annotations?per_page=30", json=[]
        )
        failures = client.get_workflow_run_failures("apache", "spark", 7)
        assert len(failures) == 1
        failure = failures[0]
        assert failure["check"] == "Build"
        assert failure["job"] == "Run / Build modules: sql - slow tests"
        assert failure["step"] == "Run tests"
        assert failure["url"] == "https://github.com/apache/spark/actions/runs/7/job/2"
        assert failure["linked_run"] == "apache/spark#7"
        assert "FooSuite" in failure["log"]

    def _commit(self, sha: str, message: str, **extra: object) -> dict[str, object]:
        return {
            "sha": sha,
            "html_url": f"https://github.com/apache/spark/commit/{sha}",
            "commit": {
                "message": message,
                "author": {"name": "Committer Name", "date": "2026-12-01T00:00:00Z"},
                "committer": {"date": "2026-12-01T01:00:00Z"},
            },
            **extra,
        }

    def test_compare_commits_oldest_first_with_login_or_name(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        httpx_mock.add_response(
            url=f"{self.API}/repos/apache/spark/compare/good...bad?per_page=100",
            json={
                "commits": [
                    self._commit("c1", "[SPARK-1] One\n\nbody", author={"login": "alice"}),
                    self._commit("c2", "[SPARK-2] Two", author=None),
                    {"sha": ""},
                ]
            },
        )
        commits = client.compare_commits("apache", "spark", "good", "bad")
        assert commits == [
            {
                "sha": "c1",
                "title": "[SPARK-1] One",
                "author": "alice",
                "url": "https://github.com/apache/spark/commit/c1",
                "committed_at": "2026-12-01T01:00:00Z",
            },
            {
                "sha": "c2",
                "title": "[SPARK-2] Two",
                "author": "Committer Name",
                "url": "https://github.com/apache/spark/commit/c2",
                "committed_at": "2026-12-01T01:00:00Z",
            },
        ]

    def test_list_branch_commits_sends_the_window_in_utc(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        from datetime import UTC, datetime, timedelta, timezone

        httpx_mock.add_response(
            url=(
                f"{self.API}/repos/apache/spark/commits?sha=branch-3.5&per_page=5"
                "&since=2026-12-01T00%3A00%3A00Z&until=2026-12-02T00%3A00%3A00Z"
            ),
            json=[self._commit("c1", "One")],
        )
        pacific = timezone(timedelta(hours=-8))
        commits = client.list_branch_commits(
            "apache",
            "spark",
            "branch-3.5",
            since=datetime(2026, 12, 1, tzinfo=UTC),
            until=datetime(2026, 12, 1, 16, tzinfo=pacific),
            limit=5,
        )
        assert [c["sha"] for c in commits] == ["c1"]

    def test_get_commit_files(self, httpx_mock: HTTPXMock, client: GitHubClient) -> None:
        httpx_mock.add_response(
            url=f"{self.API}/repos/apache/spark/commits/c1",
            json={"files": [{"filename": "sql/core/Foo.scala"}, {"status": "removed"}]},
        )
        assert client.get_commit_files("apache", "spark", "c1") == ["sql/core/Foo.scala"]
