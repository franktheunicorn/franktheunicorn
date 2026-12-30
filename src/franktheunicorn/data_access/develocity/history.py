"""A project's Develocity test history, behind its config gate and a short cache.

The callers (the CI Failures queue, the Branch CI dig) ask once per PR or
incident; the answer is one HTTP read per project and branch, kept in this
process for ``develocity.cache_minutes``. A failed read is remembered for a
few minutes too, so an outage costs one request rather than one per PR, and
is said once at WARNING (and its recovery at INFO).
"""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import replace
from typing import TYPE_CHECKING

import httpx

from franktheunicorn.data_access.develocity.fetcher import DevelocityFetcher
from franktheunicorn.data_access.develocity.types import TestOutcomeReport

if TYPE_CHECKING:
    from franktheunicorn.config.models import ProjectConfig

logger = logging.getLogger(__name__)

#: How long a failed read is not retried.
_FAILURE_TTL_SECONDS = 300.0

_Key = tuple[str, str, tuple[str, ...], int]
_lock = threading.Lock()
_cache: dict[_Key, tuple[float, TestOutcomeReport | None]] = {}
_failing: set[_Key] = set()


def clear_cache() -> None:
    with _lock:
        _cache.clear()
        _failing.clear()


def branch_tags(project_config: ProjectConfig, branch: str) -> tuple[str, ...]:
    """The tags a counted build must carry: the branch's, then the configured extras."""
    cfg = project_config.develocity
    tags = [cfg.branch_tag.replace("{branch}", branch).strip(), *(t.strip() for t in cfg.tags)]
    return tuple(dict.fromkeys(t for t in tags if t))


def branch_history(
    project_config: ProjectConfig, branch: str, *, client: httpx.Client | None = None
) -> TestOutcomeReport | None:
    """How *branch*'s own builds have been doing, or ``None``.

    ``None`` is "nothing to say": the project has not turned ``develocity``
    on, no branch is known, or the server could not be read. Never raises.
    """
    cfg = project_config.develocity
    if not cfg.enabled or not cfg.server or not branch:
        return None
    project = cfg.project or project_config.repo
    key: _Key = (cfg.server, project, branch_tags(project_config, branch), cfg.window_days)
    now = time.monotonic()
    with _lock:
        cached = _cache.get(key)
        if cached is not None and cached[0] > now:
            return _evidence(cached[1], cfg.min_failures)
    report: TestOutcomeReport | None = None
    error = ""
    try:
        report = _read(
            key, os.environ.get(cfg.access_key_env, "") if cfg.access_key_env else "", client
        )
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    with _lock:
        ttl = cfg.cache_minutes * 60.0 if report is not None else _FAILURE_TTL_SECONDS
        _cache[key] = (now + ttl, report)
        was_failing = key in _failing
        if report is None:
            _failing.add(key)
        else:
            _failing.discard(key)
    if report is None:
        if not was_failing:
            logger.warning(
                "Develocity: could not read %s test history for %s from %s (%s). Flake "
                "evidence from it is skipped until it answers; develocity.enabled: false "
                "turns the read off.",
                branch,
                project,
                cfg.server,
                error[:300],
            )
        return None
    if was_failing:
        logger.info("Develocity: %s is answering again for %s", cfg.server, project)
    logger.info(
        "Develocity: %s %s over %d day(s) via %s: %d test class(es) with a failure%s",
        project,
        branch,
        cfg.window_days,
        report.fetched_via.value,
        len(report.tests),
        f" in {report.build_count} build(s)" if report.build_count is not None else "",
    )
    return _evidence(report, cfg.min_failures)


def _evidence(report: TestOutcomeReport | None, min_failures: int) -> TestOutcomeReport | None:
    """*report* without the classes that failed in fewer than *min_failures* builds.

    Cut here, at the one door, so every reader honours the project's threshold:
    the rule layer and the lines shown to a model alike.
    """
    if report is None or min_failures <= 1:
        return report
    return replace(report, tests=tuple(t for t in report.tests if t.bad >= min_failures))


def _read(key: _Key, access_key: str, client: httpx.Client | None) -> TestOutcomeReport:
    server, project, tags, window_days = key
    owned = client is None
    http = client or httpx.Client()
    try:
        return DevelocityFetcher(http, server, access_key).fetch(project, tags, window_days)
    finally:
        if owned:
            http.close()
