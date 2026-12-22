"""The suite-wide guards in the root ``conftest.py``.

They exist because tests reached the outside world without meaning to. One
got to the worker's clone step unstubbed: it cloned apache/spark over the
network on every run, and beside a live install it fetched and hard-reset the
clone the worker was using. Thirteen others sent HTTP requests or DNS lookups
to real services, and passed on whatever came back.
"""

from __future__ import annotations

import asyncio
import http.server
import logging
import os
import re
import socket
import subprocess
import sys
import threading
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from pathlib import Path

import httpcore
import httpx
import pytest
from django.conf import settings

from franktheunicorn.worker.commands import _ensure_fresh_repo

REPO = Path(__file__).resolve().parents[1]

#: What the network guard raises: ``pytest.fail``, a ``BaseException``.
Refused = pytest.fail.Exception

ExpectingRefusals = Callable[[], AbstractContextManager[list[str]]]


def _git(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=False, timeout=60
    )


class TestNoGitRemote:
    @pytest.mark.parametrize(
        "command",
        [
            ["ls-remote", "https://example.invalid/never.git"],
            ["clone", "https://example.invalid/never.git", "clone"],
            ["clone", "git@example.invalid:never/never.git", "clone"],
        ],
    )
    def test_git_refuses_a_remote(self, tmp_path: Path, command: list[str]) -> None:
        result = _git(*command, cwd=tmp_path)
        assert result.returncode != 0
        # Refused by git itself, before a name is resolved or a socket opened.
        assert "not allowed" in result.stderr
        assert not (tmp_path / "clone").exists()

    def test_a_repository_on_disk_still_clones_and_fetches(self, tmp_path: Path) -> None:
        # What the repo-manager, bisect and git-sweep tests rely on.
        assert _git("init", "--bare", "-q", "origin.git", cwd=tmp_path).returncode == 0
        cloned = _git("clone", "-q", str(tmp_path / "origin.git"), "clone", cwd=tmp_path)
        assert cloned.returncode == 0, cloned.stderr
        assert _git("fetch", "origin", cwd=tmp_path / "clone").returncode == 0


