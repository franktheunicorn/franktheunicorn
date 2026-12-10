"""Per-repository git credentials for repos only the posting token can read.

The forge clients poll under one token and post under another. A private repo
the polling token cannot see is read through the posting token instead
(``GitHubClient``'s fallback). The API side of that is a header on an httpx
client; this module carries the same decision over to ``git``.

The clones and fetches are anonymous ``https://`` URLs run from many places
(``repo_manager``, the review lanes, the security verifier), all inheriting the
worker's environment. Instead of threading a token through each of them, a repo
that needed the fallback gets an ``http.<url>.extraheader`` entry in the
process environment (``GIT_CONFIG_COUNT`` / ``GIT_CONFIG_KEY_n`` /
``GIT_CONFIG_VALUE_n``, git >= 2.31). The entry is scoped to that one repo's
URL, so every other clone stays anonymous.

This adds no new exposure: the worker already loads ``.env`` into
``os.environ``, so its subprocesses already inherit the token's env var. What it
adds is the token in a form git sends to the one repo that needs it.
"""

from __future__ import annotations

import base64
import logging
import os
import threading
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

_lock = threading.Lock()
#: Repo URL prefix (``https://github.com/owner/repo``) -> Authorization header.
_headers: dict[str, str] = {}
#: How many GIT_CONFIG_* entries the environment had before we wrote any. Ours
#: go after them, so an operator's own GIT_CONFIG_COUNT entries survive.
_base_count: int | None = None


def git_host_for_api(api_base_url: str) -> str:
    """The git ``https://`` origin for a REST API base URL.

    ``https://api.github.com`` -> ``https://github.com``; a GitHub Enterprise
    ``https://ghe.example/api/v3`` -> ``https://ghe.example``.
    """
    parts = urlsplit(api_base_url.rstrip("/"))
    host = parts.netloc
    if host.startswith("api."):
        host = host[len("api.") :]
    return f"{parts.scheme or 'https'}://{host}"


def register_repo_token(git_host: str, owner: str, repo: str, token: str) -> None:
    """Have git authenticate to ``<git_host>/<owner>/<repo>`` with *token*.

    Idempotent. Both the bare and the ``.git`` URL forms are covered: git matches
    an ``http.<url>.*`` path at slash boundaries only, so ``.../repo`` does not
    cover ``.../repo.git``.
    """
    if not token:
        return
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
    header = f"Authorization: Basic {basic}"
    prefix = f"{git_host.rstrip('/')}/{owner}/{repo}"
    with _lock:
        if _headers.get(prefix) == header:
            return
        _headers[prefix] = header
        _write_environment()
    logger.info(
        "git will authenticate to %s/%s with the posting token (the polling token cannot read it)",
        owner,
        repo,
    )


def registered_repos() -> list[str]:
    """URL prefixes git currently authenticates to (for logging and tests)."""
    with _lock:
        return sorted(_headers)


def _write_environment() -> None:
    """Rewrite our GIT_CONFIG_* entries from ``_headers``. Caller holds ``_lock``."""
    global _base_count
    if _base_count is None:
        try:
            _base_count = int(os.environ.get("GIT_CONFIG_COUNT", "0") or "0")
        except ValueError:
            _base_count = 0
    index = _base_count
    for prefix, header in sorted(_headers.items()):
        for url in (prefix, f"{prefix}.git"):
            os.environ[f"GIT_CONFIG_KEY_{index}"] = f"http.{url}.extraheader"
            os.environ[f"GIT_CONFIG_VALUE_{index}"] = header
            index += 1
    os.environ["GIT_CONFIG_COUNT"] = str(index)


def _reset_for_tests() -> None:
    """Remove every entry this module wrote. Tests only."""
    global _base_count
    with _lock:
        if _base_count is not None:
            count = int(os.environ.get("GIT_CONFIG_COUNT", "0") or "0")
            for i in range(_base_count, count):
                os.environ.pop(f"GIT_CONFIG_KEY_{i}", None)
                os.environ.pop(f"GIT_CONFIG_VALUE_{i}", None)
            if _base_count:
                os.environ["GIT_CONFIG_COUNT"] = str(_base_count)
            else:
                os.environ.pop("GIT_CONFIG_COUNT", None)
        _headers.clear()
        _base_count = None
