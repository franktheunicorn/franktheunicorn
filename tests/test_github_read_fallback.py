"""A repo the polling token can't read is read with the posting token."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
from pytest_httpx import HTTPXMock

from franktheunicorn.backends import git_auth
from franktheunicorn.backends.github import GitHubClient, _repo_key

BASE = "https://api.github.test"
PRIVATE = f"{BASE}/repos/holdenk/private-poc"


@pytest.fixture(autouse=True)
def _clean_git_env() -> Iterator[None]:
    git_auth._reset_for_tests()
    yield
    git_auth._reset_for_tests()


@pytest.fixture
def client() -> Iterator[GitHubClient]:
    c = GitHubClient(token="poll", base_url=BASE, fallback_token="post")
    yield c
    c.close()


def _auth(httpx_mock: HTTPXMock) -> list[tuple[str, str]]:
    return [
        (str(r.url).removeprefix(BASE), r.headers.get("Authorization", ""))
        for r in httpx_mock.get_requests()
    ]


class TestRepoKey:
    @pytest.mark.parametrize(
        ("url", "key"),
        [
            ("/repos/Apache/Spark/pulls/7", "apache/spark"),
            ("/repos/o/r", "o/r"),
            ("https://api.github.com/repos/o/r/pulls?page=2", "o/r"),
            ("https://ghe.example/api/v3/repos/o/r/commits/abc", "o/r"),
            ("/search/issues", ""),
            ("/user", ""),
        ],
    )
    def test_repo_key(self, url: str, key: str) -> None:
        assert _repo_key(url) == key


class TestReadFallback:
    def test_a_private_repo_is_read_with_the_posting_token(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        httpx_mock.add_response(
            url=f"{PRIVATE}/pulls/1",
            status_code=404,
            match_headers={"Authorization": "Bearer poll"},
        )
        httpx_mock.add_response(
            url=PRIVATE, status_code=404, match_headers={"Authorization": "Bearer poll"}
        )
        httpx_mock.add_response(
            url=PRIVATE, json={"private": True}, match_headers={"Authorization": "Bearer post"}
        )
        httpx_mock.add_response(
            url=f"{PRIVATE}/pulls/1",
            json={"number": 1},
            match_headers={"Authorization": "Bearer post"},
            is_reusable=True,
        )

        assert client.get_pull_request("holdenk", "private-poc", 1) == {"number": 1}
        # Decided once: the second read goes straight to the posting token.
        assert client.get_pull_request("holdenk", "private-poc", 1) == {"number": 1}
        assert _auth(httpx_mock) == [
            ("/repos/holdenk/private-poc/pulls/1", "Bearer poll"),
            ("/repos/holdenk/private-poc", "Bearer poll"),
            ("/repos/holdenk/private-poc", "Bearer post"),
            ("/repos/holdenk/private-poc/pulls/1", "Bearer post"),
            ("/repos/holdenk/private-poc/pulls/1", "Bearer post"),
        ]

    def test_git_is_told_to_authenticate_to_that_repo_only(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        httpx_mock.add_response(url=f"{PRIVATE}/pulls/1", status_code=404)
        httpx_mock.add_response(
            url=PRIVATE, status_code=404, match_headers={"Authorization": "Bearer poll"}
        )
        httpx_mock.add_response(
            url=PRIVATE, json={}, match_headers={"Authorization": "Bearer post"}
        )
        httpx_mock.add_response(
            url=f"{PRIVATE}/pulls/1", json={}, match_headers={"Authorization": "Bearer post"}
        )

        client.get_pull_request("holdenk", "private-poc", 1)

        assert git_auth.registered_repos() == ["https://github.test/holdenk/private-poc"]

    def test_a_missing_file_in_a_readable_repo_stays_a_404(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        """The refusal can be the resource's own. A repo the polling token reads
        keeps the polling token, and is asked about once."""
        httpx_mock.add_response(
            url=f"{BASE}/repos/o/r/contents/missing?ref=main", status_code=404, is_reusable=True
        )
        httpx_mock.add_response(url=f"{BASE}/repos/o/r", json={})

        assert client.file_exists("o", "r", "missing", "main") is False
        assert client.file_exists("o", "r", "missing", "main") is False
        assert all(auth == "Bearer poll" for _, auth in _auth(httpx_mock))
        assert [u for u, _ in _auth(httpx_mock)].count("/repos/o/r") == 1
        assert git_auth.registered_repos() == []

    def test_a_rate_limit_is_not_a_permission_problem(
        self, httpx_mock: HTTPXMock, client: GitHubClient
    ) -> None:
        httpx_mock.add_response(
            url=f"{PRIVATE}/pulls/1",
            status_code=403,
            headers={"x-ratelimit-remaining": "0"},
        )

        with pytest.raises(Exception):  # noqa: B017 — raise_for_status's own error
            client.get_pull_request("holdenk", "private-poc", 1)
        assert len(httpx_mock.get_requests()) == 1

    def test_neither_token_reading_it_is_said_once_and_not_reprobed(
        self, httpx_mock: HTTPXMock, client: GitHubClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        httpx_mock.add_response(url=f"{PRIVATE}/pulls/1", status_code=404, is_reusable=True)
        httpx_mock.add_response(url=PRIVATE, status_code=404, is_reusable=True)

        for _ in range(2):
            with pytest.raises(Exception):  # noqa: B017
                client.get_pull_request("holdenk", "private-poc", 1)

        assert [u for u, _ in _auth(httpx_mock)].count("/repos/holdenk/private-poc") == 2
        assert "neither the polling token" in caplog.text

    def test_no_fallback_token_means_no_probe(self, httpx_mock: HTTPXMock) -> None:
        c = GitHubClient(token="poll", base_url=BASE)
        httpx_mock.add_response(url=f"{PRIVATE}/pulls/1", status_code=404)
        with pytest.raises(Exception):  # noqa: B017
            c.get_pull_request("holdenk", "private-poc", 1)
        c.close()
        assert len(httpx_mock.get_requests()) == 1

    def test_the_same_token_twice_is_no_fallback(self, httpx_mock: HTTPXMock) -> None:
        c = GitHubClient(token="same", base_url=BASE, fallback_token="same")
        httpx_mock.add_response(url=f"{PRIVATE}/pulls/1", status_code=404)
        with pytest.raises(Exception):  # noqa: B017
            c.get_pull_request("holdenk", "private-poc", 1)
        c.close()
        assert len(httpx_mock.get_requests()) == 1


class TestMakeClient:
    def test_a_polling_client_falls_back_to_the_post_token(self) -> None:
        from franktheunicorn.backends import make_client
        from franktheunicorn.config.models import ForgeRegistryEntry

        entry = ForgeRegistryEntry(
            name="github", type="github", base_url=BASE, token="poll", post_token="post"
        )
        polling = make_client(entry)
        posting = make_client(entry, for_posting=True)
        assert isinstance(polling, GitHubClient) and isinstance(posting, GitHubClient)
        assert polling._fallback_token == "post"
        assert posting._fallback_token == ""
        polling.close()
        posting.close()


class TestGitAuth:
    def test_git_host_for_api(self) -> None:
        assert git_auth.git_host_for_api("https://api.github.com") == "https://github.com"
        assert git_auth.git_host_for_api("https://ghe.example/api/v3") == "https://ghe.example"

    def test_entries_survive_an_operators_own_git_config_count(self) -> None:
        os.environ["GIT_CONFIG_COUNT"] = "1"
        os.environ["GIT_CONFIG_KEY_0"] = "user.name"
        os.environ["GIT_CONFIG_VALUE_0"] = "someone"
        try:
            git_auth.register_repo_token("https://github.com", "o", "r", "tok")
            git_auth.register_repo_token("https://github.com", "o", "r", "tok")  # idempotent
            assert os.environ["GIT_CONFIG_COUNT"] == "3"
            assert os.environ["GIT_CONFIG_KEY_0"] == "user.name"
            assert os.environ["GIT_CONFIG_KEY_1"] == "http.https://github.com/o/r.extraheader"
            assert os.environ["GIT_CONFIG_KEY_2"] == "http.https://github.com/o/r.git.extraheader"
        finally:
            git_auth._reset_for_tests()
            assert os.environ.get("GIT_CONFIG_COUNT") == "1"
            for k in ("GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0"):
                os.environ.pop(k, None)

    def test_git_sends_the_header_to_that_repo_and_no_other(self, tmp_path: Path) -> None:
        """What git itself makes of the environment, not just what we wrote.

        Run outside any checkout, with no global or system config: on CI,
        actions/checkout writes its own github.com extraheader into the
        checkout's .git/config, which would answer for every URL.
        """
        git_auth.register_repo_token("https://github.com", "o", "r", "tok")
        env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")

        def header_for(url: str) -> str:
            result = subprocess.run(
                ["git", "config", "--get-urlmatch", "http.extraheader", url],
                capture_output=True,
                text=True,
                check=False,
                cwd=tmp_path,
                env=env,
            )
            return result.stdout.strip()

        assert header_for("https://github.com/o/r.git").startswith("Authorization: Basic ")
        assert header_for("https://github.com/o/r").startswith("Authorization: Basic ")
        assert header_for("https://github.com/o/r-other.git") == ""
        assert header_for("https://github.com/apache/spark.git") == ""