class TestClonesAreScratch:
    def test_the_repos_dir_is_not_the_installs(self) -> None:
        repos_dir = Path(settings.FRANK_REPOS_DIR)
        assert repos_dir.is_dir()
        assert Path(settings.DATA_DIR).resolve() not in repos_dir.resolve().parents

    def test_an_unstubbed_clone_step_gets_nothing_and_fails_at_once(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        # The call the force-run test used to make for real.
        with caplog.at_level(logging.WARNING, logger="franktheunicorn.worker.repo_manager"):
            assert _ensure_fresh_repo("apache", "spark") is None
        assert "git clone failed for apache/spark" in caplog.text
        assert "transport 'https' not allowed" in caplog.text
        assert not (Path(settings.FRANK_REPOS_DIR) / "apache" / "spark").exists()


def _ask(url: str) -> bytes:
    """GET *url* through a connection pool whose "internet" is a canned server.

    The pool is the real one, so the request passes the guard, but past the
    guard there is no socket: a host that is let through answers ``ok``, and
    nothing leaves the machine either way.
    """
    answer = httpcore.MockBackend([b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"])
    with httpcore.ConnectionPool(network_backend=answer) as pool:
        return pool.request("GET", url).content


class _Hello(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", "5")
        self.end_headers()
        self.wfile.write(b"hello")

    def log_message(self, format: str, *args: object) -> None:
        """Quiet: the default writes every request to stderr."""


@pytest.fixture
def local_server() -> Iterator[int]:
    """A real HTTP server on this machine. Yields its port."""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Hello)
    thread = threading.Thread(target=server.serve_forever, name="local-server", daemon=True)
    thread.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


class TestNoNetwork:
    """Every client is stopped at the call, before anything leaves the machine.

    ``example.invalid`` cannot resolve (RFC 6761) and 192.0.2.0/24 and
    2001:db8::/32 are reserved for documentation, so even a guard that failed
    to stop one of these would reach nobody.
    """

    def test_an_http_client_is_refused_and_told_what_to_do(
        self, expecting_refusals: ExpectingRefusals
    ) -> None:
        with expecting_refusals() as refused, pytest.raises(Refused) as failure:
            httpx.get("https://example.invalid/v1/models?key=sk-not-for-the-log")

        assert refused == ["GET https://example.invalid/v1/models"]
        message = str(failure.value)
        # The destination is on the first line: that is the one a summary shows.
        assert message.splitlines()[0] == (
            "This test tried to use the network: GET https://example.invalid/v1/models"
        )
        assert "sk-not-for-the-log" not in message
        assert "httpx_mock" in message
        assert "conftest.py" in message

    def test_an_async_http_client_is_refused(self, expecting_refusals: ExpectingRefusals) -> None:
        async def post() -> None:
            async with httpx.AsyncClient() as client:
                await client.post("https://example.invalid/v1/messages")

        with expecting_refusals() as refused, pytest.raises(Refused):
            asyncio.run(post())
        assert refused == ["POST https://example.invalid/v1/messages"]

    def test_the_refusal_is_not_an_exception_a_fallback_can_swallow(
        self, expecting_refusals: ExpectingRefusals
    ) -> None:
        # The shape of the code that hid all of this: a failed request is "nothing found".
        def nothing_found_on_error() -> str:
            try:
                return httpx.get("https://example.invalid/publicjson").text
            except Exception:
                return ""

        with expecting_refusals() as refused, pytest.raises(Refused):
            nothing_found_on_error()
        assert refused == ["GET https://example.invalid/publicjson"]

    def test_requests_is_refused(self, expecting_refusals: ExpectingRefusals) -> None:
        # Not a dependency of ours: the docker SDK brings it, over urllib3.
        requests = pytest.importorskip("requests")
        urllib3 = pytest.importorskip("urllib3")
        with expecting_refusals() as refused:
            with pytest.raises(Refused):
                requests.get("https://example.invalid/simple/?token=t", timeout=5)
            with pytest.raises(Refused):
                urllib3.PoolManager().request("POST", "https://example.invalid/upload")
        assert refused == [
            "GET https://example.invalid/simple/",
            "POST https://example.invalid/upload",
        ]

    def test_the_standard_library_client_is_refused(
        self, expecting_refusals: ExpectingRefusals
    ) -> None:
        with expecting_refusals() as refused, pytest.raises(Refused):
            urllib.request.urlopen("https://example.invalid/feed.xml", timeout=5)
        assert refused == ["an HTTP connection to example.invalid"]

    @pytest.mark.parametrize("connect", ["connect", "connect_ex"])
    def test_a_raw_connection_is_refused(
        self, connect: str, expecting_refusals: ExpectingRefusals
    ) -> None:
        with (
            socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock,
            expecting_refusals() as refused,
            pytest.raises(Refused),
        ):
            sock.settimeout(2)  # were the guard ever to let this through, fail soon
            getattr(sock, connect)(("192.0.2.1", 993))
        assert refused == ["a connection to 192.0.2.1:993"]

    def test_a_name_lookup_is_refused(self, expecting_refusals: ExpectingRefusals) -> None:
        with expecting_refusals() as refused, pytest.raises(Refused):
            socket.getaddrinfo("imap.example.invalid", 993)
        assert refused == ["a DNS lookup of imap.example.invalid"]

    @pytest.mark.parametrize(
        "host",
        [
            "example.invalid",
            "localhost.example.invalid",
            "192.0.2.1",
            "10.0.0.5",
            "[2001:db8::1]",
        ],
    )
    def test_another_machine_is_the_network(
        self, host: str, expecting_refusals: ExpectingRefusals
    ) -> None:
        with expecting_refusals() as refused, pytest.raises(Refused):
            _ask(f"http://{host}:8000/status")
        assert refused == [f"GET http://{host}:8000/status"]

    @pytest.mark.parametrize(
        "host",
        [
            "localhost",
            "LOCALHOST",
            "worker.localhost",
            "127.0.0.1",
            "127.8.9.10",
            "[::1]",
            "0.0.0.0",
        ],
    )
    def test_this_machine_is_not(self, host: str, expecting_refusals: ExpectingRefusals) -> None:
        with expecting_refusals() as refused:
            assert _ask(f"http://{host}:8000/status") == b"ok"
        assert refused == []

    def test_a_local_server_is_reached_by_every_client(
        self, local_server: int, expecting_refusals: ExpectingRefusals
    ) -> None:
        url = f"http://127.0.0.1:{local_server}/"
        # No proxies from the environment: one would be asked for 127.0.0.1.
        no_proxy = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        with expecting_refusals() as refused:
            assert httpx.get(url, trust_env=False).text == "hello"
            with no_proxy.open(url, timeout=10) as response:
                assert response.read() == b"hello"
            with socket.create_connection(("localhost", local_server), timeout=10) as sock:
                sock.sendall(b"GET / HTTP/1.0\r\n\r\n")
                with sock.makefile("rb") as answer:  # to the end: the server closes after it
                    assert answer.read().endswith(b"\r\n\r\nhello")
        assert refused == []


#: Tests for the guard to stop, or not, written to a scratch directory and run
#: by a pytest of their own. ``ask`` is ``_ask`` above: no socket either way.
_PROBES = """
import threading

import httpcore
import pytest


def ask(url="http://example.invalid/models"):
    answer = httpcore.MockBackend([b"HTTP/1.1 200 OK\\r\\nContent-Length: 2\\r\\n\\r\\nok"])
    with httpcore.ConnectionPool(network_backend=answer) as pool:
        return pool.request("GET", url).content


def test_stopped_at_the_call():
    ask()
    raise AssertionError("not reached")


def test_caught_by_the_code_but_the_test_passed():
    try:
        ask()
    except BaseException:
        pass


def test_made_on_another_thread_but_the_test_passed():
    worker = threading.Thread(target=ask, name="review-1")
    worker.start()
    worker.join()


def test_caught_by_the_code_and_failed_on_what_came_back():
    try:
        found = ask()
    except BaseException:
        found = b""
    assert found == b"ok"


def test_this_machine():
    assert ask("http://127.0.0.1:8000/models") == b"ok"


@pytest.mark.live_llm
def test_marked_as_calling_a_real_model():
    assert ask() == b"ok"


def test_the_one_after_it_is_stopped_again():
    ask()
"""


class TestTheGuardAsPytestRunsIt:
    """What pytest reports, for a suite of the guard's own.

    The tests above see a refusal as an exception. What a contributor sees is
    a report: the test has to fail, and say why, also when the code under test
    caught the refusal or made the request on another thread.
    """

    @pytest.fixture(scope="class")
    def report(self, tmp_path_factory: pytest.TempPathFactory) -> str:
        """The probes, run by a pytest of their own under a copy of the root conftest."""
        suite = tmp_path_factory.mktemp("guarded-suite")
        (suite / "conftest.py").write_text((REPO / "conftest.py").read_text())
        (suite / "test_probes.py").write_text(_PROBES)
        (suite / "pytest.ini").write_text(
            "[pytest]\n"
            "DJANGO_SETTINGS_MODULE = franktheunicorn.settings\n"
            f"pythonpath = {REPO / 'src'}\n"
            "markers =\n"
            "    live_llm: calls a real model\n"
        )
        # Not this run's options, and not its coverage: under --cov, pytest-cov
        # has a Python subprocess measure itself and merges what it wrote, and
        # one that runs outside the checkout, without its coverage settings,
        # puts every omitted file back in the report at 0%.
        environment = {
            name: value
            for name, value in os.environ.items()
            if not name.startswith(("PYTEST_", "COV_CORE_", "COVERAGE_"))
        }
        run = subprocess.run(
            [sys.executable, "-m", "pytest", "-rA", "-p", "no:cacheprovider", "--tb=short"],
            cwd=suite,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
            timeout=300,
        )
        assert run.returncode == 1, run.stdout + run.stderr  # tests failed, pytest did not
        return run.stdout

    def test_each_test_gets_the_outcome_it_should(self, report: str) -> None:
        outcomes = dict(
            (name, outcome)
            for outcome, name in re.findall(
                r"^(PASSED|FAILED|ERROR) test_probes\.py::(\w+)", report, flags=re.MULTILINE
            )
        )
        assert outcomes == {
            "test_stopped_at_the_call": "FAILED",
            "test_caught_by_the_code_but_the_test_passed": "FAILED",
            "test_made_on_another_thread_but_the_test_passed": "FAILED",
            "test_caught_by_the_code_and_failed_on_what_came_back": "FAILED",
            "test_this_machine": "PASSED",
            "test_marked_as_calling_a_real_model": "PASSED",
            # The mark lets one test through, not the ones after it.
            "test_the_one_after_it_is_stopped_again": "FAILED",
        }, report

    def test_the_report_says_what_was_refused(self, report: str) -> None:
        refused = "This test tried to use the network: GET http://example.invalid/models"
        said = [line.strip() for line in report.splitlines()]
        # Stopped at the call (twice) and caught by the code: three tests say this.
        assert said.count(f"E   Failed: {refused}") == 3, report
        assert said.count(f"E   Failed: {refused} (on thread review-1)") == 1, report

    def test_a_failure_for_want_of_an_answer_has_the_refusal_beside_it(self, report: str) -> None:
        section = report.split("test_caught_by_the_code_and_failed_on_what_came_back ___", 1)[1]
        section = section.split("\n___", 1)[0]
        assert "AssertionError: assert b'' == b'ok'" in section
        assert "Captured network call" in section
        assert "This test tried to use the network: GET http://example.invalid/models" in section
