"""Suite-wide isolation, for every path in ``testpaths`` (``tests/`` and ``tools/``).

Three things a test must never touch. Each was being touched on every run.

**A git remote, and the install's own clones under ``data/repos``.** One test
force-ran a review of an apache/spark PR without stubbing the clone step, so
on a clean checkout it cloned all of Spark (about 1 GB and 40 seconds, in CI
too), and beside a live install it fetched and hard-reset the clone the
running worker reviews against.

**The network.** Eleven tests sent real HTTP requests, to GitHub, Anthropic,
OpenAI and the ASF's CVE service among others, and two more looked names up
in DNS. They passed because the code under test turns a failed request into
"nothing found", so what they checked depended on what the internet answered
that day, and one of them took six minutes wherever OpenAI could not be
reached.

A test that needs an answer from a service gives the code a recorded one:
``httpx_mock`` or ``httpx.MockTransport`` for an HTTP client, a patch for
anything else, and the payloads kept under ``tests/**/fixtures/``.
"""

from __future__ import annotations

import contextlib
import http.client
import ipaddress
import os
import socket
import threading
from collections.abc import Callable, Generator, Iterator
from typing import Any
from urllib.parse import urlsplit

import httpcore
import pytest

# git refuses every transport but local paths: ``git clone https://...`` fails at
# once with "transport 'https' not allowed", before any connection is opened.
# Repositories a test builds under tmp_path are local paths, so they still clone,
# fetch and push. Set here, at import, so it is in place before anything can
# spawn git. A test that means to reach a remote can monkeypatch it back.
os.environ["GIT_ALLOW_PROTOCOL"] = "file"


