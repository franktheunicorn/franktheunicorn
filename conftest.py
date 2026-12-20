"""Suite-wide isolation, for every path in ``testpaths`` (``tests/`` and ``tools/``).

Two things a test must never touch, both reached through the worker's clone
handling: a git remote, and the operator's own clones under ``data/repos``.
One test did both on every run. It force-ran a review of an apache/spark PR
without stubbing the clone step, so on a clean checkout it cloned all of Spark
(about 1 GB and 40 seconds, in CI too), and beside a live install it fetched
and hard-reset the clone the running worker reviews against.
"""

from __future__ import annotations

import os
from collections.abc import Iterator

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