@pytest.fixture(autouse=True, scope="session")
def _clones_live_in_a_scratch_directory(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """``FRANK_REPOS_DIR`` is an empty temp directory, not the real ``data/repos``.

    So a test that reaches the clone step finds nothing to fetch or reset, tries
    to clone, and is refused by the transport guard above: it gets ``None`` back
    in milliseconds, exactly as it would offline. Tests that want a clone make
    one under ``tmp_path`` and point ``FRANK_REPOS_DIR`` at it.
    """
    from django.test.utils import override_settings

    override = override_settings(FRANK_REPOS_DIR=str(tmp_path_factory.mktemp("repos")))
    override.enable()
    try:
        yield
    finally:
        override.disable()


# --- The network -----------------------------------------------------------------
#
# Refused in two layers, because neither sees everything. The HTTP clients are
# stopped where they hand a request to the wire, by destination: that is below
# every mock, and it still works where all traffic leaves through a local proxy.
# Sockets and name lookups are stopped underneath, for whatever is not HTTP.
#
# What this cannot see is a subprocess. git has its own guard above; a test that
# shells out to curl, ssh or an agent CLI has to stub the command.

_REFUSAL = (
    "This test tried to use the network: {attempts}\n"
    "Tests run offline. Give the code a recorded answer instead: httpx_mock or "
    "httpx.MockTransport for an HTTP client, a patch for anything else. The guard, "
    "and why it is there, is conftest.py at the repository root."
)

_LOCAL_NAMES = frozenset({"", "localhost", "testserver"})


class _Network:
    """What the running test has been refused, and whether it is let through."""

    def __init__(self) -> None:
        self.allowed = False
        self.attempts: list[str] = []

    def refuse(self, attempt: str) -> None:
        """Fail the running test, now, from wherever the attempt was made.

        ``pytest.fail`` raises a ``BaseException``, so it is not caught by the
        ``except Exception`` that turns a failed request into "nothing found",
        nor by the retry loop around it. The attempt is also remembered, for
        code that catches even that or makes the request on another thread:
        see ``pytest_runtest_call``.
        """
        if self.allowed:
            return
        thread = threading.current_thread()
        if thread is not threading.main_thread():
            attempt = f"{attempt} (on thread {thread.name})"
        self.attempts.append(attempt)
        pytest.fail(_REFUSAL.format(attempts=attempt))

    def message(self) -> str:
        return _REFUSAL.format(attempts="; ".join(dict.fromkeys(self.attempts)))

    @contextlib.contextmanager
    def expecting(self) -> Iterator[list[str]]:
        """Refusals inside the block are the point of the test: hand them over
        and take them off the record, so the test is not failed for them."""
        already = len(self.attempts)
        refused: list[str] = []
        try:
            yield refused
        finally:
            refused.extend(self.attempts[already:])
            del self.attempts[already:]


_network = _Network()


def _text(value: object) -> str:
    return value.decode("ascii", "replace") if isinstance(value, bytes) else str(value)


def _address(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """*host* as an IP address, or None for a name that would have to be resolved."""
    try:
        address = ipaddress.ip_address(host.strip("[]").split("%", 1)[0])
    except ValueError:
        return None
    return getattr(address, "ipv4_mapped", None) or address


def _is_local(host: object) -> bool:
    """This machine, or not an internet host at all (``None``, a unix socket)."""
    if isinstance(host, bytes):
        host = _text(host)
    if not isinstance(host, str):
        return True
    address = _address(host)
    if address is not None:
        return address.is_loopback or address.is_unspecified
    name = host.lower().rstrip(".")
    return name in _LOCAL_NAMES or name.endswith(".localhost")


def _guard_http_clients() -> None:
    """Refuse a request where the client hands it to the wire.

    ``httpx_mock`` and ``MockTransport`` replace the httpx transport, above
    this, so a stubbed request never gets here. A proxy is below it, so the
    message names the real destination even where every connection is made to
    a local proxy. The query string is left out: it can carry a key.
    """
    send = httpcore.ConnectionPool.handle_request
    send_async = httpcore.AsyncConnectionPool.handle_async_request

    def refuse_remote(request: httpcore.Request) -> None:
        url = request.url
        if _is_local(url.host):
            return
        host = _text(url.host)
        if ":" in host:  # an IPv6 address, which httpcore keeps without its brackets
            host = f"[{host.strip('[]')}]"
        port = f":{url.port}" if url.port else ""
        path = _text(url.target).split("?", 1)[0]
        _network.refuse(f"{_text(request.method)} {_text(url.scheme)}://{host}{port}{path}")

    def handle_request(self: httpcore.ConnectionPool, request: httpcore.Request) -> Any:
        refuse_remote(request)
        return send(self, request)

    async def handle_async_request(
        self: httpcore.AsyncConnectionPool, request: httpcore.Request
    ) -> Any:
        refuse_remote(request)
        return await send_async(self, request)

    httpcore.ConnectionPool.handle_request = handle_request  # type: ignore[method-assign]
    httpcore.AsyncConnectionPool.handle_async_request = (  # type: ignore[method-assign]
        handle_async_request
    )

    # urllib.request, and anything else on the standard library's client.
    connect = http.client.HTTPConnection.connect

    def guarded_connect(self: http.client.HTTPConnection) -> None:
        host = getattr(self, "_tunnel_host", None) or self.host
        if not _is_local(host):
            _network.refuse(f"an HTTP connection to {host}")
        connect(self)

    http.client.HTTPConnection.connect = guarded_connect  # type: ignore[method-assign]

    try:  # requests. Not a dependency of ours, but installed beside ones that are.
        from urllib3.connectionpool import HTTPConnectionPool
    except ImportError:
        return
    urlopen = HTTPConnectionPool.urlopen

    def guarded_urlopen(
        self: HTTPConnectionPool, method: str, url: str, *args: Any, **kwargs: Any
    ) -> Any:
        # Through a plain-HTTP proxy the pool is the proxy's and the URL is absolute.
        target = urlsplit(url)
        host = target.hostname or self.host
        if not _is_local(host):
            _network.refuse(f"{method} {self.scheme}://{host}{target.path}")
        return urlopen(self, method, url, *args, **kwargs)

    HTTPConnectionPool.urlopen = guarded_urlopen  # type: ignore[method-assign]


def _guard_sockets() -> None:
    """Refuse the rest: a raw connection, IMAP, SMTP, and looking a name up.

    A connection to a local proxy looks local from here, which is why the HTTP
    clients are also guarded by destination above.
    """
    connect = socket.socket.connect
    connect_ex = socket.socket.connect_ex
    getaddrinfo = socket.getaddrinfo

    def refuse_remote(sock: socket.socket, address: object) -> None:
        if sock.family not in (socket.AF_INET, socket.AF_INET6):
            return
        if isinstance(address, tuple) and address and not _is_local(address[0]):
            _network.refuse(f"a connection to {_text(address[0])}:{address[1]}")

    def guarded_connect(self: socket.socket, address: Any) -> None:
        refuse_remote(self, address)
        connect(self, address)

    def guarded_connect_ex(self: socket.socket, address: Any) -> int:
        refuse_remote(self, address)
        return connect_ex(self, address)

    def guarded_getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        # A numeric address is not looked up; connecting to it is refused above.
        if not _is_local(host) and _address(_text(host)) is None:
            _network.refuse(f"a DNS lookup of {_text(host)}")
        return getaddrinfo(host, *args, **kwargs)

    socket.socket.connect = guarded_connect  # type: ignore[method-assign, assignment]
    socket.socket.connect_ex = guarded_connect_ex  # type: ignore[method-assign, assignment]
    socket.getaddrinfo = guarded_getaddrinfo


# At import, like the git guard: in place before a test module can be collected.
_guard_http_clients()
_guard_sockets()


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    """Before any fixture runs: a clean record, and the one kind of test let through.

    A ``live_llm`` test calls a real model on purpose and skips itself without
    a key. Its fixture is what probes the gateway, which is why this is decided
    in a hook and not in a fixture of our own.
    """
    _network.attempts.clear()
    _network.allowed = item.get_closest_marker("live_llm") is not None


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item: pytest.Item) -> Generator[None, Any, Any]:
    """The refusals that did not stop the test at the call.

    Something caught the ``BaseException``, or the request was made on another
    thread. A test that then passed is failed here. One that failed on
    something else keeps its own failure, with what it was refused beside it:
    "nothing found" is usually why the assertion did not hold.
    """
    try:
        outcome = yield
    except BaseException as failure:
        refused_here = isinstance(failure, pytest.fail.Exception) and str(failure).startswith(
            _REFUSAL.split("{", 1)[0]
        )
        if _network.attempts and not refused_here:
            item.add_report_section("call", "network", _network.message())
        raise
    if _network.attempts:
        pytest.fail(_network.message())
    return outcome


@pytest.fixture
def expecting_refusals() -> Callable[[], contextlib.AbstractContextManager[list[str]]]:
    """For the guard's own tests: ``with expecting_refusals() as refused: ...``."""
    return _network.expecting
